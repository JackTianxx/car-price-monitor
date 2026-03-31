"""
汽车之家采集器（三层架构版）

spec 采集：getspeclistresponse（state=20/30 过滤在售）→ origin_spec
dealer 采集：GetDealerListSeriesNew（按省份）→ origin_dealer
price 采集：getdealerspeclist（dealer×series）→ origin_price
"""
import json
import asyncio
import random
import logging
import time as _time

from app.models import CarSeries, City, Dealer
from app.scrapers.base import (
    safe_request, get_breaker, create_shared_client, AUTOHOME_HEADERS, _cn_today,
)
from app.scrapers.db_ops import (
    insert_origin_spec, insert_origin_dealer, insert_origin_price,
    log_api_call, extract_short_name,
)

logger = logging.getLogger(__name__)

AUTOHOME_SEMAPHORE = 20


class AutohomeScraper:
    def __init__(self, db_factory, task_id: int):
        self.db_factory = db_factory
        self.task_id = task_id
        self.breaker = get_breaker("autohome")
        self.sem = asyncio.Semaphore(AUTOHOME_SEMAPHORE)
        self._retry_queue = []  # 失败补采队列: [(series, spec, city)]

    async def run(self, series_list: list[CarSeries], phases: list[str] = None) -> int:
        phases = phases or ["specs", "prices"]
        total = 0
        async with create_shared_client() as self._client:
            series_sem = asyncio.Semaphore(5)  # 最多5个车系同时采集
            async def _run_with_sem(coro):
                async with series_sem:
                    return await coro
            if "specs" in phases:
                tasks = [_run_with_sem(self.fetch_specs(s)) for s in series_list if s.autohome_id]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for r in results:
                    if isinstance(r, int):
                        total += r
                    elif isinstance(r, Exception):
                        logger.error(f"[AH specs] 车系采集异常: {r}")
            if "dealers" in phases:
                tasks = [_run_with_sem(self.fetch_dealers(s)) for s in series_list if s.autohome_id]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for r in results:
                    if isinstance(r, int):
                        total += r
                    elif isinstance(r, Exception):
                        logger.error(f"[AH dealers] 车系采集异常: {r}")
            if "prices" in phases:
                db = self.db_factory()
                try:
                    all_dealers = db.query(Dealer).filter(
                        Dealer.autohome_dealer_id.isnot(None),
                        Dealer.is_active == True,
                    ).all()
                finally:
                    db.close()
                tasks = [
                    self.fetch_prices(series, all_dealers)
                    for series in series_list if series.autohome_id
                ]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                total += sum(r for r in results if isinstance(r, int))
        return total

    # ---------- Spec 采集 ----------

    async def fetch_specs(self, series: CarSeries) -> int:
        """采集车型列表 → ah_car_spec"""
        db = self.db_factory()
        start = _time.monotonic()
        try:
            specs, url, resp_text, proxy_ip = await self._api_get_specs(series.autohome_id)
            duration = int((_time.monotonic() - start) * 1000)

            if specs is None:
                log_api_call(
                    self.db_factory, self.task_id, "autohome", series.id,
                    "specs", url=url or "", success=False,
                    error_type="timeout", error_msg="spec API 请求失败",
                    response_body=resp_text,
                    duration_ms=duration, proxy_ip=proxy_ip,
                )
                return 0

            log_api_call(
                self.db_factory, self.task_id, "autohome", series.id,
                "specs", url=url or "", success=True, http_status=200,
                response_body=resp_text,
                duration_ms=duration, proxy_ip=proxy_ip,
            )

            today = _cn_today()
            for spec in specs:
                guide = round(spec["guide_price"] / 10000, 2) if spec.get("guide_price") else None
                insert_origin_spec(db, self.task_id, today, "autohome",
                                   series.id, spec["spec_id"], spec["spec_name"], guide)
            db.commit()

            logger.info(f"[AH specs] {series.name}: {len(specs)} 款")
            return len(specs)
        except Exception as e:
            db.rollback()
            logger.error(f"[AH fetch_specs] {series.name}: {e}")
            self.breaker.record_failure()
            return 0
        finally:
            db.close()

    async def _api_get_specs(self, series_id: int) -> tuple[list[dict] | None, str, str, str | None]:
        """返回 (在售车型列表, url, resp_text, proxy_ip)。None 表示请求失败"""
        url = (
            f"https://www.autohome.com.cn/web-main/car/series/getspeclistresponse"
            f"?seriesid={series_id}&tagid=1&tagname=&cityid=0"
        )
        resp = await safe_request(self._client, url, AUTOHOME_HEADERS,
                                  platform="autohome", timeout=10)
        if resp is None:
            return None, url, "", None
        proxy_ip = getattr(resp, "_proxy_ip", None)
        resp_text = resp.text
        try:
            data = resp.json()
        except Exception:
            return None, url, resp_text, proxy_ip
        if data.get("returncode") != 0 or not data.get("result"):
            return [], url, resp_text, proxy_ip
        specs = []
        specinfo = data["result"].get("specinfo", {})
        for yeargroup in specinfo.get("speclist", []):
            for group in yeargroup.get("yearspeclist", []):
                for spec in group.get("speclist", []):
                    state = spec.get("state")
                    if state not in (20, 30):
                        continue
                    specs.append({
                        "spec_id": spec.get("id"),
                        "spec_name": spec.get("name", ""),
                        "guide_price": spec.get("minprice", 0),
                        "state": state,
                    })
        return specs, url, resp_text, proxy_ip

    # ---------- Dealer 采集 ----------

    async def fetch_dealers(self, series: CarSeries) -> int:
        """按车系+省份采集经销商列表 → ah_dealer"""
        if not series.autohome_id:
            return 0
        db = self.db_factory()
        try:
            provinces = db.query(City.province_id).filter(
                City.is_active == True,
                City.province_id.isnot(None),
            ).distinct().all()
            province_ids = [p[0] for p in provinces if p[0]]
        finally:
            db.close()

        total = 0
        for province_id in province_ids:
            total += await self._fetch_dealers_province(series, province_id)
        logger.info(f"[AH dealers] {series.name}: {total} 家经销商（{len(province_ids)} 省）")
        return total

    async def _fetch_dealers_province(self, series: CarSeries, province_id: int) -> int:
        """单省份经销商采集"""
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            db = self.db_factory()
            start = _time.monotonic()
            try:
                items, url, resp_text, proxy_ip = await self._api_get_dealers(series.autohome_id, province_id)
                duration = int((_time.monotonic() - start) * 1000)
                params = json.dumps({"seriesId": series.autohome_id, "provinceId": province_id})

                if items is None:
                    log_api_call(
                        self.db_factory, self.task_id, "autohome", series.id,
                        "dealers", url=url or "", request_params=params,
                        success=False, error_type="timeout", error_msg="经销商API请求失败",
                        response_body=resp_text, duration_ms=duration, proxy_ip=proxy_ip,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "autohome", series.id,
                    "dealers", url=url or "", request_params=params,
                    success=True, http_status=200,
                    response_body=resp_text, duration_ms=duration, proxy_ip=proxy_ip,
                )

                count = 0
                for item in items:
                    if not item.get("dealer_id"):
                        continue
                    insert_origin_dealer(
                        db, self.task_id, _cn_today(), "autohome",
                        item["dealer_id"], item["dealer_name"],
                        item.get("short_name", ""),
                        item.get("province", ""), item.get("city", ""),
                        item.get("dealer_type", "4S店"),
                        address=item.get("address", ""),
                    )
                    count += 1
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[AH _fetch_dealers_province] {series.name} province={province_id}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    async def _api_get_dealers(self, series_id: int, province_id: int) -> tuple[list[dict] | None, str, str, str | None]:
        """按车系+省份查经销商列表。返回 (经销商列表, url, first_resp_text, proxy_ip)"""
        dealers = []
        page = 1
        first_url = ""
        first_resp_text = ""
        first_proxy_ip = None
        while True:
            url = (
                f"https://autoapi.autohome.com.cn/jxsjs/ics/yhz/dealerlq/v1/dealerlist/list/"
                f"GetDealerListSeriesNew?_appid=pc&sellPhoneType=1&isNeedDealerImg=0"
                f"&seriesId={series_id}&cityId=0&provinceId={province_id}"
                f"&countyId=0&pageIndex={page}&pageSize=50&orderType=0"
            )
            if page == 1:
                first_url = url
            resp = await safe_request(self._client, url, AUTOHOME_HEADERS, platform="autohome")
            if resp is None:
                return (None if page == 1 else dealers), first_url, first_resp_text, first_proxy_ip
            if page == 1:
                first_resp_text = resp.text
                first_proxy_ip = getattr(resp, "_proxy_ip", None)
            try:
                data = resp.json()
            except Exception:
                break
            if data.get("returncode") != 0 or not data.get("result"):
                break
            result = data["result"]
            dealer_list = result.get("list", [])
            if not dealer_list:
                break
            for d in dealer_list:
                info = d.get("dealerInfoBaseOut", {})
                dealers.append({
                    "dealer_id": d.get("dealerId"),
                    "dealer_name": info.get("dealerName", ""),
                    "short_name": info.get("companySimple", ""),
                    "province": info.get("provinceName", ""),
                    "city": info.get("cityName", ""),
                    "dealer_type": info.get("kindStr") or ("4S店" if info.get("kindId") == 1 else ""),
                    "address": info.get("address", ""),
                })
            if page >= result.get("pagecount", 1):
                break
            page += 1
            await asyncio.sleep(random.uniform(0.05, 0.1))
        return dealers, first_url, first_resp_text, first_proxy_ip

    # ---------- Price 采集（dealer×series 维度） ----------

    async def fetch_prices(self, series: CarSeries, all_dealers: list) -> int:
        """遍历 unified dealer，调用 getdealerspeclist 获取全车型报价"""
        dealers = [d for d in all_dealers if d.autohome_dealer_id]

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
            logger.info(f"[AH prices] {series.name}: 补采第{round_num+1}轮 {len(failed)} 个请求")
            retry_tasks = [self._fetch_dealer_prices(s, d, retry_queue) for s, d in failed]
            retry_results = await asyncio.gather(*retry_tasks, return_exceptions=True)
            retry_ok = sum(r for r in retry_results if isinstance(r, int))
            total += retry_ok
            if len(retry_queue) >= len(failed):
                logger.warning(f"[AH prices] {series.name}: 补采第{round_num+1}轮无改善，停止")
                break

        logger.info(f"[AH prices] {series.name}: {total} 条报价（{len(dealers)} 经销商）")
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
                items, url, resp_text, proxy_ip = await self._api_get_dealer_speclist(
                    dealer.autohome_dealer_id, series.autohome_id
                )
                duration = int((_time.monotonic() - start) * 1000)
                params = json.dumps({"dealerId": dealer.autohome_dealer_id, "seriesId": series.autohome_id})

                if items is None:
                    log_api_call(
                        self.db_factory, self.task_id, "autohome", series.id,
                        "prices", url=url or "", request_params=params,
                        success=False, error_type="timeout",
                        error_msg="dealer报价API请求失败",
                        response_body=resp_text, duration_ms=duration, proxy_ip=proxy_ip,
                    )
                    retry_queue.append((series, dealer))
                    return 0

                if not items:
                    log_api_call(
                        self.db_factory, self.task_id, "autohome", series.id,
                        "prices", url=url or "", request_params=params,
                        success=True, http_status=200, error_type="empty_data",
                        response_body=resp_text, duration_ms=duration, proxy_ip=proxy_ip,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "autohome", series.id,
                    "prices", url=url or "", request_params=params,
                    success=True, http_status=200,
                    response_body=resp_text, duration_ms=duration, proxy_ip=proxy_ip,
                )

                today = _cn_today()
                count = 0
                for item in items:
                    ah_spec_id = item.get("spec_id")
                    news_p = item.get("news_price", 0)
                    orig_p = item.get("original_price", 0)
                    if not news_p and not orig_p:
                        continue
                    d_price = round(news_p / 10000, 2) if news_p else None
                    guide = round(orig_p / 10000, 2) if orig_p else None
                    disc = round(guide - d_price, 2) if guide and d_price and guide > d_price else None

                    insert_origin_price(
                        db, self.task_id, today, "autohome", series.id,
                        platform_dealer_id=str(dealer.autohome_dealer_id),
                        platform_spec_id=str(ah_spec_id) if ah_spec_id else None,
                        spec_name=item.get("spec_name", ""),
                        dealer_price_val=d_price, guide_price=guide, discount=disc,
                    )
                    count += 1
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[AH _fetch_dealer_prices] {series.name} dealer={dealer.autohome_dealer_id}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    async def _api_get_dealer_speclist(self, dealer_id: int, series_id: int) -> tuple[list[dict] | None, str, str, str | None]:
        """调用 getdealerspeclist 获取经销商某车系全部车型报价"""
        url = (
            f"https://dealer.autohome.com.cn/api/dealerlq/car/dealercars/getdealerspeclist"
            f"?_appid=pc&dealerId={dealer_id}&seriesId={series_id}"
        )
        resp = await safe_request(self._client, url, AUTOHOME_HEADERS, platform="autohome", timeout=10)
        if resp is None:
            return None, url, "", None
        proxy_ip = getattr(resp, "_proxy_ip", None)
        resp_text = resp.text
        try:
            data = resp.json()
            if data.get("returncode") != 0 or not data.get("result"):
                return [], url, resp_text, proxy_ip
            specs = []
            result = data["result"]
            # result 可能是 [{groupName, list: [...]}] 分组结构，也可能是 {list: [...]}
            groups = result if isinstance(result, list) else [result]
            for group in groups:
                for item in group.get("list", []):
                    specs.append({
                        "spec_id": item.get("specId") or item.get("specid"),
                        "spec_name": item.get("specName") or item.get("specname", ""),
                        "news_price": item.get("newsPrice") or item.get("minNewsprice") or 0,
                        "original_price": item.get("fctMinPrice") or item.get("minOriginalprice") or 0,
                    })
            return specs, url, resp_text, proxy_ip
        except Exception:
            return [], url, resp_text, proxy_ip
