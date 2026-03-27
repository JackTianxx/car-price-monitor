"""
汽车之家采集器（ETL 重构版）

spec 采集：getspeclistresponse（state=20/30 过滤在售）
price 采集：GetDealerListSpecNew（spec × city 全量并发）
写入目标：ah_car_spec / ah_dealer / ah_price（Platform Layer）
"""
import json
import asyncio
import random
import logging
import time as _time
import httpx

from app.models import CarSeries, AhCarSpec, City
from app.scrapers.base import (
    safe_request, get_breaker, AUTOHOME_HEADERS, _cn_today,
)
from app.scrapers.db_ops import (
    upsert_ah_spec, deactivate_ah_missing,
    upsert_ah_dealer, upsert_ah_price,
    log_api_call,
)

logger = logging.getLogger(__name__)

AUTOHOME_SEMAPHORE = 10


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
        if "specs" in phases:
            for series in series_list:
                if series.autohome_id:
                    total += await self.fetch_specs(series)
        if "dealers" in phases:
            for series in series_list:
                if series.autohome_id:
                    total += await self.fetch_dealers(series)
        if "prices" in phases:
            db = self.db_factory()
            try:
                cities = db.query(City).filter(
                    City.is_active == True,
                    City.ah_city_id.isnot(None),
                ).all()
            finally:
                db.close()
            for series in series_list:
                if series.autohome_id:
                    total += await self.fetch_prices(series, cities)
        return total

    # ---------- Spec 采集 ----------

    async def fetch_specs(self, series: CarSeries) -> int:
        """采集车型列表 → ah_car_spec"""
        db = self.db_factory()
        start = _time.monotonic()
        try:
            specs, url, resp_text = await self._api_get_specs(series.autohome_id)
            duration = int((_time.monotonic() - start) * 1000)

            if specs is None:
                log_api_call(
                    self.db_factory, self.task_id, "autohome", series.id,
                    "specs", url=url or "", success=False,
                    error_type="timeout", error_msg="spec API 请求失败",
                    response_body=resp_text,
                    duration_ms=duration,
                )
                return 0

            log_api_call(
                self.db_factory, self.task_id, "autohome", series.id,
                "specs", url=url or "", success=True, http_status=200,
                response_body=resp_text,
                duration_ms=duration,
            )

            for spec in specs:
                guide = round(spec["guide_price"] / 10000, 2) if spec.get("guide_price") else None
                upsert_ah_spec(db, series.id, self.task_id,
                               spec["spec_id"], spec["spec_name"], guide)
            db.commit()

            active_ids = [s["spec_id"] for s in specs if s.get("spec_id")]
            deactivate_ah_missing(db, series.id, active_ids)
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

    async def _api_get_specs(self, series_id: int) -> tuple[list[dict] | None, str, str]:
        """返回 (在售车型列表, url, resp_text)。None 表示请求失败"""
        url = (
            f"https://www.autohome.com.cn/web-main/car/series/getspeclistresponse"
            f"?seriesid={series_id}&tagid=1&tagname=&cityid=0"
        )
        async with httpx.AsyncClient() as client:
            resp = await safe_request(client, url, AUTOHOME_HEADERS,
                                      platform="autohome", timeout=10)
        if resp is None:
            return None, url, ""
        resp_text = resp.text
        try:
            data = resp.json()
        except Exception:
            return None, url, resp_text
        if data.get("returncode") != 0 or not data.get("result"):
            return [], url, resp_text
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
        return specs, url, resp_text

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
                items, url, resp_text = await self._api_get_dealers(series.autohome_id, province_id)
                duration = int((_time.monotonic() - start) * 1000)
                params = json.dumps({"seriesId": series.autohome_id, "provinceId": province_id})

                if items is None:
                    self.breaker.record_failure()
                    log_api_call(
                        self.db_factory, self.task_id, "autohome", series.id,
                        "dealers", url=url or "", request_params=params,
                        success=False, error_type="timeout", error_msg="经销商API请求失败",
                        response_body=resp_text, duration_ms=duration,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "autohome", series.id,
                    "dealers", url=url or "", request_params=params,
                    success=True, http_status=200,
                    response_body=resp_text, duration_ms=duration,
                )

                count = 0
                for item in items:
                    if not item.get("dealer_id"):
                        continue
                    upsert_ah_dealer(
                        db, self.task_id, item["dealer_id"], item["dealer_name"],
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

    async def _api_get_dealers(self, series_id: int, province_id: int) -> tuple[list[dict] | None, str, str]:
        """按车系+省份查经销商列表。返回 (经销商列表, url, first_resp_text)"""
        dealers = []
        page = 1
        first_url = ""
        first_resp_text = ""
        async with httpx.AsyncClient() as client:
            while True:
                url = (
                    f"https://autoapi.autohome.com.cn/jxsjs/ics/yhz/dealerlq/v1/dealerlist/list/"
                    f"GetDealerListSeriesNew?_appid=pc&sellPhoneType=1&isNeedDealerImg=0"
                    f"&seriesId={series_id}&cityId=0&provinceId={province_id}"
                    f"&countyId=0&pageIndex={page}&pageSize=50&orderType=0"
                )
                if page == 1:
                    first_url = url
                resp = await safe_request(client, url, AUTOHOME_HEADERS, platform="autohome")
                if resp is None:
                    return (None if page == 1 else dealers), first_url, first_resp_text
                if page == 1:
                    first_resp_text = resp.text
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
        return dealers, first_url, first_resp_text

    # ---------- Price 采集 ----------

    async def fetch_prices(self, series: CarSeries, cities: list) -> int:
        """采集报价：spec × city 全量并发，写入 ah_dealer + ah_price"""
        db = self.db_factory()
        try:
            ah_specs = db.query(AhCarSpec).filter(
                AhCarSpec.series_id == series.id,
                AhCarSpec.is_active == True,
            ).all()
        finally:
            db.close()

        if not ah_specs:
            logger.info(f"[AH prices] {series.name}: 无在售车型，跳过")
            return 0

        tasks = [
            self._fetch_one_city(series, spec, city)
            for spec in ah_specs
            for city in cities
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        total = sum(r for r in results if isinstance(r, int))

        # 补采失败的请求
        if self._retry_queue:
            failed = self._retry_queue.copy()
            self._retry_queue.clear()
            logger.info(f"[AH prices] {series.name}: 补采 {len(failed)} 个失败请求")
            retry_tasks = [self._fetch_one_city(s, sp, c) for s, sp, c in failed]
            retry_results = await asyncio.gather(*retry_tasks, return_exceptions=True)
            retry_ok = sum(r for r in retry_results if isinstance(r, int))
            total += retry_ok
            still_failed = len(self._retry_queue)
            if still_failed:
                logger.warning(f"[AH prices] {series.name}: 补采后仍有 {still_failed} 个请求失败")
            self._retry_queue.clear()

        logger.info(f"[AH prices] {series.name}: {total} 条报价（{len(cities)} 城×{len(ah_specs)} 车型）")
        return total

    async def _fetch_one_city(self, series: CarSeries, spec: AhCarSpec, city: City) -> int:
        """按城市查询，写入 ah_dealer + ah_price"""
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            db = self.db_factory()
            start = _time.monotonic()
            try:
                city_id = city.ah_city_id
                province_id = city.province_id or 0
                items, url, resp_text = await self._api_get_prices(
                    spec.ah_spec_id, province_id, city_id=city_id
                )
                duration = int((_time.monotonic() - start) * 1000)

                params = json.dumps({"specId": spec.ah_spec_id, "cityId": city_id, "provinceId": province_id})
                if items is None:
                    self.breaker.record_failure()
                    log_api_call(
                        self.db_factory, self.task_id, "autohome", series.id,
                        "prices", url=url or "",
                        request_params=params,
                        success=False, error_type="timeout",
                        error_msg="价格API请求失败",
                        response_body=resp_text,
                        duration_ms=duration,
                    )
                    self._retry_queue.append((series, spec, city))
                    return 0
                if not items:
                    log_api_call(
                        self.db_factory, self.task_id, "autohome", series.id,
                        "prices", url=url or "",
                        request_params=params,
                        success=True, http_status=200,
                        error_type="empty_data",
                        response_body=resp_text,
                        duration_ms=duration,
                    )
                    return 0

                log_api_call(
                    self.db_factory, self.task_id, "autohome", series.id,
                    "prices", url=url or "",
                    request_params=params,
                    success=True, http_status=200,
                    response_body=resp_text,
                    duration_ms=duration,
                )

                today = _cn_today()
                count = 0
                for item in items:
                    if not item.get("dealer_id"):
                        continue
                    # 过滤跨城推荐：dealer所属cityId必须匹配请求城市
                    if item.get("dealer_city_id") and item["dealer_city_id"] != city_id:
                        continue
                    news_p = item.get("news_price", 0)
                    orig_p = item.get("original_price", 0)
                    if not news_p and not orig_p:
                        continue
                    d_price = round(news_p / 10000, 2) if news_p else None
                    guide = round(orig_p / 10000, 2) if orig_p else None

                    upsert_ah_dealer(
                        db, self.task_id, item["dealer_id"], item["dealer_name"],
                        item.get("province", ""),
                        item.get("city", ""),
                        item.get("dealer_type", "4S店"),
                        address=item.get("address", ""),
                    )
                    upsert_ah_price(
                        db, today, self.task_id, series.id,
                        spec.ah_spec_id, item["dealer_id"],
                        province_id, d_price, guide,
                        ah_city_id=city_id,
                    )
                    count += 1
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[AH _fetch_one] {series.name} spec={spec.ah_spec_id} city={city.name}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    async def _api_get_prices(self, spec_id: int, province_id: int, city_id: int = 0) -> tuple[list[dict] | None, str, str]:
        """返回 (经销商报价列表, url, first_resp_text)。None=请求失败，[]=无数据"""
        dealers = []
        page = 1
        first_url = ""
        first_resp_text = ""
        async with httpx.AsyncClient() as client:
            while True:
                url = (
                    f"https://autoapi.autohome.com.cn/jxsjs/ics/yhz/dealerlq/v1/dealerlist/list/"
                    f"GetDealerListSpecNew?_appid=pc&sellPhoneType=1&isNeedDealerImg=0"
                    f"&specId={spec_id}&cityId={city_id}&provinceId={province_id}"
                    f"&countyId=0&pageIndex={page}&pageSize=50&orderType=0"
                )
                if page == 1:
                    first_url = url
                resp = await safe_request(client, url, AUTOHOME_HEADERS, platform="autohome")
                if resp is None:
                    return (None if page == 1 else dealers), first_url, first_resp_text
                if page == 1:
                    first_resp_text = resp.text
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
                    news_price = d.get("minNewsPrice") or 0
                    original_price = d.get("minOriginalPrice") or 0
                    if not news_price and not original_price:
                        continue
                    dealers.append({
                        "dealer_id": d.get("dealerId"),
                        "dealer_name": info.get("dealerName", ""),
                        "province": info.get("provinceName", ""),
                        "city": info.get("cityName", ""),
                        "dealer_city_id": info.get("cityId"),
                        "dealer_type": info.get("kindStr", "4S店"),
                        "address": info.get("address", ""),
                        "news_price": news_price,
                        "original_price": original_price,
                    })
                if page >= result.get("pagecount", 1):
                    break
                page += 1
                await asyncio.sleep(random.uniform(0.05, 0.1))
        return dealers, first_url, first_resp_text
