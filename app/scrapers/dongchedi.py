"""
懂车帝采集器（ETL 重构版）

spec 采集：car_list（tab_list[0]=online_all 过滤在售）
price 采集：car_dealer_list（car × city 全量并发）
写入目标：dcd_car_spec / dcd_dealer / dcd_price（Platform Layer）
"""
import json
import re
import asyncio
import random
import logging
import time as _time
import urllib.parse

from app.models import CarSeries, DcdCarSpec, City
from app.scrapers.base import (
    safe_request, get_breaker, create_shared_client,
    DONGCHEDI_HEADERS, DONGCHEDI_AID, _cn_today,
)
from app.scrapers.db_ops import (
    upsert_dcd_spec, deactivate_dcd_missing,
    upsert_dcd_dealer, upsert_dcd_price,
    log_api_call,
    parse_city_from_address,
)

logger = logging.getLogger(__name__)

DCD_SEMAPHORE = 15


class DongchediScraper:
    def __init__(self, db_factory, task_id: int):
        self.db_factory = db_factory
        self.task_id = task_id
        self.breaker = get_breaker("dongchedi")
        self.sem = asyncio.Semaphore(DCD_SEMAPHORE)
        self._retry_queue = []  # 失败补采队列: [(series, spec, city)]

    async def run(self, series_list: list[CarSeries], phases: list[str] = None) -> int:
        phases = phases or ["specs", "prices"]
        total = 0
        async with create_shared_client() as self._client:
            if "specs" in phases:
                for series in series_list:
                    if series.dongchedi_id:
                        total += await self.fetch_specs(series)
            # dealers 和 prices 都需要 cities
            need_cities = "dealers" in phases or "prices" in phases
            cities = []
            if need_cities:
                db = self.db_factory()
                try:
                    cities = db.query(City).filter(
                        City.is_active == True,
                        City.dcd_city_name.isnot(None),
                        City.dcd_city_name != "",
                    ).all()
                finally:
                    db.close()
            if "dealers" in phases:
                for series in series_list:
                    if series.dongchedi_id:
                        total += await self.fetch_dealers(series, cities)
            if "prices" in phases:
                # series 并行：所有车系同时采集
                tasks = [
                    self.fetch_prices(series, cities)
                    for series in series_list if series.dongchedi_id
                ]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                total += sum(r for r in results if isinstance(r, int))
        return total

    # ---------- Spec 采集 ----------

    async def fetch_specs(self, series: CarSeries) -> int:
        db = self.db_factory()
        start = _time.monotonic()
        try:
            cars, url, resp_text = await self._api_get_cars(series.dongchedi_id)
            duration = int((_time.monotonic() - start) * 1000)

            if cars is None:
                log_api_call(
                    self.db_factory, self.task_id, "dongchedi", series.id,
                    "specs", url=url or "", success=False,
                    error_type="timeout", error_msg="spec API 失败",
                    response_body=resp_text,
                    duration_ms=duration,
                )
                return 0

            log_api_call(
                self.db_factory, self.task_id, "dongchedi", series.id,
                "specs", url=url or "", success=True, http_status=200,
                response_body=resp_text,
                duration_ms=duration,
            )

            for car in cars:
                upsert_dcd_spec(db, series.id, self.task_id,
                                car["car_id"], car["car_name"], car.get("guide_price"))
            db.commit()

            active_ids = [c["car_id"] for c in cars if c.get("car_id")]
            deactivate_dcd_missing(db, series.id, active_ids)
            db.commit()

            logger.info(f"[DCD specs] {series.name}: {len(cars)} 款")
            return len(cars)
        except Exception as e:
            db.rollback()
            logger.error(f"[DCD fetch_specs] {series.name}: {e}")
            self.breaker.record_failure()
            return 0
        finally:
            db.close()

    async def _api_get_cars(self, series_id: int) -> tuple[list[dict] | None, str, str]:
        url = (
            f"https://www.dongchedi.com/motor/pc/car/series/car_list"
            f"?aid={DONGCHEDI_AID}&app_name=auto_web_pc&series_id={series_id}"
            f"&city_name=%E5%8C%97%E4%BA%AC"
        )
        resp = await safe_request(self._client, url, DONGCHEDI_HEADERS,
                                  timeout=10, platform="dongchedi")
        if resp is None:
            return None, url, ""
        resp_text = resp.text
        try:
            data = resp.json()
            result = []
            tab_list = data.get("data", {}).get("tab_list", [])
            current_year = ""
            for tab in tab_list[:1]:
                for group in tab.get("data", []):
                    info = group.get("info", {})
                    if not isinstance(info, dict):
                        continue
                    car_id = info.get("car_id")
                    car_name = info.get("name", "")

                    if not car_id:
                        # 分组头（type=1137）或分隔符，尝试提取年款
                        year_match = re.match(r'(\d{4}款)', car_name)
                        if year_match:
                            current_year = year_match.group(1)
                        continue

                    # 有 car_id 的具体车型，拼接年款前缀
                    spec_name = f"{current_year} {car_name}" if current_year else car_name

                    guide_price_str = info.get("price", "")
                    guide_price = None
                    m = re.search(r'([\d.]+)', guide_price_str)
                    if m:
                        guide_price = float(m.group(1))
                    result.append({
                        "car_id": car_id,
                        "car_name": spec_name,
                        "guide_price": guide_price,
                    })
            return result, url, resp_text
        except Exception:
            return [], url, resp_text

    # ---------- Dealer 采集 ----------

    async def fetch_dealers(self, series: CarSeries, cities: list) -> int:
        """按车系+城市采集经销商列表 → dcd_dealer（复用 car_dealer_list 接口）"""
        if not series.dongchedi_id:
            return 0
        db = self.db_factory()
        try:
            car_specs = db.query(DcdCarSpec).filter(
                DcdCarSpec.series_id == series.id,
                DcdCarSpec.is_active == True,
            ).all()
        finally:
            db.close()

        if not car_specs:
            logger.info(f"[DCD dealers] {series.name}: 无车型，跳过")
            return 0

        # 取第一个 car_id 即可（同车系经销商基本一致）
        car_id = car_specs[0].dcd_car_id

        tasks = [self._fetch_dealers_city(series, car_id, city) for city in cities]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        total = sum(r for r in results if isinstance(r, int))
        logger.info(f"[DCD dealers] {series.name}: {total} 家经销商（{len(cities)} 城）")
        return total

    async def _fetch_dealers_city(self, series: CarSeries, car_id: int, city) -> int:
        """单城市经销商采集（复用 car_dealer_list 接口，只存经销商不存报价）"""
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            db = self.db_factory()
            start = _time.monotonic()
            try:
                items, url, resp_text = await self._api_get_prices(car_id, city.dcd_city_name)
                duration = int((_time.monotonic() - start) * 1000)

                if items is None:
                    log_api_call(
                        self.db_factory, self.task_id, "dongchedi", series.id,
                        "dealers", url=url or "", success=False,
                        error_type="timeout", error_msg="经销商API请求失败",
                        response_body=resp_text, duration_ms=duration,
                        city=city.name,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "dongchedi", series.id,
                    "dealers", url=url or "", success=True, http_status=200,
                    response_body=resp_text, duration_ms=duration,
                    city=city.name,
                )

                count = 0
                seen = set()
                query_city = city.dcd_city_name
                for item in items:
                    dealer_id = str(item.get("dealer_id") or item.get("dealer_id_v2", ""))
                    if not dealer_id or dealer_id in seen:
                        continue
                    seen.add(dealer_id)
                    address = item.get("address", "")
                    real_city = parse_city_from_address(address)
                    # 跨城过滤：地址能解析出城市且不匹配查询城市 → 跳过
                    if real_city and real_city != query_city:
                        continue
                    upsert_dcd_dealer(
                        db, self.task_id, dealer_id,
                        item.get("dealer_name", ""),
                        city.province, real_city or query_city,
                        item.get("dealer_type_name", "4S店"),
                        address=address,
                    )
                    count += 1
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[DCD _fetch_dealers_city] {series.name} city={city.dcd_city_name}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    # ---------- Price 采集 ----------

    async def fetch_prices(self, series: CarSeries, cities: list) -> int:
        db = self.db_factory()
        try:
            car_specs = db.query(DcdCarSpec).filter(
                DcdCarSpec.series_id == series.id,
                DcdCarSpec.is_active == True,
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

        # 补采失败的请求
        if self._retry_queue:
            failed = self._retry_queue.copy()
            self._retry_queue.clear()
            logger.info(f"[DCD prices] {series.name}: 补采 {len(failed)} 个失败请求")
            retry_tasks = [self._fetch_one(s, sp, c) for s, sp, c in failed]
            retry_results = await asyncio.gather(*retry_tasks, return_exceptions=True)
            retry_ok = sum(r for r in retry_results if isinstance(r, int))
            total += retry_ok
            still_failed = len(self._retry_queue)
            if still_failed:
                logger.warning(f"[DCD prices] {series.name}: 补采后仍有 {still_failed} 个请求失败")
            self._retry_queue.clear()

        logger.info(f"[DCD prices] {series.name}: {total} 条报价")
        return total

    async def _fetch_one(self, series: CarSeries, spec: DcdCarSpec, city: City) -> int:
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            city_name = city.dcd_city_name or city.name
            db = self.db_factory()
            start = _time.monotonic()
            try:
                items, url, resp_text = await self._api_get_prices(spec.dcd_car_id, city_name)
                duration = int((_time.monotonic() - start) * 1000)

                if items is None:
                    log_api_call(
                        self.db_factory, self.task_id, "dongchedi", series.id,
                        "prices", url=url or "",
                        request_params=json.dumps({"car_id": spec.dcd_car_id, "city": city_name}),
                        success=False, error_type="timeout",
                        error_msg="价格API请求失败",
                        response_body=resp_text,
                        duration_ms=duration,
                        city=city.name,
                    )
                    self._retry_queue.append((series, spec, city))
                    return 0
                if not items:
                    log_api_call(
                        self.db_factory, self.task_id, "dongchedi", series.id,
                        "prices", url=url or "",
                        request_params=json.dumps({"car_id": spec.dcd_car_id, "city": city_name}),
                        success=True, http_status=200,
                        error_type="empty_data",
                        response_body=resp_text,
                        duration_ms=duration,
                        city=city.name,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "dongchedi", series.id,
                    "prices", url=url or "",
                    request_params=json.dumps({"car_id": spec.dcd_car_id, "city": city_name}),
                    success=True, http_status=200,
                    response_body=resp_text,
                    duration_ms=duration,
                    city=city.name,
                )

                today = _cn_today()
                count = 0
                for item in items:
                    price_match = re.search(r'([\d.]+)', item.get("dealer_price", ""))
                    if not price_match:
                        continue
                    price_val = float(price_match.group(1))
                    discount_match = re.search(r'([\d.]+)', item.get("discount_amt", ""))
                    disc = float(discount_match.group(1)) if discount_match else None

                    dcd_dealer_id = str(item.get("dealer_id") or item.get("dealer_id_v2", ""))
                    if not dcd_dealer_id:
                        continue

                    # 跨城过滤：地址能解析出城市且不匹配查询城市 → 跳过
                    address = item.get("address", "")
                    real_city = parse_city_from_address(address)
                    if real_city and real_city != city_name:
                        continue
                    dealer_city = real_city or city_name

                    # 同 dealer+car 跨城重复由 DB 唯一约束自动去重（upsert）
                    upsert_dcd_dealer(
                        db, self.task_id, dcd_dealer_id,
                        item.get("dealer_name", ""),
                        city.province, dealer_city,
                        item.get("dealer_type_name", "4S店"),
                        address=address,
                    )
                    upsert_dcd_price(
                        db, today, self.task_id, series.id,
                        spec.dcd_car_id, dcd_dealer_id,
                        dealer_city, price_val, disc,
                    )
                    count += 1
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[DCD _fetch_one] {series.name} car={spec.dcd_car_id} {city_name}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    async def _api_get_prices(self, car_id: int, city_name: str) -> tuple[list[dict] | None, str, str]:
        """返回 (经销商报价列表, url, first_resp_text)。None=请求失败，[]=无数据"""
        encoded_city = urllib.parse.quote(city_name)
        dealers = []
        page = 1
        first_url = ""
        first_resp_text = ""
        while True:
            url = (
                f"https://www.dongchedi.com/motor/pc/car/series/car_dealer_list"
                f"?aid={DONGCHEDI_AID}&app_name=auto_web_pc&car_id={car_id}"
                f"&city_name={encoded_city}&sort_type=3&recall_cisn=1&page={page}&page_size=50"
            )
            if page == 1:
                first_url = url
            resp = await safe_request(self._client, url, DONGCHEDI_HEADERS,
                                      timeout=15, platform="dongchedi")
            if resp is None:
                return (None if page == 1 else dealers), first_url, first_resp_text
            if page == 1:
                first_resp_text = resp.text
            try:
                data = resp.json()
                raw_data = data.get("data", [])
                if isinstance(raw_data, list):
                    page_items = raw_data
                elif isinstance(raw_data, dict):
                    page_items = raw_data.get("dealer_list", [])
                    if not isinstance(page_items, list):
                        page_items = []
                else:
                    break
                if not page_items:
                    break
                for d in page_items:
                    dealers.append({
                        "dealer_id": d.get("dealer_id") or d.get("dealer_id_v2", ""),
                        "dealer_name": d.get("dealer_name", ""),
                        "dealer_price": d.get("dealer_price", ""),
                        "discount_amt": d.get("discount_amt", ""),
                        "dealer_type_name": "4S店",
                        "address": d.get("address", ""),
                    })
                if len(page_items) < 50:
                    break
                page += 1
                await asyncio.sleep(random.uniform(0.1, 0.2))
            except Exception:
                break
        return dealers, first_url, first_resp_text

