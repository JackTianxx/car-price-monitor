"""
采集 DB 操作层（ETL 重构版）
- 平台表 upsert：upsert_ah_spec / upsert_ah_dealer / upsert_ah_price 等
- log_api_call / flush_api_logs: API 调用日志（批量缓冲写入）
- cleanup_origin_tables: 过期 origin 数据清理
- extract_short_name / fuzzy_match_dealer: 经销商匹配工具（供 sync.py 使用）
"""
import os
import json
import re
import logging
import threading
import urllib.parse
from datetime import date, timedelta
from difflib import SequenceMatcher

from sqlalchemy.orm import Session
from sqlalchemy.dialects.mysql import insert as mysql_insert

from app.models import (
    AhCarSpec, AhDealer, AhPrice,
    DcdCarSpec, DcdDealer, DcdPrice,
    YcCarSpec, YcDealer, YcPrice,
    ApiCallLog,
)
from app.scrapers.base import _cn_now

logger = logging.getLogger(__name__)


# ========== 经销商名称处理（供 sync.py 使用） ==========

_BRAND_PATTERNS = [
    "东风日产", "东风本田", "广汽丰田", "一汽丰田", "上汽大众",
    "广汽本田", "一汽大众", "北京现代", "长安马自达",
]
_SUFFIX_PATTERNS = [
    # 营销等级前缀（在 4S店 之前匹配）
    "白金级", "钻石级", "金牌级", "银牌级",
    # 经销商类型后缀
    "4S店", "厂家直营店", "直营店", "特约销售服务店", "专营店", "旗舰店",
    # 公司名后缀（长模式在前，避免短模式先吃掉部分字符）
    "汽车销售服务有限公司", "汽车销售有限公司", "汽车服务有限公司",
    "销售服务有限公司", "有限责任公司", "有限公司",
    # 残留尾缀
    "汽车",
]


_city_names_cache: list[str] = []


def _get_city_names() -> list[str]:
    """惰性加载城市名列表，用于经销商名去城市前缀"""
    if not _city_names_cache:
        try:
            from app.database import SessionLocal
            from app.models import City
            db = SessionLocal()
            names = [c.name for c in db.query(City.name).all()]
            db.close()
            _city_names_cache.extend(names)
        except Exception:
            pass
    return _city_names_cache


def parse_city_from_address(address: str) -> str | None:
    """从地址字符串中解析城市名（如 '福州市仓山区...' → '福州'）
    返回不带"市"后缀的城市名，未匹配到返回 None
    """
    if not address:
        return None
    for city_name in _get_city_names():
        # city 表中存的是 "福州"、"厦门" 等不带"市"的名称
        if city_name in address or f"{city_name}市" in address:
            return city_name
    return None


def extract_short_name(full_name: str) -> str:
    """从经销商全称中提取核心商号（用于模糊匹配）"""
    name = full_name.strip()
    # 去除 4S- / 4s- 前缀（易车网特有）
    if name.startswith(("4S-", "4s-")):
        name = name[3:]
    for bp in _BRAND_PATTERNS:
        name = name.replace(bp, "")
    for city_name in _get_city_names():
        name = name.replace(city_name, "")
    for sp in _SUFFIX_PATTERNS:
        name = name.replace(sp, "")
    return name.strip()


def fuzzy_match_dealer(
    new_name: str, new_city: str,
    existing_dealers: list, threshold: float = 0.85
) -> int | None:
    """在同城市经销商中寻找最佳模糊匹配，返回 dealer.id 或 None"""
    new_short = extract_short_name(new_name)
    if not new_short:
        return None
    # 城市名归一化：去"市"后缀
    norm_city = new_city.rstrip("市") if new_city else ""
    best_id = None
    best_score = 0.0
    for dealer in existing_dealers:
        dealer_city = (dealer.city or "").rstrip("市")
        if dealer_city != norm_city:
            continue
        existing_short = dealer.short_name or extract_short_name(dealer.name)
        if not existing_short:
            continue
        # 精确匹配 short_name
        if new_short == existing_short:
            return dealer.id
        score = SequenceMatcher(None, new_short, existing_short).ratio()
        if score > best_score and score >= threshold:
            best_score = score
            best_id = dealer.id
    return best_id


# ========== 汽车之家平台表 upsert ==========

