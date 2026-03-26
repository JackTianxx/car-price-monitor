"""
采集任务主入口（ETL 重构版）

调度逻辑：
1. 三平台全并行采集（每个平台内部 specs→prices 串行）
2. sync 串行聚合（sync_specs → sync_dealers → sync_prices）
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


async def run_crawl(task_id: int, db_factory, sources: list[str] = None):
    """采集任务主入口：全并行采集 + sync 聚合"""
    if sources is None:
        sources = ["autohome", "dongchedi", "yiche"]

    scraper_map = {
        "autohome": AutohomeScraper,
        "dongchedi": DongchediScraper,
        "yiche": YicheScraper,
    }
    active_scrapers = [scraper_map[s] for s in sources if s in scraper_map]
    if not active_scrapers:
        active_scrapers = [AutohomeScraper, DongchediScraper, YicheScraper]

    reset_all()

    # 读取任务信息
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

    series_ids = [s.id for s in series_list]

    # Phase 1+2: 平台并行采集（每个平台内部 specs→prices 串行）
    platform_label = {
        "AutohomeScraper": "汽车之家",
        "DongchediScraper": "懂车帝",
        "YicheScraper": "易车网",
    }
    active_names = [platform_label.get(S.__name__, S.__name__) for S in active_scrapers]
    _update_task_progress(db_factory, task_id, f"[采集] {'、'.join(active_names)} 采集中...")
    scrapers = [ScraperCls(db_factory, task_id) for ScraperCls in active_scrapers]
    results = await asyncio.gather(
        *[s.run(series_list) for s in scrapers],
        return_exceptions=True,
    )

    # 汇总采集结果
    platform_totals = {}
    platform_names = [s.__class__.__name__ for s in scrapers]
    for i, r in enumerate(results):
        name = platform_names[i]
        if isinstance(r, Exception):
            logger.error(f"[采集] {name} 异常: {r}")
            platform_totals[name] = 0
        else:
            platform_totals[name] = r

    crawl_total = sum(platform_totals.values())

    # 查询各 origin 表实际入库数
    origin_counts = _count_origin_tables(db_factory, task_id)

    _update_task_progress(
        db_factory, task_id,
        f"[采集] 完成，开始同步聚合...",
        total=crawl_total,
        progress_detail={"crawl": platform_totals, "origin": origin_counts},
    )

    # Phase 3: Sync 串行聚合
    from app.scrapers.sync import sync_specs, sync_dealers, sync_prices
    crawl_date = _cn_today()

    try:
        _update_task_progress(db_factory, task_id, "[sync] 正在同步车型...")
        spec_stats = sync_specs(db_factory, series_ids, task_id=task_id)

        _update_task_progress(db_factory, task_id, "[sync] 正在同步经销商...")
        dealer_stats = sync_dealers(db_factory, task_id=task_id)
        pending_count = dealer_stats.get("pending", 0)
        # pending_dealers 列表不写入 progress_detail（太大），只记数量
        dealer_stats_clean = {k: v for k, v in dealer_stats.items() if k != "pending_dealers"}

        _update_task_progress(db_factory, task_id, "[sync] 正在同步报价...")
        price_stats = sync_prices(db_factory, crawl_date, task_id=task_id)

        sync_detail = {
            "spec": spec_stats,
            "dealer": dealer_stats_clean,
            "price": price_stats,
        }
    except Exception as e:
        logger.error(f"[sync] 聚合失败: {e}")
        sync_detail = {"error": str(e)}

    # 查询统一表最终数
    unified_counts = _count_unified_tables(db_factory)

    # 完成
    db = db_factory()
    try:
        task = db.query(CrawlTask).get(task_id)
        if task:
            task.status = "done"
            synced = price_stats.get("synced", 0)
            skipped = price_stats.get("skipped_spec", 0) + price_stats.get("skipped_dealer", 0)
            task.total = synced
            origin_total = origin_counts.get("ah_prices", 0) + origin_counts.get("dcd_prices", 0) + origin_counts.get("yc_prices", 0)
            pending_info = f", {pending_count}待审核" if pending_count else ""
            task.message = f"采集完成: 入库{origin_total}条, 同步{synced}条" + (f", 跳过{skipped}条" if skipped else "") + pending_info
            task.finished_at = _cn_now()
            task.progress_detail = json.dumps(
                {
                    "crawl": platform_totals,
                    "origin": origin_counts,
                    "sync": sync_detail,
                    "unified": unified_counts,
                },
                ensure_ascii=False,
            )
            db.commit()
    finally:
        db.close()

    # 刷写剩余 API 日志缓冲
    flush_api_logs(db_factory)
    # 清理过期 origin 数据
    try:
        cleanup_origin_tables(db_factory)
    except Exception as e:
        logger.warning(f"[cleanup] 清理过期数据失败: {e}")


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
