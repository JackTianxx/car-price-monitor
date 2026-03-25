"""
采集任务主入口 - 取代旧 scraper.py 的 run_crawl

调度逻辑：
1. specs 阶段：三平台串行（避免 is_active 并发写竞争）
2. prices 阶段：三平台并行（耗时主体，各自独立 Session）
3. match 阶段：经销商跨平台模糊匹配
"""
import json
import asyncio
import logging
from datetime import datetime, timezone, timedelta

from sqlalchemy.orm import Session
from app.models import CarSeries, CarSpec, Dealer, CrawlTask
from app.scrapers.base import reset_all, get_breaker, get_limiter, _cn_now
from app.scrapers.db_ops import fuzzy_match_dealer
from app.scrapers.autohome import AutohomeScraper
from app.scrapers.dongchedi import DongchediScraper
from app.scrapers.yiche import YicheScraper

logger = logging.getLogger(__name__)


def _get_series_list(task: CrawlTask, db: Session) -> list[CarSeries]:
    if task.scope == "all":
        return db.query(CarSeries).filter(CarSeries.is_active == True).all()
    elif task.scope == "brand":
        ref = db.query(CarSeries).filter(CarSeries.name == task.series_name).first()
        if ref:
            return db.query(CarSeries).filter(
                CarSeries.brand == ref.brand, CarSeries.is_active == True
            ).all()
        return []
    else:
        s = db.query(CarSeries).filter(CarSeries.name == task.series_name).first()
        return [s] if s else []


def _update_task_progress(db_factory, task_id: int, message: str,
                           total: int = None, progress_detail: dict = None):
    """用新的短 Session 更新任务进度，与主流程 Session 解耦"""
    db = db_factory()
    try:
        task = db.query(CrawlTask).get(task_id)
        if task:
            task.message = message
            if total is not None:
                task.total = total
            if progress_detail is not None:
                task.progress_detail = json.dumps(progress_detail, ensure_ascii=False)
            db.commit()
    except Exception as e:
        logger.warning(f"[progress] 更新任务进度失败: {e}")
        db.rollback()
    finally:
        db.close()


async def run_crawl(task_id: int, db_factory, phases: list[str] = None):
    """采集任务主入口

    phases: ["specs", "prices", "match"]（默认全部）
    支持单独触发：phases=["specs"] 只跑 spec 采集，phases=["prices"] 只跑报价采集
    """
    if phases is None:
        phases = ["specs", "prices", "match"]

    reset_all()  # 重置熔断器和限速器

    # 用短 Session 读取任务信息
    db = db_factory()
    try:
        task = db.query(CrawlTask).get(task_id)
        if not task:
            logger.error(f"任务 {task_id} 不存在")
            return
        task.status = "running"
        task.message = "正在准备采集..."
        db.commit()

        series_list = _get_series_list(task, db)
        if not series_list:
            task.status = "error"
            task.message = f"未找到车系「{task.series_name}」"
            task.finished_at = _cn_now()
            db.commit()
            return

        # 采集前自动补全缺失平台ID
        missing = [s for s in series_list
                   if not s.autohome_id or not s.dongchedi_id or not s.yiche_slug]
        if missing:
            task.message = f"正在补全 {len(missing)} 个车系平台ID..."
            db.commit()
            try:
                from app.scrapers.search import discover_all_platform_ids
                await discover_all_platform_ids(db, force=False)
            except Exception as e:
                logger.warning(f"[采集前] 自动补全平台ID失败: {e}")
    finally:
        db.close()

    grand_total = 0

    # specs 阶段：三平台串行（避免 is_active 并发写竞争）
    if "specs" in phases:
        _update_task_progress(db_factory, task_id, "[specs] 正在采集车型信息...")
        for Scraper in [AutohomeScraper, DongchediScraper, YicheScraper]:
            s = Scraper(db_factory, task_id)
            count = await s.run(series_list, phases=["specs"])
            grand_total += count
        _update_task_progress(db_factory, task_id,
                               f"[specs] 完成，共 {grand_total} 个车型",
                               total=grand_total)

    # prices 阶段：三平台并行（各自独立 Session）
    if "prices" in phases:
        _update_task_progress(db_factory, task_id, "[prices] 正在采集报价...")
        ah = AutohomeScraper(db_factory, task_id)
        dcd = DongchediScraper(db_factory, task_id)
        yc = YicheScraper(db_factory, task_id)
        results = await asyncio.gather(
            ah.run(series_list, phases=["prices"]),
            dcd.run(series_list, phases=["prices"]),
            yc.run(series_list, phases=["prices"]),
            return_exceptions=True,
        )
        prices_total = sum(r for r in results if isinstance(r, int))
        grand_total += prices_total
        _update_task_progress(db_factory, task_id,
                               f"[prices] 完成，共 {prices_total} 条报价",
                               total=grand_total)

    # match 阶段
    if "match" in phases:
        _update_task_progress(db_factory, task_id, "[match] 正在进行跨平台经销商匹配...")
        match_count = await phase_match(task_id, db_factory)
        _update_task_progress(db_factory, task_id,
                               f"[match] 完成，匹配 {match_count} 家经销商")

    # 完成
    db = db_factory()
    try:
        task = db.query(CrawlTask).get(task_id)
        if task:
            task.status = "done"
            task.total = grand_total
            task.message = f"采集完成，共 {grand_total} 条数据"
            task.finished_at = _cn_now()
            db.commit()
    finally:
        db.close()


async def phase_match(task_id: int, db_factory) -> int:
    """跨平台经销商模糊匹配"""
    db = db_factory()
    try:
        unmatched = db.query(Dealer).filter(Dealer.match_status == "unmatched").all()
        if not unmatched:
            return 0
        all_dealers = db.query(Dealer).all()
        matched_count = 0
        for dealer in unmatched:
            platform_count = sum([
                1 if dealer.autohome_dealer_id else 0,
                1 if dealer.dongchedi_dealer_id else 0,
                1 if dealer.yiche_dealer_id else 0,
            ])
            if platform_count >= 2:
                dealer.match_status = "auto_matched"
                matched_count += 1
                continue
            match_id = fuzzy_match_dealer(dealer.name, dealer.city, all_dealers)
            if match_id and match_id != dealer.id:
                target = db.query(Dealer).get(match_id)
                if target:
                    if dealer.autohome_dealer_id and not target.autohome_dealer_id:
                        target.autohome_dealer_id = dealer.autohome_dealer_id
                        target.autohome_name = dealer.autohome_name
                    if dealer.dongchedi_dealer_id and not target.dongchedi_dealer_id:
                        target.dongchedi_dealer_id = dealer.dongchedi_dealer_id
                        target.dongchedi_name = dealer.dongchedi_name
                    if dealer.yiche_dealer_id and not target.yiche_dealer_id:
                        target.yiche_dealer_id = dealer.yiche_dealer_id
                        target.yiche_name = dealer.yiche_name
                    dealer.match_status = "auto_matched"
                    target.match_status = "auto_matched"
                    matched_count += 1
        db.commit()
        logger.info(f"[match] 匹配完成，{matched_count}/{len(unmatched)}")
        return matched_count
    except Exception as e:
        db.rollback()
        logger.error(f"[match] 出错: {e}")
        return 0
    finally:
        db.close()
