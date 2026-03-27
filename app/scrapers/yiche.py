"""
易车网采集器（ETL 重构版）

spec 采集：car_list_condition（onSaleCarList 已是在售款）
price 采集：car_dealers（car × city 全量并发）
写入目标：yc_car_spec / yc_dealer / yc_price（Platform Layer）
"""
import json
import hashlib
import asyncio
import random
import logging
import time as _time
import urllib.parse

from app.models import CarSeries, YcCarSpec, City
from app.scrapers.base import (
    safe_request, get_breaker, create_shared_client,
    YICHE_HEADERS, YICHE_PC_CID,
    YICHE_PC_ENCRYPT_KEY, _cn_today, yiche_decrypt,
)
from app.scrapers.db_ops import (
    upsert_yc_spec, deactivate_yc_missing,
    upsert_yc_dealer, upsert_yc_price,
    log_api_call,
)

logger = logging.getLogger(__name__)

YICHE_SEMAPHORE = 10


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
        self._retry_queue = []  # 失败补采队列: [(series, spec, city)]

    async def run(self, series_list: list[CarSeries], phases: list[str] = None) -> int:
        phases = phases or ["specs", "prices"]
        total = 0
        async with create_shared_client() as self._client:
            if "specs" in phases:
                for series in series_list:
                    if series.yiche_slug and series.yiche_slug.isdigit():
                        total += await self.fetch_specs(series)
            # dealers 和 prices 都需要 cities
            need_cities = "dealers" in phases or "prices" in phases
            cities = []
            if need_cities:
                db = self.db_factory()
                try:
                    cities = db.query(City).filter(
                        City.is_active == True,
                        City.yiche_city_id.isnot(None),
                    ).all()
                finally:
                    db.close()
            if "dealers" in phases:
                for series in series_list:
                    if series.yiche_slug and series.yiche_slug.isdigit():
                        total += await self.fetch_dealers(series, cities)
            if "prices" in phases:
                # series 并行：所有车系同时采集
                tasks = [
                    self.fetch_prices(series, cities)
                    for series in series_list
                    if series.yiche_slug and series.yiche_slug.isdigit()
                ]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                total += sum(r for r in results if isinstance(r, int))
        return total

    # ---------- Spec 采集 ----------

    async def fetch_specs(self, series: CarSeries) -> int:
        db = self.db_factory()
        start = _time.monotonic()
        try:
            cars, url, resp_text = await self._api_get_cars(series.yiche_slug)
            duration = int((_time.monotonic() - start) * 1000)

            if cars is None:
                log_api_call(
                    self.db_factory, self.task_id, "yiche", series.id,
                    "specs", url=url or "", success=False,
                    error_type="timeout", error_msg="spec API 失败",
                    response_body=resp_text,
                    duration_ms=duration,
                )
                return 0

            log_api_call(
                self.db_factory, self.task_id, "yiche", series.id,
                "specs", url=url or "", success=True, http_status=200,
                response_body=resp_text,
                duration_ms=duration,
            )

            for car in cars:
                guide = float(car["refer_price"]) if car.get("refer_price") else None
                upsert_yc_spec(db, series.id, self.task_id,
                               car["car_id"], car["name"], guide)
            db.commit()

            active_ids = [c["car_id"] for c in cars if c.get("car_id")]
            deactivate_yc_missing(db, series.id, active_ids)
            db.commit()

            logger.info(f"[YC specs] {series.name}: {len(cars)} 款")
            return len(cars)
        except Exception as e:
            db.rollback()
            logger.error(f"[YC fetch_specs] {series.name}: {e}")
            self.breaker.record_failure()
            return 0
        finally:
            db.close()

    async def _api_get_cars(self, serial_id: str) -> tuple[list[dict] | None, str, str]:
        param_obj = {"serialId": serial_id}
        param_str = json.dumps(param_obj, separators=(",", ":"))
        headers = _yiche_build_headers(param_str)
        url = (
            f"https://mapi.yiche.com/web_api/car_model_api/api/v1/car/car_list_condition"
            f"?cid={YICHE_PC_CID}&param={urllib.parse.quote(param_str)}"
        )
        resp = await safe_request(self._client, url, headers, timeout=10, platform="yiche")
        if resp is None:
            return None, url, ""
        resp_text = resp.text
        try:
            data = resp.json()
            if data.get("status") != "1" or not data.get("data"):
                return [], url, resp_text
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
                        })
            return results, url, resp_text
        except Exception:
            return [], url, resp_text

    # ---------- Dealer 采集 ----------

    async def fetch_dealers(self, series: CarSeries, cities: list) -> int:
        """按车系+城市采集经销商列表 → yc_dealer"""
        if not series.yiche_slug:
            return 0
        db = self.db_factory()
        try:
            car_specs = db.query(YcCarSpec).filter(
                YcCarSpec.series_id == series.id,
                YcCarSpec.is_active == True,
            ).all()
        finally:
            db.close()

        if not car_specs:
            logger.info(f"[YC dealers] {series.name}: 无车型，跳过")
            return 0

        # 取第一个 car_id 即可（同车系经销商基本一致）
        car_id = str(car_specs[0].yc_car_id)
        serial_id = str(series.yiche_slug) if series.yiche_slug else ""

        tasks = [self._fetch_dealers_city(series, car_id, serial_id, city) for city in cities]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        total = sum(r for r in results if isinstance(r, int))
        logger.info(f"[YC dealers] {series.name}: {total} 家经销商（{len(cities)} 城）")
        return total

    async def _fetch_dealers_city(self, series: CarSeries, car_id: str, serial_id: str, city) -> int:
        """单城市经销商采集（复用 car_dealers 接口，只存经销商不存报价）"""
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            db = self.db_factory()
            start = _time.monotonic()
            try:
                city_id = str(city.yiche_city_id) if city.yiche_city_id else ""
                if not city_id:
                    return 0
                items, url, resp_text = await self._api_get_prices(car_id, serial_id, city_id)
                duration = int((_time.monotonic() - start) * 1000)

                if items is None:
                    log_api_call(
                        self.db_factory, self.task_id, "yiche", series.id,
                        "dealers", url=url or "", success=False,
                        error_type="timeout", error_msg="经销商API请求失败",
                        response_body=resp_text, duration_ms=duration,
                        city=city.name,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "yiche", series.id,
                    "dealers", url=url or "", success=True, http_status=200,
                    response_body=resp_text, duration_ms=duration,
                    city=city.name,
                )

                count = 0
                city_id_int = int(city_id)
                for item in items:
                    if not item.get("dealer_id"):
                        continue
                    # 过滤跨城推荐
                    if item.get("dealer_city_id") and item["dealer_city_id"] != city_id_int:
                        continue
                    upsert_yc_dealer(
                        db, self.task_id, str(item["dealer_id"]), item["dealer_name"],
                        "", item.get("city_name", ""),
                        "", address=item.get("address", ""),
                    )
                    count += 1
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[YC _fetch_dealers_city] {series.name} city={city.name}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    # ---------- Price 采集 ----------

    async def fetch_prices(self, series: CarSeries, cities: list) -> int:
        db = self.db_factory()
        try:
            yiche_specs = db.query(YcCarSpec).filter(
                YcCarSpec.series_id == series.id,
                YcCarSpec.is_active == True,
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

        # 补采失败的请求
        if self._retry_queue:
            failed = self._retry_queue.copy()
            self._retry_queue.clear()
            logger.info(f"[YC prices] {series.name}: 补采 {len(failed)} 个失败请求")
            retry_tasks = [self._fetch_one(s, sp, c) for s, sp, c in failed]
            retry_results = await asyncio.gather(*retry_tasks, return_exceptions=True)
            retry_ok = sum(r for r in retry_results if isinstance(r, int))
            total += retry_ok
            still_failed = len(self._retry_queue)
            if still_failed:
                logger.warning(f"[YC prices] {series.name}: 补采后仍有 {still_failed} 个请求失败")
            self._retry_queue.clear()

        logger.info(f"[YC prices] {series.name}: {total} 条报价")
        return total

    async def _fetch_one(self, series: CarSeries, spec: YcCarSpec, city: City) -> int:
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            if not city.yiche_city_id:
                return 0
            db = self.db_factory()
            start = _time.monotonic()
            try:
                city_id_str = str(city.yiche_city_id)
                items, url, resp_text = await self._api_get_prices(
                    str(spec.yc_car_id), series.yiche_slug, city_id_str
                )
                duration = int((_time.monotonic() - start) * 1000)

                if items is None:
                    log_api_call(
                        self.db_factory, self.task_id, "yiche", series.id,
                        "prices", url=url or "",
                        request_params=json.dumps({"carId": spec.yc_car_id, "cityId": city.yiche_city_id}),
                        success=False, error_type="timeout",
                        error_msg="请求失败/超时",
                        response_body=resp_text,
                        duration_ms=duration,
                        city=city.name,
                    )
                    self._retry_queue.append((series, spec, city))
                    return 0
                if not items:
                    log_api_call(
                        self.db_factory, self.task_id, "yiche", series.id,
                        "prices", url=url or "",
                        request_params=json.dumps({"carId": spec.yc_car_id, "cityId": city.yiche_city_id}),
                        success=True, http_status=200,
                        error_type="empty_data",
                        response_body=resp_text,
                        duration_ms=duration,
                        city=city.name,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "yiche", series.id,
                    "prices", url=url or "",
                    request_params=json.dumps({"carId": spec.yc_car_id, "cityId": city.yiche_city_id}),
                    success=True, http_status=200,
                    response_body=resp_text,
                    duration_ms=duration,
                    city=city.name,
                )

                today = _cn_today()
                count = 0
                city_id_int = int(city_id_str)
                for item in items:
                    if not item.get("dealer_id") or not item.get("dealer_price"):
                        continue
                    # 过滤跨城推荐：dealerCityId 必须匹配请求城市
                    if item.get("dealer_city_id") and item["dealer_city_id"] != city_id_int:
                        continue
                    try:
                        price_val = float(item["dealer_price"])
                    except (ValueError, TypeError):
                        continue

                    upsert_yc_dealer(
                        db, self.task_id, str(item["dealer_id"]),
                        item.get("dealer_name", ""),
                        city.province, city.name,
                        "4S店", address=item.get("address", ""),
                    )
                    upsert_yc_price(
                        db, today, self.task_id, series.id,
                        spec.yc_car_id, str(item["dealer_id"]),
                        city.yiche_city_id, price_val,
                    )
                    count += 1
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[YC _fetch_one] {series.name} car={spec.yc_car_id} {city.name}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    async def _api_get_prices(self, car_id: str, serial_id: str, city_id: str) -> tuple[list[dict] | None, str, str]:
        """返回 (经销商报价列表, url, first_resp_text)。None=请求失败，[]=无数据"""
        results = []
        page = 1
        first_url = ""
        first_resp_text = ""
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
            if page == 1:
                first_url = url
            resp = await safe_request(
                self._client, url, headers,
                timeout=5, max_retries=1, platform="yiche",
            )
            if resp is None:
                return (None if page == 1 else results), first_url, first_resp_text
            if page == 1:
                first_resp_text = resp.text
            try:
                data = resp.json()
                if data.get("status") != "1" or not data.get("data"):
                    break
                dl = data["data"].get("list", [])
                if not dl:
                    break
                for d in dl:
                    # 优先解密 fullName，失败则回退 vendorNameContainType
                    name = yiche_decrypt(d.get("fullName", "")) or d.get("vendorNameContainType", d.get("name", ""))
                    address = yiche_decrypt(d.get("address", ""))
                    results.append({
                        "dealer_id": d.get("id"),
                        "dealer_name": name,
                        "dealer_price": d.get("carMinPrice"),
                        "favorable_price": d.get("favorablePrice"),
                        "city_name": d.get("dealerCityName", ""),
                        "dealer_city_id": d.get("dealerCityId"),
                        "address": address,
                    })
                count = data["data"].get("count", 0)
                if page * 20 >= count:
                    break
                page += 1
                await asyncio.sleep(random.uniform(0.1, 0.3))
            except Exception:
                break
        return results, first_url, first_resp_text
