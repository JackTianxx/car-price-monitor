"""
采集任务主入口（ETL 重构版 - prepare/collect 分离）

两条独立流程：
A. run_prepare: 数据准备（specs+dealers采集 → sync_specs + sync_dealers）
B. run_collect: 报价采集（prices采集 → 轻量sync_dealers + sync_prices）
C. run_crawl: 兼容入口，内部调用 run_collect
"""
import json
import asyncio
import logging
from datetime import datetime, timezone, timedelta

from sqlalchemy.orm import Session
from sqlalchemy import func
from app.models import (
    CarSeries, CrawlTask,
    AhCarSpec, AhDealer, AhPrice,
    DcdCarSpec, DcdDealer, DcdPrice,
    YcCarSpec, YcDealer, YcPrice,
    CarSpec, Dealer, DealerPrice,
)
from app.scrapers.base import reset_all, _cn_now, _cn_today
from app.scrapers.db_ops import flush_api_logs, cleanup_origin_tables
from app.scrapers.autohome import AutohomeScraper
from app.scrapers.dongchedi import DongchediScraper
from app.scrapers.yiche import YicheScraper

logger = logging.getLogger(__name__)


def _get_series_list(task: CrawlTask, db: Session) -> list[CarSeries]:
    if task.scope == "all":
        return db.query(CarSeries).filter(CarSeries.is_active == True).all()
    else:
        s = db.query(CarSeries).filter(CarSeries.name == task.series_name).first()
        return [s] if s else []


def _update_task_progress(db_factory, task_id: int, message: str,
                           total: int = None, progress_detail: dict = None):
    """用新的短 Session 更新任务进度"""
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


def _build_scrapers(db_factory, task_id: int, sources: list[str]):
    """根据 sources 列表构建 scraper 实例"""
    scraper_map = {
        "autohome": AutohomeScraper,
        "dongchedi": DongchediScraper,
        "yiche": YicheScraper,
    }
    classes = [scraper_map[s] for s in sources if s in scraper_map]
    if not classes:
        classes = [AutohomeScraper, DongchediScraper, YicheScraper]
    return [Cls(db_factory, task_id) for Cls in classes]


async def run_prepare(task_id: int, db_factory, sources: list[str] = None):
    """数据准备流程：采集 specs + dealers → sync_specs + sync_dealers"""
    db = db_factory()
    try:
        task = db.query(CrawlTask).get(task_id)
        if not task:
            return
        task.status = "running"
        task.message = "正在准备数据..."
        db.commit()
        series_list = _get_series_list(task, db)
        if not series_list:
            task.status = "error"
            task.message = f"未找到车系「{task.series_name}」"
            task.finished_at = _cn_now()
            db.commit()
            return

        # 自动补全缺失平台ID
        missing = [s for s in series_list
                   if not s.autohome_id or not s.dongchedi_id or not s.yiche_slug]
        if missing:
            _update_task_progress(db_factory, task_id, f"正在补全 {len(missing)} 个车系平台ID...")
            try:
                from app.scrapers.search import discover_all_platform_ids
                await discover_all_platform_ids(db, force=False)
            except Exception as e:
                logger.warning(f"[run_prepare] 自动补全平台ID失败: {e}")
    finally:
        db.close()

    sources = sources or ["autohome", "dongchedi", "yiche"]
    progress = {"origin": {}, "sync": {}}
    reset_all()

    try:
        # Step 1: 采集 specs + dealers（三平台并行）
        _update_task_progress(db_factory, task_id, "[prepare] 采集车型+经销商中...")
        scrapers = _build_scrapers(db_factory, task_id, sources)
        tasks_list = [s.run(series_list, phases=["specs", "dealers"]) for s in scrapers]
        await asyncio.gather(*tasks_list, return_exceptions=True)

        progress["origin"] = _count_origin_tables(db_factory, task_id)

        # Step 2: sync_specs
        from app.scrapers.sync import sync_specs, sync_dealers
        _update_task_progress(db_factory, task_id, "[prepare] 同步车型...")
        series_ids = [s.id for s in series_list]
        spec_stats = sync_specs(db_factory, series_ids, task_id=task_id)
        progress["sync"]["spec"] = spec_stats

        # Step 3: sync_dealers
        _update_task_progress(db_factory, task_id, "[prepare] 同步经销商...")
        dealer_stats = sync_dealers(db_factory, task_id=task_id)
        dealer_stats_clean = {k: v for k, v in dealer_stats.items() if k != "pending_dealers"}
        progress["sync"]["dealer"] = dealer_stats_clean

        # 完成
        db = db_factory()
        try:
            task = db.query(CrawlTask).get(task_id)
            task.status = "done"
            task.finished_at = _cn_now()
            matched = dealer_stats.get("matched", 0) + dealer_stats.get("fuzzy_matched", 0)
            pending = dealer_stats.get("pending", 0)
            task.message = (
                f"准备完成: {spec_stats.get('matched',0)+spec_stats.get('created',0)}车型, "
                f"{matched}经销商已匹配, {pending}待人工处理"
            )
            task.progress_detail = json.dumps(progress, ensure_ascii=False, default=str)
            db.commit()
        finally:
            db.close()

        flush_api_logs(db_factory)
        try:
            cleanup_origin_tables(db_factory)
        except Exception as e:
            logger.warning(f"[cleanup] 清理过期数据失败: {e}")

    except Exception as e:
        logger.error(f"[run_prepare] task#{task_id} 失败: {e}")
        db = db_factory()
        try:
            task = db.query(CrawlTask).get(task_id)
            if task:
                task.status = "error"
                task.message = str(e)[:500]
                task.finished_at = _cn_now()
                db.commit()
        finally:
            db.close()


