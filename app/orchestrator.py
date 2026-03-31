"""
采集任务主入口 - 三阶段独立架构

run_specs: 车型采集 + sync_specs
run_dealers: 经销商采集 + sync_dealers
run_prices: 报价采集（dealer×series 维度，直写 dealer_price）
"""
import json
import asyncio
import logging
from datetime import datetime, timezone, timedelta

from sqlalchemy.orm import Session
from sqlalchemy import func
from app.models import (
    CarSeries, CrawlTask,
    AhCarSpec, AhDealer,
    DcdCarSpec, DcdDealer,
    YcCarSpec, YcDealer,
    CarSpec, Dealer, DealerPrice,
)
from app.scrapers.base import reset_all, _cn_now, _cn_today, get_pool_transport_stats
from app.scrapers.db_ops import flush_api_logs, cleanup_origin_tables
from app.scrapers.autohome import AutohomeScraper
from app.scrapers.dongchedi import DongchediScraper
from app.scrapers.yiche import YicheScraper

logger = logging.getLogger(__name__)


def _get_series_list(task: CrawlTask, db: Session) -> list[CarSeries]:
    if task.scope == "all":
        return db.query(CarSeries).filter(CarSeries.is_active == True).all()
    elif task.scope == "multi":
        names = [n.strip() for n in (task.series_name or "").split(",") if n.strip()]
        if not names:
            return []
        return db.query(CarSeries).filter(CarSeries.name.in_(names)).all()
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


def _count_origin_tables(db_factory, task_id: int) -> dict:
    """查询本次任务写入 origin 表的实际行数"""
    db = db_factory()
    try:
        return {
            "ah_specs": db.query(func.count(AhCarSpec.id)).filter(AhCarSpec.task_id == task_id).scalar() or 0,
            "ah_dealers": db.query(func.count(AhDealer.id)).filter(AhDealer.task_id == task_id).scalar() or 0,
            "dcd_specs": db.query(func.count(DcdCarSpec.id)).filter(DcdCarSpec.task_id == task_id).scalar() or 0,
            "dcd_dealers": db.query(func.count(DcdDealer.id)).filter(DcdDealer.task_id == task_id).scalar() or 0,
            "yc_specs": db.query(func.count(YcCarSpec.id)).filter(YcCarSpec.task_id == task_id).scalar() or 0,
            "yc_dealers": db.query(func.count(YcDealer.id)).filter(YcDealer.task_id == task_id).scalar() or 0,
        }
    finally:
        db.close()


async def run_specs(task_id: int, db_factory, sources: list[str] = None):
    """车型采集：三平台并行采集 spec → sync_specs"""
    db = db_factory()
    try:
        task = db.query(CrawlTask).get(task_id)
        if not task:
            return
        task.status = "running"
        task.message = "正在采集车型..."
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
            _update_task_progress(db_factory, task_id, "正在补全平台ID...")
            try:
                from app.scrapers.search import discover_all_platform_ids
                await discover_all_platform_ids(db, force=False)
            except Exception as e:
                logger.warning(f"[run_specs] 自动补全平台ID失败: {e}")
    finally:
        db.close()

    sources = sources or ["autohome", "dongchedi", "yiche"]
    reset_all()

    try:
        scrapers = _build_scrapers(db_factory, task_id, sources)
        tasks_list = [s.run(series_list, phases=["specs"]) for s in scrapers]
        await asyncio.gather(*tasks_list, return_exceptions=True)

        from app.scrapers.sync import sync_specs
        _update_task_progress(db_factory, task_id, "同步车型...")
        series_ids = [s.id for s in series_list]
        spec_stats = sync_specs(db_factory, series_ids, task_id=task_id)

        origin = _count_origin_tables(db_factory, task_id)

        db = db_factory()
        try:
            task = db.query(CrawlTask).get(task_id)
            task.status = "done"
            task.finished_at = _cn_now()
            total = spec_stats.get("matched", 0) + spec_stats.get("created", 0)
            task.message = f"完成: {total} 车型同步"
            task.total = total
            task.progress_detail = json.dumps({"origin": origin, "sync": {"spec": spec_stats}}, ensure_ascii=False, default=str)
            db.commit()
        finally:
            db.close()

        flush_api_logs(db_factory)
    except Exception as e:
        logger.error(f"[run_specs] task#{task_id} 失败: {e}")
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