def upsert_ah_spec(db: Session, series_id: int, task_id: int,
                   ah_spec_id: int, name: str, guide_price: float = None):
    stmt = mysql_insert(AhCarSpec).values(
        series_id=series_id, ah_spec_id=ah_spec_id,
        name=name, guide_price=guide_price,
        is_active=True, task_id=task_id,
    )
    stmt = stmt.on_duplicate_key_update(
        name=stmt.inserted.name,
        guide_price=stmt.inserted.guide_price,
        is_active=True,
        task_id=stmt.inserted.task_id,
        updated_at=_cn_now(),
    )
    db.execute(stmt)


def deactivate_ah_missing(db: Session, series_id: int, active_ids: list[int]):
    """将不在 active_ids 中的汽车之家车型标为下线"""
    q = db.query(AhCarSpec).filter(
        AhCarSpec.series_id == series_id,
        AhCarSpec.is_active == True,
    )
    if active_ids:
        q = q.filter(AhCarSpec.ah_spec_id.notin_(active_ids))
    for spec in q.all():
        spec.is_active = False


def upsert_ah_dealer(db: Session, task_id: int,
                     ah_dealer_id: int, name: str,
                     province: str, city: str, dealer_type: str = "4S店",
                     address: str = ""):
    short = extract_short_name(name)
    stmt = mysql_insert(AhDealer).values(
        ah_dealer_id=ah_dealer_id, name=name, short_name=short,
        province=province, city=city, dealer_type=dealer_type,
        address=address, task_id=task_id,
    )
    stmt = stmt.on_duplicate_key_update(
        name=stmt.inserted.name,
        short_name=stmt.inserted.short_name,
        province=stmt.inserted.province,
        city=stmt.inserted.city,
        address=stmt.inserted.address,
        task_id=stmt.inserted.task_id,
        updated_at=_cn_now(),
    )
    db.execute(stmt)


def upsert_ah_price(db: Session, crawl_date: date, task_id: int,
                    series_id: int, ah_spec_id: int, ah_dealer_id: int,
                    province_id: int, dealer_price: float, guide_price: float = None,
                    ah_city_id: int = None):
    stmt = mysql_insert(AhPrice).values(
        crawl_date=crawl_date, series_id=series_id,
        ah_spec_id=ah_spec_id, ah_dealer_id=ah_dealer_id,
        province_id=province_id, ah_city_id=ah_city_id,
        dealer_price=dealer_price, guide_price=guide_price,
        task_id=task_id,
    )
    stmt = stmt.on_duplicate_key_update(
        dealer_price=stmt.inserted.dealer_price,
        guide_price=stmt.inserted.guide_price,
        ah_city_id=stmt.inserted.ah_city_id,
        task_id=stmt.inserted.task_id,
        updated_at=_cn_now(),
    )
    db.execute(stmt)


# ========== 懂车帝平台表 upsert ==========

def upsert_dcd_spec(db: Session, series_id: int, task_id: int,
                    dcd_car_id: int, name: str, guide_price: float = None):
    stmt = mysql_insert(DcdCarSpec).values(
        series_id=series_id, dcd_car_id=dcd_car_id,
        name=name, guide_price=guide_price,
        is_active=True, task_id=task_id,
    )
    stmt = stmt.on_duplicate_key_update(
        name=stmt.inserted.name,
        guide_price=stmt.inserted.guide_price,
        is_active=True,
        task_id=stmt.inserted.task_id,
        updated_at=_cn_now(),
    )
    db.execute(stmt)


def deactivate_dcd_missing(db: Session, series_id: int, active_ids: list[int]):
    q = db.query(DcdCarSpec).filter(
        DcdCarSpec.series_id == series_id,
        DcdCarSpec.is_active == True,
    )
    if active_ids:
        q = q.filter(DcdCarSpec.dcd_car_id.notin_(active_ids))
    for spec in q.all():
        spec.is_active = False


def upsert_dcd_dealer(db: Session, task_id: int,
                      dcd_dealer_id: str, name: str,
                      province: str, city: str, dealer_type: str = "4S店",
                      address: str = ""):
    short = extract_short_name(name)
    stmt = mysql_insert(DcdDealer).values(
        dcd_dealer_id=dcd_dealer_id, name=name, short_name=short,
        province=province, city=city, dealer_type=dealer_type,
        address=address, task_id=task_id,
    )
    # 现在从 address 解析城市，数据更可靠，允许更新
    stmt = stmt.on_duplicate_key_update(
        name=stmt.inserted.name,
        short_name=stmt.inserted.short_name,
        province=stmt.inserted.province,
        city=stmt.inserted.city,
        address=stmt.inserted.address,
        task_id=stmt.inserted.task_id,
        updated_at=_cn_now(),
    )
    db.execute(stmt)


