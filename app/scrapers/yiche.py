"""
易车网采集器（ETL 重构版）

spec 采集：car_list_condition（onSaleCarList 已是在售款）
dealer 采集：car_dealers（car × city 全量并发）
写入目标：yc_car_spec / yc_dealer（Platform Layer）
注：prices 阶段暂时跳过，dealer×series 接口待定
"""
import json
import hashlib
import asyncio
import random
import logging
import time as _time
import urllib.parse

from app.models import CarSeries, City, OriginSpec
from app.scrapers.base import (
    safe_request, get_breaker, create_shared_client,
    YICHE_HEADERS, YICHE_PC_CID,
    YICHE_PC_ENCRYPT_KEY, yiche_decrypt, _cn_today,
)
from app.scrapers.db_ops import (
    insert_origin_spec, insert_origin_dealer,
    log_api_call, extract_short_name,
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
        self._retry_queue = []  # 失败补采队列

    async def run(self, series_list: list[CarSeries], phases: list[str] = None) -> int:
        phases = phases or ["specs", "prices"]
        total = 0
        async with create_shared_client() as self._client:
            series_sem = asyncio.Semaphore(5)
            async def _run_with_sem(coro):
                async with series_sem:
                    return await coro
            if "specs" in phases:
                tasks = [_run_with_sem(self.fetch_specs(s)) for s in series_list if s.yiche_slug and s.yiche_slug.isdigit()]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for r in results:
                    if isinstance(r, int):
                        total += r
                    elif isinstance(r, Exception):
                        logger.error(f"[YC specs] 车系采集异常: {r}")
            if "dealers" in phases:
                db = self.db_factory()
                try:
                    cities = db.query(City).filter(
                        City.is_active == True,
                        City.yiche_city_id.isnot(None),
                    ).all()
                finally:
                    db.close()
                tasks = [_run_with_sem(self.fetch_dealers(s, cities)) for s in series_list if s.yiche_slug and s.yiche_slug.isdigit()]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for r in results:
                    if isinstance(r, int):
                        total += r
                    elif isinstance(r, Exception):
                        logger.error(f"[YC dealers] 车系采集异常: {r}")
            if "prices" in phases:
                logger.info("[YC prices] 易车网 dealer×series 接口待定，跳过报价采集")
        return total

    # ---------- Spec 采集 ----------

    async def fetch_specs(self, series: CarSeries) -> int:
        db = self.db_factory()
        start = _time.monotonic()
        try:
            cars, url, resp_text, proxy_ip = await self._api_get_cars(series.yiche_slug)
            duration = int((_time.monotonic() - start) * 1000)

            if cars is None:
                log_api_call(
                    self.db_factory, self.task_id, "yiche", series.id,
                    "specs", url=url or "", success=False,
                    error_type="timeout", error_msg="spec API 失败",
                    response_body=resp_text,
                    duration_ms=duration, proxy_ip=proxy_ip,
                )
                return 0

            log_api_call(
                self.db_factory, self.task_id, "yiche", series.id,
                "specs", url=url or "", success=True, http_status=200,
                response_body=resp_text,
                duration_ms=duration, proxy_ip=proxy_ip,
            )

            today = _cn_today()
            for car in cars:
                guide = float(car["refer_price"]) if car.get("refer_price") else None
                insert_origin_spec(db, self.task_id, today, "yiche",
                                   series.id, car["car_id"], car["name"], guide)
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

    async def _api_get_cars(self, serial_id: str) -> tuple[list[dict] | None, str, str, str | None]:
        param_obj = {"serialId": serial_id}
        param_str = json.dumps(param_obj, separators=(",", ":"))
        headers = _yiche_build_headers(param_str)
        url = (
            f"https://mapi.yiche.com/web_api/car_model_api/api/v1/car/car_list_condition"
            f"?cid={YICHE_PC_CID}&param={urllib.parse.quote(param_str)}"
        )
        resp = await safe_request(self._client, url, headers, timeout=10, platform="yiche")
        if resp is None:
            return None, url, "", None
        proxy_ip = getattr(resp, "_proxy_ip", None)
        resp_text = resp.text
        try:
            data = resp.json()
            if data.get("status") != "1" or not data.get("data"):
                return [], url, resp_text, proxy_ip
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
            return results, url, resp_text, proxy_ip
        except Exception:
            return [], url, resp_text, proxy_ip

    # ---------- Dealer 采集 ----------

    async def fetch_dealers(self, series: CarSeries, cities: list) -> int:
        """按车系+城市采集经销商列表 → yc_dealer"""
        if not series.yiche_slug:
            return 0
        db = self.db_factory()
        try:
            origin = db.query(OriginSpec).filter(
                OriginSpec.series_id == series.id,
                OriginSpec.platform == "yiche",
            ).order_by(OriginSpec.id.desc()).first()
        finally:
            db.close()

        if not origin:
            logger.info(f"[YC dealers] {series.name}: 无车型快照，跳过")
            return 0

        # 取一个 car_id 即可（同车系经销商基本一致）
        car_id = str(origin.platform_spec_id)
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
                items, url, resp_text, proxy_ip = await self._api_get_prices(car_id, serial_id, city_id)
                duration = int((_time.monotonic() - start) * 1000)

                if items is None:
                    log_api_call(
                        self.db_factory, self.task_id, "yiche", series.id,
                        "dealers", url=url or "", success=False,
                        error_type="timeout", error_msg="经销商API请求失败",
                        response_body=resp_text, duration_ms=duration,
                        city=city.name, proxy_ip=proxy_ip,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "yiche", series.id,
                    "dealers", url=url or "", success=True, http_status=200,
                    response_body=resp_text, duration_ms=duration,
                    city=city.name, proxy_ip=proxy_ip,
                )

                count = 0
                city_id_int = int(city_id)
                for item in items:
                    if not item.get("dealer_id"):
                        continue
                    # 过滤跨城推荐
                    if item.get("dealer_city_id") and item["dealer_city_id"] != city_id_int:
                        continue
                    dealer_name = item["dealer_name"]
                    insert_origin_dealer(
                        db, self.task_id, _cn_today(), "yiche",
                        str(item["dealer_id"]), dealer_name,
                        extract_short_name(dealer_name),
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

    # ---------- Price API (dealer 采集复用) ----------

    async def _api_get_prices(self, car_id: str, serial_id: str, city_id: str) -> tuple[list[dict] | None, str, str, str | None]:
        """返回 (经销商报价列表, url, first_resp_text, proxy_ip)。None=请求失败，[]=无数据"""
        results = []
        page = 1
        first_url = ""
        first_resp_text = ""
        first_proxy_ip = None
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
                return (None if page == 1 else results), first_url, first_resp_text, first_proxy_ip
            if page == 1:
                first_resp_text = resp.text
                first_proxy_ip = getattr(resp, "_proxy_ip", None)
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
        return results, first_url, first_resp_text, first_proxy_ip
