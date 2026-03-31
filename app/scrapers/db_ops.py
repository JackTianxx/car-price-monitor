"""
采集 DB 操作层（ETL 重构版）
- 平台表 upsert：upsert_ah_spec / upsert_ah_dealer / upsert_dealer_price 等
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

from app.models import (
    OriginSpec, OriginDealer, OriginPrice,
    ApiCallLog, DealerPrice,
)
from app.scrapers.base import _cn_now

logger = logging.getLogger(__name__)


# ========== 车型名称归一化（供 sync.py / upsert 使用） ==========

def normalize_spec_name(name: str) -> str:
    """归一化车型名称用于跨平台匹配
    保留年款前缀（防止不同年款同名车型互相覆盖），
    去除平台差异噪音（变速箱代号、"智能电混"修饰词、大小写差异）
    """
    n = re.sub(r'智能电混', '', name)         # DCD 独有前缀
    n = re.sub(r'(?:[A-Z]-)?CVT', '', n, flags=re.IGNORECASE)  # 变速箱: CVT/S-CVT/E-CVT
    n = re.sub(r'\s+', '', n)                 # 折叠空白
    n = n.replace('版', '款')                  # 统一款/版
    n = n.lower()                              # 统一大小写（Plus vs PLUS）
    return n.strip()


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


# ========== 快照层写入（纯 INSERT，不 upsert） ==========

def insert_origin_spec(db: Session, task_id: int, crawl_date, platform: str,
                       series_id: int, platform_spec_id, name: str,
                       guide_price: float = None, is_active: bool = True):
    db.add(OriginSpec(
        task_id=task_id, crawl_date=crawl_date, platform=platform,
        series_id=series_id, platform_spec_id=str(platform_spec_id),
        name=name, guide_price=guide_price, is_active=is_active,
    ))


def insert_origin_dealer(db: Session, task_id: int, crawl_date, platform: str,
                         platform_dealer_id, name: str, short_name: str,
                         province: str, city: str, dealer_type: str = "4S店",
                         address: str = ""):
    db.add(OriginDealer(
        task_id=task_id, crawl_date=crawl_date, platform=platform,
        platform_dealer_id=str(platform_dealer_id),
        name=name, short_name=short_name,
        province=province or "", city=city or "",
        dealer_type=dealer_type, address=address or "",
    ))


def insert_origin_price(db: Session, task_id: int, crawl_date, platform: str,
                        series_id: int, platform_dealer_id, platform_spec_id,
                        spec_name: str, dealer_price_val: float,
                        guide_price: float = None, discount: float = None,
                        raw_data: str = None):
    db.add(OriginPrice(
        task_id=task_id, crawl_date=crawl_date, platform=platform,
        series_id=series_id,
        platform_dealer_id=str(platform_dealer_id),
        platform_spec_id=str(platform_spec_id) if platform_spec_id else None,
        spec_name=spec_name, dealer_price=dealer_price_val,
        guide_price=guide_price, discount=discount,
        raw_data=raw_data,
    ))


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


def cleanup_origin_tables(db_factory, retention_days: int = None) -> dict:
    """清理超过 retention_days 天的 origin 快照数据（按 crawl_date）"""
    days = retention_days if retention_days is not None else ORIGIN_RETENTION_DAYS
    cutoff_date = (_cn_now() - timedelta(days=days)).date()
    stats = {}
    db = db_factory()
    try:
        for model in [OriginSpec, OriginDealer, OriginPrice]:
            table_name = model.__tablename__
            deleted = db.query(model).filter(
                model.crawl_date < cutoff_date
            ).delete(synchronize_session=False)
            stats[table_name] = deleted
        deleted_logs = db.query(ApiCallLog).filter(
            ApiCallLog.created_at < _cn_now() - timedelta(days=days)
        ).delete(synchronize_session=False)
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
