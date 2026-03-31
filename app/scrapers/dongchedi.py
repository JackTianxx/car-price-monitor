"""
懂车帝采集器（三层架构版）

spec 采集：car_list（tab_list[0]=online_all 过滤在售）→ origin_spec
dealer 采集：car_dealer_list（car × city）→ origin_dealer
price 采集：get_car_list（dealer×series）→ origin_price
"""
import json
import re
import asyncio
import random
import logging
import time as _time
import urllib.parse

from app.models import CarSeries, City, Dealer, OriginSpec
from app.scrapers.base import (
    safe_request, get_breaker, create_shared_client,
    DONGCHEDI_HEADERS, DONGCHEDI_AID, _cn_today,
)
from app.scrapers.db_ops import (
    insert_origin_spec, insert_origin_dealer, insert_origin_price,
    log_api_call, extract_short_name,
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
            series_sem = asyncio.Semaphore(5)
            async def _run_with_sem(coro):
                async with series_sem:
                    return await coro
            if "specs" in phases:
                tasks = [_run_with_sem(self.fetch_specs(s)) for s in series_list if s.dongchedi_id]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for r in results:
                    if isinstance(r, int):
                        total += r
                    elif isinstance(r, Exception):
                        logger.error(f"[DCD specs] 车系采集异常: {r}")
            if "dealers" in phases:
                db = self.db_factory()
                try:
                    cities = db.query(City).filter(
                        City.is_active == True,
                        City.dcd_city_name.isnot(None),
                        City.dcd_city_name != "",
                    ).all()
                finally:
                    db.close()
                tasks = [_run_with_sem(self.fetch_dealers(s, cities)) for s in series_list if s.dongchedi_id]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for r in results:
                    if isinstance(r, int):
                        total += r
                    elif isinstance(r, Exception):
                        logger.error(f"[DCD dealers] 车系采集异常: {r}")
            if "prices" in phases:
                db = self.db_factory()
                try:
                    all_dealers = db.query(Dealer).filter(
                        Dealer.dongchedi_dealer_id.isnot(None),
                        Dealer.is_active == True,
                    ).all()
                finally:
                    db.close()
                tasks = [
                    self.fetch_prices(series, all_dealers)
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
            cars, url, resp_text, proxy_ip = await self._api_get_cars(series.dongchedi_id)
            duration = int((_time.monotonic() - start) * 1000)

            if cars is None:
                log_api_call(
                    self.db_factory, self.task_id, "dongchedi", series.id,
                    "specs", url=url or "", success=False,
                    error_type="timeout", error_msg="spec API 失败",
                    response_body=resp_text,
                    duration_ms=duration, proxy_ip=proxy_ip,
                )
                return 0

            log_api_call(
                self.db_factory, self.task_id, "dongchedi", series.id,
                "specs", url=url or "", success=True, http_status=200,
                response_body=resp_text,
                duration_ms=duration, proxy_ip=proxy_ip,
            )

            today = _cn_today()
            for car in cars:
                insert_origin_spec(db, self.task_id, today, "dongchedi",
                                   series.id, car["car_id"], car["car_name"], car.get("guide_price"))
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

    async def _api_get_cars(self, series_id: int) -> tuple[list[dict] | None, str, str, str | None]:
        url = (
            f"https://www.dongchedi.com/motor/pc/car/series/car_list"
            f"?aid={DONGCHEDI_AID}&app_name=auto_web_pc&series_id={series_id}"
            f"&city_name=%E5%8C%97%E4%BA%AC"
        )
        resp = await safe_request(self._client, url, DONGCHEDI_HEADERS,
                                  timeout=10, platform="dongchedi")
        if resp is None:
            return None, url, "", None
        proxy_ip = getattr(resp, "_proxy_ip", None)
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
            return result, url, resp_text, proxy_ip
        except Exception:
            return [], url, resp_text, proxy_ip

    # ---------- Dealer 采集 ----------

    async def fetch_dealers(self, series: CarSeries, cities: list) -> int:
        """按车系+城市采集经销商列表 → dcd_dealer（复用 car_dealer_list 接口）"""
        if not series.dongchedi_id:
            return 0
        db = self.db_factory()
        try:
            origin = db.query(OriginSpec).filter(
                OriginSpec.series_id == series.id,
                OriginSpec.platform == "dongchedi",
            ).order_by(OriginSpec.id.desc()).first()
        finally:
            db.close()

        if not origin:
            logger.info(f"[DCD dealers] {series.name}: 无车型快照，跳过")
            return 0

        # 取一个 car_id 即可（同车系经销商基本一致）
        car_id = int(origin.platform_spec_id)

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
                items, url, resp_text, proxy_ip = await self._api_get_prices(car_id, city.dcd_city_name)
                duration = int((_time.monotonic() - start) * 1000)

                if items is None:
                    log_api_call(
                        self.db_factory, self.task_id, "dongchedi", series.id,
                        "dealers", url=url or "", success=False,
                        error_type="timeout", error_msg="经销商API请求失败",
                        response_body=resp_text, duration_ms=duration,
                        city=city.name, proxy_ip=proxy_ip,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "dongchedi", series.id,
                    "dealers", url=url or "", success=True, http_status=200,
                    response_body=resp_text, duration_ms=duration,
                    city=city.name, proxy_ip=proxy_ip,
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
                    dealer_name = item.get("dealer_name", "")
                    insert_origin_dealer(
                        db, self.task_id, _cn_today(), "dongchedi",
                        dealer_id, dealer_name,
                        extract_short_name(dealer_name),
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

    # ---------- Price 采集（dealer×series 维度） ----------

    async def fetch_prices(self, series: CarSeries, all_dealers: list) -> int:
        """遍历 unified dealer，调用 get_car_list 获取全车型报价"""
        dealers = [d for d in all_dealers if d.dongchedi_dealer_id]

        retry_queue = []
        tasks = [
            self._fetch_dealer_prices(series, dealer, retry_queue)
            for dealer in dealers
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        total = sum(r for r in results if isinstance(r, int))

        for round_num in range(3):
            if not retry_queue:
                break
            failed = retry_queue.copy()
            retry_queue.clear()
            logger.info(f"[DCD prices] {series.name}: 补采第{round_num+1}轮 {len(failed)} 个请求")
            retry_tasks = [self._fetch_dealer_prices(s, d, retry_queue) for s, d in failed]
            retry_results = await asyncio.gather(*retry_tasks, return_exceptions=True)
            retry_ok = sum(r for r in retry_results if isinstance(r, int))
            total += retry_ok
            if len(retry_queue) >= len(failed):
                logger.warning(f"[DCD prices] {series.name}: 补采第{round_num+1}轮无改善，停止")
                break

        logger.info(f"[DCD prices] {series.name}: {total} 条报价（{len(dealers)} 经销商）")
        return total

    async def _fetch_dealer_prices(self, series: CarSeries, dealer, retry_queue: list) -> int:
        """单个经销商的报价采集"""
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            db = self.db_factory()
            start = _time.monotonic()
            try:
                city_name = dealer.city or "北京"
                items, url, resp_text, proxy_ip = await self._api_get_dealer_car_list(
                    series.dongchedi_id, dealer.dongchedi_dealer_id, city_name
                )
                duration = int((_time.monotonic() - start) * 1000)
                params = json.dumps({"series_id": series.dongchedi_id, "dealer_id": dealer.dongchedi_dealer_id, "city": city_name})

                if items is None:
                    log_api_call(
                        self.db_factory, self.task_id, "dongchedi", series.id,
                        "prices", url=url or "", request_params=params,
                        success=False, error_type="timeout",
                        error_msg="dealer报价API请求失败",
                        response_body=resp_text, duration_ms=duration, proxy_ip=proxy_ip,
                    )
                    retry_queue.append((series, dealer))
                    return 0

                if not items:
                    log_api_call(
                        self.db_factory, self.task_id, "dongchedi", series.id,
                        "prices", url=url or "", request_params=params,
                        success=True, http_status=200, error_type="empty_data",
                        response_body=resp_text, duration_ms=duration, proxy_ip=proxy_ip,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "dongchedi", series.id,
                    "prices", url=url or "", request_params=params,
                    success=True, http_status=200,
                    response_body=resp_text, duration_ms=duration, proxy_ip=proxy_ip,
                )

                today = _cn_today()
                count = 0
                for item in items:
                    dcd_car_id = item.get("car_id")
                    price_val = item.get("price")
                    if not dcd_car_id or not price_val:
                        continue

                    guide = item.get("guide_price")
                    disc = round(guide - price_val, 2) if guide and price_val and guide > price_val else None
                    insert_origin_price(
                        db, self.task_id, today, "dongchedi", series.id,
                        platform_dealer_id=str(dealer.dongchedi_dealer_id),
                        platform_spec_id=str(dcd_car_id) if dcd_car_id else None,
                        spec_name=item.get("car_name", ""),
                        dealer_price_val=price_val, guide_price=guide, discount=disc,
                    )
                    count += 1
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[DCD _fetch_dealer_prices] {series.name} dealer={dealer.dongchedi_dealer_id}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    async def _api_get_dealer_car_list(self, series_id: int, dealer_id: str, city_name: str) -> tuple[list[dict] | None, str, str, str | None]:
        """调用 get_car_list 获取经销商某车系全部车型报价"""
        encoded_city = urllib.parse.quote(city_name)
        url = (
            f"https://www.dongchedi.com/motor/pc/car/series/get_car_list"
            f"?aid={DONGCHEDI_AID}&app_name=auto_web_pc"
            f"&series_id={series_id}&dealer_id={dealer_id}"
            f"&city_name={encoded_city}&sale_type=online"
        )
        resp = await safe_request(self._client, url, DONGCHEDI_HEADERS,
                                  timeout=15, platform="dongchedi")
        if resp is None:
            return None, url, "", None
        proxy_ip = getattr(resp, "_proxy_ip", None)
        resp_text = resp.text
        try:
            data = resp.json()
            result = []
            raw_data = data.get("data", [])

            # 带 dealer_id 时返回扁平列表，不带时返回 tab_list 结构
            if isinstance(raw_data, list):
                items = raw_data
            elif isinstance(raw_data, dict):
                items = []
                for tab in raw_data.get("tab_list", [])[:1]:
                    for group in tab.get("data", []):
                        info = group.get("info", {})
                        if isinstance(info, dict) and info.get("car_id"):
                            items.append(info)
            else:
                items = []

            for item in items:
                car_id = item.get("car_id")
                if not car_id:
                    continue

                car_name = item.get("car_name") or item.get("name", "")
                year = item.get("year")
                if year:
                    car_name = f"{year}款 {car_name}"

                # dealer_price: "9.49万" 或 price_y: 94900（分）
                price_str = item.get("dealer_price", "") or item.get("official_price", "")
                price_val = None
                m = re.search(r'([\d.]+)', str(price_str))
                if m:
                    price_val = float(m.group(1))

                guide_str = item.get("official_price", "")
                guide_val = None
                mg = re.search(r'([\d.]+)', str(guide_str))
                if mg:
                    guide_val = float(mg.group(1))

                if price_val:
                    result.append({
                        "car_id": car_id,
                        "car_name": car_name,
                        "price": price_val,
                        "guide_price": guide_val,
                    })
            return result, url, resp_text, proxy_ip
        except Exception:
            return [], url, resp_text, proxy_ip

    async def _api_get_prices(self, car_id: int, city_name: str) -> tuple[list[dict] | None, str, str, str | None]:
        """返回 (经销商报价列表, url, first_resp_text, proxy_ip)。None=请求失败，[]=无数据"""
        encoded_city = urllib.parse.quote(city_name)
        dealers = []
        page = 1
        first_url = ""
        first_resp_text = ""
        first_proxy_ip = None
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
                return (None if page == 1 else dealers), first_url, first_resp_text, first_proxy_ip
            if page == 1:
                first_resp_text = resp.text
                first_proxy_ip = getattr(resp, "_proxy_ip", None)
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
        return dealers, first_url, first_resp_text, first_proxy_ip

