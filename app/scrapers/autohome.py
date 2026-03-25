"""
汽车之家采集器

spec 采集：getspeclistresponse（state=20/30 过滤在售）
price 采集：GetDealerListSpecNew（整省查询，spec×province 全量并发）
双写：raw_autohome_spec / raw_autohome_price + car_spec / dealer / dealer_price
"""
import json
import asyncio
import random
import logging
import httpx
from datetime import date

from sqlalchemy.orm import Session

from app.models import CarSeries, CarSpec, CrawlTask
from app.scrapers.base import (
    safe_request, get_breaker, AUTOHOME_HEADERS, PROVINCES, _cn_today,
)
from app.scrapers.db_ops import (
    upsert_spec, deactivate_missing_specs, ensure_dealer,
    upsert_dealer_price, write_raw_autohome_spec,
    write_raw_autohome_price, write_fetch_log,
)

logger = logging.getLogger(__name__)

AUTOHOME_SEMAPHORE = 8


class AutohomeScraper:
    def __init__(self, db_factory, task_id: int):
        self.db_factory = db_factory
        self.task_id = task_id
        self.breaker = get_breaker("autohome")
        self.sem = asyncio.Semaphore(AUTOHOME_SEMAPHORE)

    async def run(self, series_list: list[CarSeries], phases: list[str] = None) -> int:
        phases = phases or ["specs", "prices"]
        total = 0
        if "specs" in phases:
            for series in series_list:
                if series.autohome_id:
                    total += await self.fetch_specs(series)
        if "prices" in phases:
            for series in series_list:
                if series.autohome_id:
                    total += await self.fetch_prices(series)
        return total

    # ---------- Spec 采集 ----------

    async def fetch_specs(self, series: CarSeries) -> int:
        """采集车型列表 → raw_autohome_spec + car_spec"""
        db = self.db_factory()
        try:
            specs = await self._api_get_specs(series.autohome_id)
            if specs is None:
                write_fetch_log(db, self.task_id, "autohome", series.id,
                                f"series={series.autohome_id}", "error", "spec API 请求失败")
                return 0
            count = 0
            for spec in specs:
                guide = round(spec["guide_price"] / 10000, 2) if spec.get("guide_price") else None
                write_raw_autohome_spec(db, self.task_id, series.id, spec)
                count += upsert_spec(
                    db, series.id, spec["spec_name"], guide,
                    autohome_spec_id=spec.get("spec_id"),
                    platform="autohome",
                )
            db.commit()
            # 停售标记
            active_ids = [s["spec_id"] for s in specs if s.get("spec_id")]
            deactivate_missing_specs(db, series.id, "autohome", active_ids)
            logger.info(f"[AH specs] {series.name}: {len(specs)} 款，新增 {count}")
            return count
        except Exception as e:
            db.rollback()
            logger.error(f"[AH fetch_specs] {series.name}: {e}")
            self.breaker.record_failure()
            return 0
        finally:
            db.close()

    async def _api_get_specs(self, series_id: int) -> list[dict] | None:
        """返回在售车型列表，None 表示请求失败"""
        url = (
            f"https://www.autohome.com.cn/web-main/car/series/getspeclistresponse"
            f"?seriesid={series_id}&tagid=1&tagname=&cityid=0"
        )
        async with httpx.AsyncClient() as client:
            resp = await safe_request(client, url, AUTOHOME_HEADERS,
                                      platform="autohome", timeout=10)
        if resp is None:
            return None
        try:
            data = resp.json()
        except Exception:
            return None
        if data.get("returncode") != 0 or not data.get("result"):
            return []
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
                        "raw": spec,
                    })
        return specs

    # ---------- Price 采集 ----------

    async def fetch_prices(self, series: CarSeries) -> int:
        """采集报价：spec × province 全量并发"""
        db = self.db_factory()
        try:
            ah_specs = db.query(CarSpec).filter(
                CarSpec.series_id == series.id,
                CarSpec.autohome_spec_id.isnot(None),
                CarSpec.ah_is_active == True,
            ).all()
        finally:
            db.close()

        if not ah_specs:
            logger.info(f"[AH prices] {series.name}: 无在售车型，跳过")
            return 0

        tasks = [
            self._fetch_one(series, spec, prov_id, prov_name)
            for spec in ah_specs
            for prov_id, prov_name in PROVINCES
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        total = sum(r for r in results if isinstance(r, int))
        logger.info(f"[AH prices] {series.name}: {total} 条报价")
        return total

    async def _fetch_one(self, series: CarSeries, spec: CarSpec,
                          province_id: int, province_name: str) -> int:
        async with self.sem:
            if self.breaker.is_open:
                self.breaker.record_skip()
                return 0
            db = self.db_factory()
            try:
                items = await self._api_get_prices(spec.autohome_spec_id, province_id)
                req_key = f"spec={spec.autohome_spec_id}&province={province_id}"

                if items is None:
                    self.breaker.record_failure()
                    write_fetch_log(db, self.task_id, "autohome", series.id,
                                    req_key, "error", "价格API请求失败")
                    db.commit()
                    return 0
                if not items:
                    write_fetch_log(db, self.task_id, "autohome", series.id,
                                    req_key, "empty")
                    db.commit()
                    return 0

                self.breaker.record_success()
                today = _cn_today()

                # 第一步：raw 写入（小事务）
                for item in items:
                    write_raw_autohome_price(
                        db, self.task_id, series.id,
                        spec.autohome_spec_id, province_id, item,
                    )
                db.commit()

                # 第二步：业务写入
                count = 0
                for item in items:
                    if not item.get("dealer_id"):
                        continue
                    news_p = item.get("news_price", 0)
                    orig_p = item.get("original_price", 0)
                    if not news_p and not orig_p:
                        continue
                    d_price = round(news_p / 10000, 2) if news_p else None
                    guide = round(orig_p / 10000, 2) if orig_p else None
                    disc = round((orig_p - news_p) / 10000, 2) if orig_p and news_p and orig_p > news_p else None
                    dealer = ensure_dealer(
                        db, item["dealer_name"],
                        item.get("province") or province_name,
                        item.get("city", ""),
                        item.get("dealer_type", "4S店"),
                        autohome_dealer_id=item["dealer_id"],
                        autohome_name=item["dealer_name"],
                    )
                    if not dealer:
                        continue
                    count += upsert_dealer_price(
                        db, today, dealer.id, series.id, spec.id,
                        "autohome", d_price, guide, disc, "dealer",
                        json.dumps(item, ensure_ascii=False)[:2000],
                    )
                db.commit()
                return count
            except Exception as e:
                db.rollback()
                logger.error(f"[AH _fetch_one] {series.name}/{spec.name} prov={province_id}: {e}")
                self.breaker.record_failure()
                return 0
            finally:
                db.close()

    async def _api_get_prices(self, spec_id: int, province_id: int) -> list[dict] | None:
        """返回经销商报价列表，None 表示请求失败，[] 表示无数据"""
        dealers = []
        page = 1
        async with httpx.AsyncClient() as client:
            while True:
                url = (
                    f"https://autoapi.autohome.com.cn/jxsjs/ics/yhz/dealerlq/v1/dealerlist/list/"
                    f"GetDealerListSpecNew?_appid=pc&sellPhoneType=1&isNeedDealerImg=0"
                    f"&specId={spec_id}&cityId=0&provinceId={province_id}"
                    f"&countyId=0&pageIndex={page}&pageSize=50&orderType=0"
                )
                resp = await safe_request(client, url, AUTOHOME_HEADERS, platform="autohome")
                if resp is None:
                    return None if page == 1 else dealers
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
                        "dealer_type": info.get("kindStr", "4S店"),
                        "news_price": news_price,
                        "original_price": original_price,
                    })
                if page >= result.get("pagecount", 1):
                    break
                page += 1
                await asyncio.sleep(random.uniform(0.05, 0.1))
        return dealers