def upsert_dcd_price(db: Session, crawl_date: date, task_id: int,
                     series_id: int, dcd_car_id: int, dcd_dealer_id: str,
                     city_name: str, price: float, discount: float = None):
    stmt = mysql_insert(DcdPrice).values(
        crawl_date=crawl_date, series_id=series_id,
        dcd_car_id=dcd_car_id, dcd_dealer_id=dcd_dealer_id,
        city_name=city_name,
        price=price, discount=discount,
        task_id=task_id,
    )
    stmt = stmt.on_duplicate_key_update(
        price=stmt.inserted.price,
        discount=stmt.inserted.discount,
        task_id=stmt.inserted.task_id,
        updated_at=_cn_now(),
    )
    db.execute(stmt)


# ========== 易车网平台表 upsert ==========

def upsert_yc_spec(db: Session, series_id: int, task_id: int,
                   yc_car_id: int, name: str, guide_price: float = None):
    stmt = mysql_insert(YcCarSpec).values(
        series_id=series_id, yc_car_id=yc_car_id,
        name=name, guide_price=guide_price,
        is_active=True, task_id=task_id,
    )
    stmt = stmt.on_duplicate_key_update(
        name=stmt.inserted.name,
        guide_price=stmt.inserted.guide_price,
        is_active=True,
        task_id=stmt.inserted.task_id,
        updated_at=_cn_now(),
    )
    db.execute(stmt)


def deactivate_yc_missing(db: Session, series_id: int, active_ids: list[int]):
    q = db.query(YcCarSpec).filter(
        YcCarSpec.series_id == series_id,
        YcCarSpec.is_active == True,
    )
    if active_ids:
        q = q.filter(YcCarSpec.yc_car_id.notin_(active_ids))
    for spec in q.all():
        spec.is_active = False


def upsert_yc_dealer(db: Session, task_id: int,
                     yc_dealer_id: str, name: str,
                     province: str, city: str, dealer_type: str = "4S店",
                     address: str = ""):
    short = extract_short_name(name)
    values = dict(
        yc_dealer_id=yc_dealer_id, name=name, short_name=short,
        province=province, city=city, dealer_type=dealer_type, task_id=task_id,
    )
    if address:
        values["address"] = address
    stmt = mysql_insert(YcDealer).values(**values)
    # province/city 只在 INSERT 时写入，UPDATE 时不覆盖
    update_dict = dict(
        name=stmt.inserted.name,
        short_name=stmt.inserted.short_name,
        task_id=stmt.inserted.task_id,
        updated_at=_cn_now(),
    )
    if address:
        update_dict["address"] = stmt.inserted.address
    stmt = stmt.on_duplicate_key_update(**update_dict)
    db.execute(stmt)


def upsert_yc_price(db: Session, crawl_date: date, task_id: int,
                    series_id: int, yc_car_id: int, yc_dealer_id: str,
                    yc_city_id: int, price: float):
    stmt = mysql_insert(YcPrice).values(
        crawl_date=crawl_date, series_id=series_id,
        yc_car_id=yc_car_id, yc_dealer_id=yc_dealer_id,
        yc_city_id=yc_city_id,
        price=price,
        task_id=task_id,
    )
    stmt = stmt.on_duplicate_key_update(
        price=stmt.inserted.price,
        task_id=stmt.inserted.task_id,
        updated_at=_cn_now(),
    )
    db.execute(stmt)


# ========== API 调用日志（批量缓冲） ==========

_log_buffer: list[dict] = []
_log_lock = threading.Lock()
_LOG_BATCH_SIZE = 50