async def run_collect(task_id: int, db_factory, sources: list[str] = None):
    """报价采集流程：只采 prices → 轻量级 sync_dealers → sync_prices"""
    db = db_factory()
    try:
        task = db.query(CrawlTask).get(task_id)
        if not task:
            return
        task.status = "running"
        task.message = "正在采集报价..."
        db.commit()
        series_list = _get_series_list(task, db)
        if not series_list:
            task.status = "error"
            task.message = f"未找到车系「{task.series_name}」"
            task.finished_at = _cn_now()
            db.commit()
            return
    finally:
        db.close()

    sources = sources or ["autohome", "dongchedi", "yiche"]
    progress = {"origin": {}, "sync": {}}
    reset_all()

    try:
        # Step 1: 只采集 prices
        _update_task_progress(db_factory, task_id, "[collect] 采集报价中...")
        scrapers = _build_scrapers(db_factory, task_id, sources)
        tasks_list = [s.run(series_list, phases=["prices"]) for s in scrapers]
        await asyncio.gather(*tasks_list, return_exceptions=True)

        progress["origin"] = _count_origin_tables(db_factory, task_id)

        # Step 2: 轻量级 sync_dealers（处理 prices 接口顺带写入的新经销商）
        from app.scrapers.sync import sync_dealers, sync_prices
        _update_task_progress(db_factory, task_id, "[collect] 同步经销商...")
        dealer_stats = sync_dealers(db_factory, task_id=task_id)
        dealer_stats_clean = {k: v for k, v in dealer_stats.items() if k != "pending_dealers"}
        progress["sync"]["dealer"] = dealer_stats_clean

        # Step 3: sync_prices
        _update_task_progress(db_factory, task_id, "[collect] 同步报价...")
        today = _cn_today()
        price_stats = sync_prices(db_factory, today, task_id=task_id)
        progress["sync"]["price"] = price_stats

        # 完成
        db = db_factory()
        try:
            task = db.query(CrawlTask).get(task_id)
            task.status = "done"
            task.finished_at = _cn_now()
            skipped = price_stats.get("skipped_dealer", 0)
            msg = f"采集完成: {price_stats.get('synced',0)}条报价"
            if skipped > 0:
                msg += f", {skipped}条因经销商未关联被跳过(建议去匹配工作台处理)"
            task.message = msg
            task.total = price_stats.get("synced", 0)
            task.progress_detail = json.dumps(progress, ensure_ascii=False, default=str)
            db.commit()
        finally:
            db.close()

        flush_api_logs(db_factory)
        try:
            cleanup_origin_tables(db_factory)
        except Exception as e:
            logger.warning(f"[cleanup] 清理过期数据失败: {e}")

    except Exception as e:
        logger.error(f"[run_collect] task#{task_id} 失败: {e}")
        db = db_factory()
        try:
            task = db.query(CrawlTask).get(task_id)
            if task:
                task.status = "error"
                task.message = str(e)[:500]
                task.finished_at = _cn_now()
                db.commit()
        finally:
            db.close()


async def run_crawl(task_id: int, db_factory, sources: list[str] = None):
    """兼容入口，默认执行 run_collect"""
    await run_collect(task_id, db_factory, sources)


def _count_origin_tables(db_factory, task_id: int) -> dict:
    """查询本次任务写入 origin 表的实际行数"""
    db = db_factory()
    try:
        return {
            "ah_specs": db.query(func.count(AhCarSpec.id)).filter(AhCarSpec.task_id == task_id).scalar() or 0,
            "ah_dealers": db.query(func.count(AhDealer.id)).filter(AhDealer.task_id == task_id).scalar() or 0,
            "ah_prices": db.query(func.count(AhPrice.id)).filter(AhPrice.task_id == task_id).scalar() or 0,
            "dcd_specs": db.query(func.count(DcdCarSpec.id)).filter(DcdCarSpec.task_id == task_id).scalar() or 0,
            "dcd_dealers": db.query(func.count(DcdDealer.id)).filter(DcdDealer.task_id == task_id).scalar() or 0,
            "dcd_prices": db.query(func.count(DcdPrice.id)).filter(DcdPrice.task_id == task_id).scalar() or 0,
            "yc_specs": db.query(func.count(YcCarSpec.id)).filter(YcCarSpec.task_id == task_id).scalar() or 0,
            "yc_dealers": db.query(func.count(YcDealer.id)).filter(YcDealer.task_id == task_id).scalar() or 0,
            "yc_prices": db.query(func.count(YcPrice.id)).filter(YcPrice.task_id == task_id).scalar() or 0,
        }
    finally:
        db.close()


def _count_unified_tables(db_factory) -> dict:
    """查询统一表总数"""
    db = db_factory()
    try:
        return {
            "specs": db.query(func.count(CarSpec.id)).scalar() or 0,
            "dealers": db.query(func.count(Dealer.id)).scalar() or 0,
            "prices": db.query(func.count(DealerPrice.id)).scalar() or 0,
        }
    finally:
        db.close()
