"""
易车网采集器

spec 采集：car_list_condition（onSaleCarList 已是在售款）
price 采集：car_dealers（car × city 全量并发）
双写：raw_yiche_spec / raw_yiche_price + car_spec / dealer / dealer_price

P0 修复：_api_get_prices 返回 None 表示请求失败（区别于 [] = 无经销商数据）
P1 修复：Semaphore=4, timeout=5s, retry=1
"""
import json
import hashlib
import asyncio
import random
import logging
import time as _time
import urllib.parse
import httpx

from app.models import CarSeries, CarSpec, Dealer, MonitorCity
from app.scrapers.base import (
    safe_request, get_breaker, YICHE_HEADERS, YICHE_PC_CID,
    YICHE_PC_ENCRYPT_KEY, _cn_today,
)
from app.scrapers.db_ops import (
    upsert_spec, deactivate_missing_specs, ensure_dealer,
    upsert_dealer_price, write_raw_yiche_spec,
    write_raw_yiche_price, write_fetch_log,
)

logger = logging.getLogger(__name__)

YICHE_SEMAPHORE = 4   # P1: 降至4（原8）


def _yiche_sign(param_str: str, timestamp: str) -> str:
    raw = f"cid={YICHE_PC_CID}&param={param_str}{YICHE_PC_ENCRYPT_KEY}{timestamp}"
    return hashlib.md5(raw.encode()).hexdigest()


def _yiche_build_headers(param_str: str, city_id: str = "") -> dict:
    timestamp = str(int(_time.time() * 1000))
    sign = _yiche_sign(param_str, timestamp)
    reqid = hashlib.md5(f"{random.random()}{timestamp}".encode()).hexdigest()
    headers = {
        **YICHE_HEADERS,
        "x-timestamp": timestamp,
        "x-sign": sign,
        "x-user-guid": hashlib.md5(str(random.random()).encode()).hexdigest(),
        "x-ip-address": "",
        "reqid": reqid,
        "cid": YICHE_PC_CID,
        "encryptType": "2",
        "x-city-id": city_id or "1201",
    }
    return headers


