"""
懂车帝采集器

spec 采集：car_list（tab_list[0]=online_all 过滤在售）
price 采集：car_dealer_list（car × city 全量并发）
双写：raw_dongchedi_spec / raw_dongchedi_price + car_spec / dealer / dealer_price
"""
import json
import re
import asyncio
import random
import logging
import urllib.parse
import httpx

from app.models import CarSeries, CarSpec, MonitorCity
from app.scrapers.base import (
    safe_request, get_breaker, DONGCHEDI_HEADERS, DONGCHEDI_AID,
    CITY_PROVINCE_MAP, _cn_today,
)
from app.scrapers.db_ops import (
    upsert_spec, deactivate_missing_specs, ensure_dealer,
    upsert_dealer_price, write_raw_dongchedi_spec,
    write_raw_dongchedi_price, write_fetch_log,
)

logger = logging.getLogger(__name__)

DCD_SEMAPHORE = 8


class DongchediScraper:
    def __init__(self, db_factory, task_id: int):
        self.db_factory = db_factory
        self.task_id = task_id
        self.breaker = get_breaker("dongchedi")
        self.sem = asyncio.Semaphore(DCD_SEMAPHORE)

    async def run(self, series_list: list[CarSeries], phases: list[str] = None) -> int:
        phases = phases or ["specs", "prices"]
        total = 0
        if "specs" in phases:
            for series in series_list:
                if series.dongchedi_id:
                    total += await self.fetch_specs(series)
        if "prices" in phases:
            db = self.db_factory()
            try:
                cities = db.query(MonitorCity).filter(MonitorCity.is_active == True).all()
            finally:
                db.close()
            for series in series_list:
                if series.dongchedi_id:
                    total += await self.fetch_prices(series, cities)
        return total

    # ---------- Spec 采集 ----------

    async def fetch_specs(self, series: CarSeries) -> int:
        db = self.db_factory()
        try:
            cars = await self._api_get_cars(series.dongchedi_id)
            if cars is None:
                write_fetch_log(db, self.task_id, "dongchedi", series.id,
                                f"series={series.dongchedi_id}", "error", "spec API 失败")
                db.commit()
                return 0
            count = 0
            for car in cars:
                write_raw_dongchedi_spec(db, self.task_id, series.id, car)
                count += upsert_spec(
                    db, series.id, car["car_name"], car.get("guide_price"),
                    dongchedi_car_id=car["car_id"],
                    platform="dongchedi",
                )
            db.commit()
            active_ids = [c["car_id"] for c in cars if c.get("car_id")]
            deactivate_missing_specs(db, series.id, "dongchedi", active_ids)
            logger.info(f"[DCD specs] {series.name}: {len(cars)} 款，新增 {count}")
            return count
        except Exception as e:
            db.rollback()
            logger.error(f"[DCD fetch_specs] {series.name}: {e}")
            self.breaker.record_failure()
            return 0
        finally:
            db.close()

    async def _api_get_cars(self, series_id: int) -> list[dict] | None:
        url = (
            f"https://www.dongchedi.com/motor/pc/car/series/car_list"
            f"?aid={DONGCHEDI_AID}&app_name=auto_web_pc&series_id={series_id}"
            f"&city_name=%E5%8C%97%E4%BA%AC"
        )
        async with httpx.AsyncClient() as client:
            resp = await safe_request(client, url, DONGCHEDI_HEADERS,
                                      timeout=10, platform="dongchedi")
        if resp is None:
            return None
        try:
            data = resp.json()
            result = []
            tab_list = data.get("data", {}).get("tab_list", [])
            for tab in tab_list[:1]:
                for group in tab.get("data", []):
                    info = group.get("info", {})
                    if not isinstance(info, dict):
                        continue
                    car_id = info.get("car_id")
                    car_name = info.get("name", "")
                    guide_price_str = info.get("price", "")
                    guide_price = None
                    m = re.search(r'([\d.]+)', guide_price_str)
                    if m:
                        guide_price = float(m.group(1))
                    if car_id:
                        result.append({
                            "car_id": car_id,
                            "car_name": car_name,
                            "guide_price": guide_price,
                        })
            return result
        except Exception:
            return []

    # ---------- Price 采集 ----------

    async def fetch_prices(self, series: CarSeries, cities: list) -> int:
        db = self.db_factory()
        try:
            car_specs = db.query(CarSpec).filter(
                CarSpec.series_id == series.id,
                CarSpec.dongchedi_car_id.isnot(None),
                CarSpec.dcd_is_active == True,
            ).all()
        finally:
            db.close()

        if not car_specs:
            return 0

        tasks = [
            self._fetch_one(series, spec, city)
            for spec in car_specs
            for city in cities
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        total = sum(r for r in results if isinstance(r, int))
        logger.info(f"[DCD prices] {series.name}: {total} 条报价")
        return total

    async def _fetch_one(self, series: CarSeries, spec: CarSpec, city: MonitorCity) -> int:
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            city_name = city.dongchedi_name or city.name
            db = self.db_factory()
            try:
                items = await self._api_get_prices(spec.dongchedi_car_id, city_name)
                req_key = f"car={spec.dongchedi_car_id}&city={city_name}"

                if items is None:
                    self.breaker.record_failure()
                    write_fetch_log(db, self.task_id, "dongchedi", series.id,
                                    req_key, "error")
                    db.commit()
                    return 0
                if not items:
                    db.commit()
                    return 0

                self.breaker.record_success()
                today = _cn_today()

                # 第一步：raw 写入
                for item in items:
                    price_match = re.search(r'([\d.]+)', item.get("dealer_price", ""))
                    if not price_match:
                        continue
                    price_val = float(price_match.group(1))
                    discount_match = re.search(r'([\d.]+)', item.get("discount_amt", ""))
                    disc = float(discount_match.group(1)) if discount_match else None
                    write_raw_dongchedi_price(
                        db, self.task_id, series.id,
                        spec.dongchedi_car_id, city_name, item, price_val, disc,
                    )
                db.commit()

                # 第二步：业务写入
                count = 0
                for item in items:
                    price_match = re.search(r'([\d.]+)', item.get("dealer_price", ""))
                    if not price_match:
                        continue
                    price_val = float(price_match.group(1))
                    discount_match = re.search(r'([\d.]+)', item.get("discount_amt", ""))
                    disc = float(discount_match.group(1)) if discount_match else None
                    guide = round(price_val + disc, 2) if disc else None
                    dcd_dealer_id = str(item.get("dealer_id") or item.get("dealer_id_v2", ""))
                    province = CITY_PROVINCE_MAP.get(city_name, city.province)
                    dealer = ensure_dealer(
                        db, item.get("dealer_name", ""), province, city_name,
                        item.get("dealer_type_name", "4S店"),
                        dongchedi_dealer_id=dcd_dealer_id,
                        dongchedi_name=item.get("dealer_name", ""),
                    )
                    if not dealer:
                        continue
                    count += upsert_dealer_price(
                        db, today, dealer.id, series.id, spec.id,
                        "dongchedi", price_val, guide, disc, "dealer",
                        json.dumps(item, ensure_ascii=False)[:2000],
                    )
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[DCD _fetch_one] {series.name} car={spec.dongchedi_car_id} {city_name}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    async def _api_get_prices(self, car_id: int, city_name: str) -> list[dict] | None:
        encoded_city = urllib.parse.quote(city_name)
        url = (
            f"https://www.dongchedi.com/motor/pc/car/series/car_dealer_list"
            f"?aid={DONGCHEDI_AID}&app_name=auto_web_pc&car_id={car_id}"
            f"&city_name={encoded_city}&sort_type=3&recall_cisn=1"
        )
        async with httpx.AsyncClient() as client:
            resp = await safe_request(client, url, DONGCHEDI_HEADERS,
                                      timeout=15, platform="dongchedi")
        if resp is None:
            return None
        try:
            data = resp.json()
            raw_data = data.get("data", [])
            if isinstance(raw_data, list):
                return raw_data
            elif isinstance(raw_data, dict):
                dealer_list = raw_data.get("dealer_list", [])
                return dealer_list if isinstance(dealer_list, list) else []
            return []
        except Exception:
            return []