async def run_dealers(task_id: int, db_factory, sources: list[str] = None):
    """经销商采集：三平台并行采集 dealer → sync_dealers"""
    db = db_factory()
    try:
        task = db.query(CrawlTask).get(task_id)
        if not task:
            return
        task.status = "running"
        task.message = "正在采集经销商..."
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
    reset_all()

    try:
        scrapers = _build_scrapers(db_factory, task_id, sources)
        tasks_list = [s.run(series_list, phases=["dealers"]) for s in scrapers]
        await asyncio.gather(*tasks_list, return_exceptions=True)

        from app.scrapers.sync import sync_dealers
        _update_task_progress(db_factory, task_id, "同步经销商...")
        dealer_stats = sync_dealers(db_factory, task_id=task_id)

        origin = _count_origin_tables(db_factory, task_id)

        db = db_factory()
        try:
            task = db.query(CrawlTask).get(task_id)
            task.status = "done"
            task.finished_at = _cn_now()
            total = dealer_stats.get("matched", 0) + dealer_stats.get("fuzzy_matched", 0) + dealer_stats.get("created", 0)
            task.message = f"完成: {total} 经销商同步"
            task.total = total
            task.progress_detail = json.dumps({"origin": origin, "sync": {"dealer": dealer_stats}}, ensure_ascii=False, default=str)
            db.commit()
        finally:
            db.close()

        flush_api_logs(db_factory)
    except Exception as e:
        logger.error(f"[run_dealers] task#{task_id} 失败: {e}")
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


async def run_prices(task_id: int, db_factory, sources: list[str] = None):
    """报价采集：遍历 unified dealer × series，直写 dealer_price"""
    from sqlalchemy import delete as sa_delete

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
    reset_all()

    try:
        # 清除当天旧数据（按 source 过滤）
        today = _cn_today()
        _update_task_progress(db_factory, task_id, "清除当天旧报价...")
        db = db_factory()
        try:
            db.execute(sa_delete(DealerPrice).where(
                DealerPrice.crawl_date == today,
                DealerPrice.source.in_(sources),
            ))
            db.commit()
        finally:
            db.close()

        # 三平台并行采集报价
        _update_task_progress(db_factory, task_id, "采集报价中...")
        scrapers = _build_scrapers(db_factory, task_id, sources)
        tasks_list = [s.run(series_list, phases=["prices"]) for s in scrapers]
        await asyncio.gather(*tasks_list, return_exceptions=True)

        # 统计
        db = db_factory()
        try:
            total_prices = db.query(func.count(DealerPrice.id)).filter(
                DealerPrice.crawl_date == today
            ).scalar() or 0
        finally:
            db.close()

        db = db_factory()
        try:
            task = db.query(CrawlTask).get(task_id)
            task.status = "done"
            task.finished_at = _cn_now()
            task.message = f"完成: {total_prices} 条报价"
            task.total = total_prices
            db.commit()
        finally:
            db.close()

        flush_api_logs(db_factory)

        pool_stats = get_pool_transport_stats()
        if pool_stats:
            logger.info(
                f"[代理池统计] 存活{pool_stats['alive']}个IP，"
                f"拉取{pool_stats['total_fetched']}个，"
                f"成功{pool_stats['total_success']}，失败{pool_stats['total_fail']}，"
                f"失败率{pool_stats['fail_rate']}"
            )

        try:
            cleanup_origin_tables(db_factory)
        except Exception as e:
            logger.warning(f"[cleanup] 清理过期数据失败: {e}")

    except Exception as e:
        logger.error(f"[run_prices] task#{task_id} 失败: {e}")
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