def _build_log_entry(
    task_id: int, platform: str, series_id: int,
    api_name: str, url: str = "", request_params: str = "",
    http_status: int = None, biz_status: str = "",
    response_body: str = None,
    success: bool = True,
    error_type: str = None, error_msg: str = None,
    duration_ms: int = 0,
    city: str = None,
    attempt_num: int = 1,
    parent_log_id: int = None,
    proxy_ip: str = None,
) -> dict:
    """构造单条API日志的字典"""
    url_readable = ""
    if url:
        try:
            url_readable = urllib.parse.unquote(url)[:2000]
        except Exception:
            url_readable = url[:2000]

    return dict(
        task_id=task_id, platform=platform, series_id=series_id,
        api_name=api_name,
        request_url=(url[:2000] if url else ""),
        request_url_readable=url_readable,
        request_params=(request_params[:1000] if request_params else ""),
        http_status=http_status,
        biz_status=(biz_status[:50] if biz_status else ""),
        response_body=response_body,
        success=success,
        error_type=(error_type[:50] if error_type else None),
        error_msg=(error_msg[:500] if error_msg else None),
        duration_ms=duration_ms,
        city=(city or "")[:32] or None,
        attempt_num=attempt_num,
        parent_log_id=parent_log_id,
        proxy_ip=(proxy_ip or "")[:64] or None,
    )


def log_api_call(
    db_factory, task_id: int, platform: str, series_id: int,
    api_name: str, url: str = "", request_params: str = "",
    http_status: int = None, biz_status: str = "",
    response_body: str = None,
    success: bool = True,
    error_type: str = None, error_msg: str = None,
    duration_ms: int = 0,
    city: str = None,
    attempt_num: int = 1,
    parent_log_id: int = None,
    proxy_ip: str = None,
):
    """记录 API 调用日志，缓冲到 _LOG_BATCH_SIZE 条后批量写入"""
    entry = _build_log_entry(
        task_id=task_id, platform=platform, series_id=series_id,
        api_name=api_name, url=url, request_params=request_params,
        http_status=http_status, biz_status=biz_status,
        response_body=response_body, success=success,
        error_type=error_type, error_msg=error_msg,
        duration_ms=duration_ms,
        city=city, attempt_num=attempt_num,
        parent_log_id=parent_log_id, proxy_ip=proxy_ip,
    )

    batch_to_write = None
    with _log_lock:
        _log_buffer.append(entry)
        if len(_log_buffer) >= _LOG_BATCH_SIZE:
            batch_to_write = _log_buffer.copy()
            _log_buffer.clear()

    if batch_to_write:
        _write_log_batch(db_factory, batch_to_write)


def log_api_call_get_id(db_factory, **kwargs) -> int | None:
    """写入单条API日志并返回其ID（用于重试链的parent_log_id）"""
    entry = _build_log_entry(**kwargs)
    try:
        db = db_factory()
        obj = ApiCallLog(**entry)
        db.add(obj)
        db.commit()
        log_id = obj.id
        db.close()
        return log_id
    except Exception:
        return None


def flush_api_logs(db_factory):
    """刷写缓冲区中剩余的日志（任务结束时调用）"""
    with _log_lock:
        batch = _log_buffer.copy()
        _log_buffer.clear()
    if batch:
        _write_log_batch(db_factory, batch)


def _write_log_batch(db_factory, batch: list[dict]):
    """批量写入日志记录"""
    db = db_factory()
    try:
        db.bulk_insert_mappings(ApiCallLog, batch)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.debug(f"[log_api_call] 批量写入失败({len(batch)}条): {e}")
    finally:
        db.close()


# ========== Origin 表过期数据清理 ==========

ORIGIN_RETENTION_DAYS = int(os.getenv("ORIGIN_RETENTION_DAYS", "60"))

_ORIGIN_TABLES = [
    AhCarSpec, AhDealer, AhPrice,
    DcdCarSpec, DcdDealer, DcdPrice,
    YcCarSpec, YcDealer, YcPrice,
]


def cleanup_origin_tables(db_factory, retention_days: int = None) -> dict:
    """清理超过 retention_days 天的 origin 数据，返回各表删除行数"""
    days = retention_days if retention_days is not None else ORIGIN_RETENTION_DAYS
    cutoff = _cn_now() - timedelta(days=days)
    stats = {}
    db = db_factory()
    try:
        for model in _ORIGIN_TABLES:
            table_name = model.__tablename__
            deleted = db.query(model).filter(model.updated_at < cutoff).delete(synchronize_session=False)
            stats[table_name] = deleted
        # 同时清理过期的 api_call_log
        deleted_logs = db.query(ApiCallLog).filter(ApiCallLog.created_at < cutoff).delete(synchronize_session=False)
        stats["api_call_log"] = deleted_logs
        db.commit()
        total = sum(stats.values())
        if total > 0:
            logger.info(f"[cleanup] 清理 {days} 天前数据: {stats}")
    except Exception as e:
        db.rollback()
        logger.error(f"[cleanup] 清理失败: {e}")
    finally:
        db.close()
    return stats