class YicheScraper:
    def __init__(self, db_factory, task_id: int):
        self.db_factory = db_factory
        self.task_id = task_id
        self.breaker = get_breaker("yiche")
        self.sem = asyncio.Semaphore(YICHE_SEMAPHORE)

    async def run(self, series_list: list[CarSeries], phases: list[str] = None) -> int:
        phases = phases or ["specs", "prices"]
        total = 0
        if "specs" in phases:
            for series in series_list:
                if series.yiche_slug and series.yiche_slug.isdigit():
                    total += await self.fetch_specs(series)
        if "prices" in phases:
            db = self.db_factory()
            try:
                cities = db.query(MonitorCity).filter(
                    MonitorCity.is_active == True,
                    MonitorCity.yiche_city_id.isnot(None),
                ).all()
            finally:
                db.close()
            for series in series_list:
                if series.yiche_slug and series.yiche_slug.isdigit():
                    total += await self.fetch_prices(series, cities)
        return total

    # ---------- Spec 采集 ----------

    async def fetch_specs(self, series: CarSeries) -> int:
        db = self.db_factory()
        try:
            cars = await self._api_get_cars(series.yiche_slug)
            if cars is None:
                write_fetch_log(db, self.task_id, "yiche", series.id,
                                f"serial={series.yiche_slug}", "error", "spec API 失败")
                db.commit()
                return 0
            count = 0
            for car in cars:
                guide = float(car["refer_price"]) if car.get("refer_price") else None
                write_raw_yiche_spec(db, self.task_id, series.id, car)
                count += upsert_spec(
                    db, series.id, car["name"], guide,
                    yiche_car_id=car.get("car_id"),
                    platform="yiche",
                )
            db.commit()
            active_ids = [str(c["car_id"]) for c in cars if c.get("car_id")]
            deactivate_missing_specs(db, series.id, "yiche", active_ids)
            logger.info(f"[YC specs] {series.name}: {len(cars)} 款，新增 {count}")
            return count
        except Exception as e:
            db.rollback()
            logger.error(f"[YC fetch_specs] {series.name}: {e}")
            self.breaker.record_failure()
            return 0
        finally:
            db.close()

    async def _api_get_cars(self, serial_id: str) -> list[dict] | None:
        param_obj = {"serialId": serial_id}
        param_str = json.dumps(param_obj, separators=(",", ":"))
        headers = _yiche_build_headers(param_str)
        url = (
            f"https://mapi.yiche.com/web_api/car_model_api/api/v1/car/car_list_condition"
            f"?cid={YICHE_PC_CID}&param={urllib.parse.quote(param_str)}"
        )
        async with httpx.AsyncClient() as client:
            resp = await safe_request(client, url, headers, timeout=10, platform="yiche")
        if resp is None:
            return None
        try:
            data = resp.json()
            if data.get("status") != "1" or not data.get("data"):
                return []
            results = []
            for car_group in data["data"].get("onSaleCarList", []):
                year = car_group.get("year", "")
                for power_group in car_group.get("powerList", []):
                    for car in power_group.get("carList", []):
                        car_name = car.get("name", "")
                        spec_name = f"{year}款 {car_name}" if year else car_name
                        results.append({
                            "car_id": car.get("id"),
                            "name": spec_name,
                            "refer_price": car.get("referPrice"),
                            "raw": car,
                        })
            return results
        except Exception:
            return []

    # ---------- Price 采集 ----------

    async def fetch_prices(self, series: CarSeries, cities: list) -> int:
        db = self.db_factory()
        try:
            yiche_specs = db.query(CarSpec).filter(
                CarSpec.series_id == series.id,
                CarSpec.yiche_car_id.isnot(None),
                CarSpec.yc_is_active == True,
            ).all()
        finally:
            db.close()

        if not yiche_specs:
            return 0

        tasks = [
            self._fetch_one(series, spec, city)
            for spec in yiche_specs
            for city in cities
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        total = sum(r for r in results if isinstance(r, int))
        logger.info(f"[YC prices] {series.name}: {total} 条报价")
        return total

    async def _fetch_one(self, series: CarSeries, spec: CarSpec, city: MonitorCity) -> int:
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            if not city.yiche_city_id:
                return 0
            db = self.db_factory()
            try:
                city_id_str = str(city.yiche_city_id)
                items = await self._api_get_prices(
                    str(spec.yiche_car_id), series.yiche_slug, city_id_str
                )
                req_key = f"car={spec.yiche_car_id}&city={city.yiche_city_id}"

                # P0 修复：None = 请求失败（触发熔断），[] = 无数据（正常）
                if items is None:
                    self.breaker.record_failure()
                    write_fetch_log(db, self.task_id, "yiche", series.id,
                                    req_key, "error", "请求失败/超时")
                    db.commit()
                    return 0
                if not items:
                    db.commit()
                    return 0

                self.breaker.record_success()
                today = _cn_today()

                # 第一步：raw 写入
                for item in items:
                    if not item.get("dealer_id") or not item.get("dealer_price"):
                        continue
                    try:
                        price_val = float(item["dealer_price"])
                    except (ValueError, TypeError):
                        continue
                    write_raw_yiche_price(
                        db, self.task_id, series.id,
                        spec.yiche_car_id, city.yiche_city_id, item, price_val,
                    )
                db.commit()

                # 第二步：业务写入
                count = 0
                for item in items:
                    if not item.get("dealer_id") or not item.get("dealer_price"):
                        continue
                    try:
                        price_val = float(item["dealer_price"])
                    except (ValueError, TypeError):
                        continue
                    guide = spec.guide_price
                    fav = None
                    if item.get("favorable_price"):
                        try:
                            fav = float(item["favorable_price"])
                        except (ValueError, TypeError):
                            pass
                    disc = fav if fav else (
                        round(guide - price_val, 2) if guide and price_val < guide else None
                    )
                    dealer = ensure_dealer(
                        db, item.get("dealer_name", ""),
                        city.province, city.name, "4S店",
                        yiche_dealer_id=str(item["dealer_id"]),
                        yiche_name=item.get("dealer_name", ""),
                    )
                    if not dealer:
                        continue
                    count += upsert_dealer_price(
                        db, today, dealer.id, series.id, spec.id,
                        "yiche", price_val, guide, disc, "dealer",
                        json.dumps(item.get("raw", {}), ensure_ascii=False)[:2000],
                    )
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[YC _fetch_one] {series.name} car={spec.yiche_car_id} {city.name}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    async def _api_get_prices(self, car_id: str, serial_id: str, city_id: str) -> list[dict] | None:
        """返回经销商报价列表。None = 请求失败（触发熔断），[] = 无数据（正常）"""
        results = []
        page = 1
        async with httpx.AsyncClient() as client:
            while True:
                param_obj = {
                    "carId": car_id, "serialId": serial_id,
                    "pageSize": 20, "currentPage": page, "areaId": "",
                }
                param_str = json.dumps(param_obj, separators=(",", ":"))
                headers = _yiche_build_headers(param_str, city_id)
                url = (
                    f"https://mapi.yiche.com/web_api/dealer_api/api/v1/dealer/car_dealers"
                    f"?cid={YICHE_PC_CID}&param={urllib.parse.quote(param_str)}"
                )
                # P1: timeout=5s, retry=1（原10s, retry=3）
                resp = await safe_request(
                    client, url, headers,
                    timeout=5, max_retries=1, platform="yiche",
                )
                if resp is None:
                    # 第一页失败 = 请求失败，返回 None 触发熔断
                    # 后续页失败 = 返回已有数据（不丢弃）
                    return None if page == 1 else results
                try:
                    data = resp.json()
                    if data.get("status") != "1" or not data.get("data"):
                        break
                    dl = data["data"].get("list", [])
                    if not dl:
                        break
                    for d in dl:
                        results.append({
                            "dealer_id": d.get("id"),
                            "dealer_name": d.get("vendorNameContainType",
                                                  d.get("fullName", d.get("name", ""))),
                            "dealer_price": d.get("carMinPrice"),
                            "favorable_price": d.get("favorablePrice"),
                            "city_name": d.get("dealerCityName", ""),
                            "raw": d,
                        })
                    count = data["data"].get("count", 0)
                    if page * 20 >= count:
                        break
                    page += 1
                    await asyncio.sleep(random.uniform(0.1, 0.3))
                except Exception:
                    break
        return results
