"""
定时采集任务调度模块
使用 APScheduler 的 AsyncIOScheduler，每天早上7点自动触发全量采集
"""
import asyncio
import logging
from datetime import datetime, timezone, timedelta

_CN_TZ = timezone(timedelta(hours=8))
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.database import SessionLocal
from app.models import CrawlTask
from app.orchestrator import run_specs, run_dealers, run_prices

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")

# 调度状态
schedule_config = {
    "enabled": True,
    "cron_hour": 7,
    "cron_minute": 0,
    "last_trigger": None,
    "next_run": None,
}


async def scheduled_full_crawl():
    """定时触发的全量采集任务：specs → dealers → prices"""
    logger.info("[定时任务] 开始每日全量采集")
    schedule_config["last_trigger"] = datetime.now(_CN_TZ).strftime("%Y-%m-%d %H:%M:%S")

    sources = ["autohome", "dongchedi", "yiche"]

    # Phase 1: specs
    db = SessionLocal()
    try:
        task1 = CrawlTask(series_name="全量", source=",".join(sources), scope="all", task_type="specs")
        db.add(task1)
        db.commit()
        db.refresh(task1)
    finally:
        db.close()
    try:
        await run_specs(task1.id, SessionLocal, sources)
    except Exception as e:
        logger.error(f"[定时任务] specs 采集失败: {e}")

    # Phase 2: dealers
    db = SessionLocal()
    try:
        task2 = CrawlTask(series_name="全量", source=",".join(sources), scope="all", task_type="dealers")
        db.add(task2)
        db.commit()
        db.refresh(task2)
    finally:
        db.close()
    try:
        await run_dealers(task2.id, SessionLocal, sources)
    except Exception as e:
        logger.error(f"[定时任务] dealers 采集失败: {e}")

    # Phase 3: prices
    db = SessionLocal()
    try:
        task3 = CrawlTask(series_name="全量", source=",".join(sources), scope="all", task_type="prices")
        db.add(task3)
        db.commit()
        db.refresh(task3)
    finally:
        db.close()
    try:
        await run_prices(task3.id, SessionLocal, sources)
    except Exception as e:
        logger.error(f"[定时任务] prices 采集失败: {e}")

    logger.info("[定时任务] 每日全量采集完成")


def init_scheduler():
    """初始化定时任务调度器"""
    job = scheduler.add_job(
        scheduled_full_crawl,
        CronTrigger(hour=schedule_config["cron_hour"],
                    minute=schedule_config["cron_minute"],
                    timezone="Asia/Shanghai"),
        id="daily_full_crawl",
        name="每日全量采集",
        replace_existing=True,
    )
    if not schedule_config["enabled"]:
        job.pause()

    scheduler.start()
    _update_next_run()
    logger.info(f"[调度器] 已启动，每天 {schedule_config['cron_hour']:02d}:{schedule_config['cron_minute']:02d} 执行全量采集")


def _update_next_run():
    """更新下次执行时间"""
    job = scheduler.get_job("daily_full_crawl")
    if job and job.next_run_time:
        schedule_config["next_run"] = job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")
    else:
        schedule_config["next_run"] = None


def toggle_scheduler(enabled: bool):
    """开启/关闭定时任务"""
    schedule_config["enabled"] = enabled
    job = scheduler.get_job("daily_full_crawl")
    if job:
        if enabled:
            job.resume()
        else:
            job.pause()
    _update_next_run()
    return schedule_config


def update_schedule_time(hour: int, minute: int = 0):
    """修改定时任务执行时间"""
    schedule_config["cron_hour"] = hour
    schedule_config["cron_minute"] = minute
    scheduler.reschedule_job(
        "daily_full_crawl",
        trigger=CronTrigger(hour=hour, minute=minute, timezone="Asia/Shanghai"),
    )
    _update_next_run()
    return schedule_config


def get_schedule_status():
    """获取调度状态"""
    _update_next_run()
    return {
        "enabled": schedule_config["enabled"],
        "cron_hour": schedule_config["cron_hour"],
        "cron_minute": schedule_config["cron_minute"],
        "cron_expression": f"{schedule_config['cron_minute']:02d} {schedule_config['cron_hour']:02d} * * *",
        "next_run": schedule_config["next_run"],
        "last_trigger": schedule_config["last_trigger"],
    }
