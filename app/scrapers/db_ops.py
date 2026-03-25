"""
采集 DB 操作层
- upsert_spec: 写入/更新车型记录（含平台is_active字段）
- ensure_dealer: 查找或新建经销商
- upsert_dealer_price: 写入报价（INSERT ON DUPLICATE KEY UPDATE）
- write_raw_*: raw 表写入（INSERT ON DUPLICATE KEY UPDATE）
- write_fetch_log: 记录失败/空响应
- extract_short_name / fuzzy_match_dealer: 经销商匹配工具
"""
import json
import re
import logging
from datetime import date
from difflib import SequenceMatcher

from sqlalchemy.orm import Session
from sqlalchemy.dialects.mysql import insert as mysql_insert

from app.models import (
    CarSpec, Dealer, DealerPrice,
    RawAutohomeSpec, RawAutohomePrice,
    RawDongchediSpec, RawDongchediPrice,
    RawYicheSpec, RawYichePrice,
    RawFetchLog,
)
from app.scrapers.base import CITY_PROVINCE_MAP, _cn_now

logger = logging.getLogger(__name__)

# ========== 经销商名称处理 ==========

_BRAND_PATTERNS = [
    "东风日产", "东风本田", "广汽丰田", "一汽丰田", "上汽大众",
    "广汽本田", "一汽大众", "北京现代", "长安马自达",
]
_SUFFIX_PATTERNS = [
    "4S店", "特约销售服务店", "专营店", "旗舰店", "销售服务有限公司",
    "汽车销售服务有限公司", "汽车销售有限公司", "汽车服务有限公司",
    "有限公司", "有限责任公司",
]


def extract_short_name(full_name: str) -> str:
    """从经销商全称中提取核心商号（用于模糊匹配）"""
    name = full_name.strip()
    for bp in _BRAND_PATTERNS:
        name = name.replace(bp, "")
    for city in CITY_PROVINCE_MAP:
        name = name.replace(city, "")
    for sp in _SUFFIX_PATTERNS:
        name = name.replace(sp, "")
    return name.strip()


def fuzzy_match_dealer(
    new_name: str, new_city: str,
    existing_dealers: list, threshold: float = 0.6
) -> int | None:
    """在同城市经销商中寻找最佳模糊匹配，返回 dealer.id 或 None"""
    new_short = extract_short_name(new_name)
    if not new_short:
        return None
    best_id = None
    best_score = 0.0
    for dealer in existing_dealers:
        if dealer.city != new_city:
            continue
        existing_short = dealer.short_name or extract_short_name(dealer.name)
        if not existing_short:
            continue
        score = SequenceMatcher(None, new_short, existing_short).ratio()
        if score > best_score and score >= threshold:
            best_score = score
            best_id = dealer.id
    return best_id


# ========== 车型 upsert ==========

def _normalize_spec_name(name: str) -> str:
    """去年份/多余空格，用于宽松匹配"""
    return re.sub(r'\d{4}款\s*', '', name).strip()


def upsert_spec(
    db: Session, series_id: int, name: str, guide_price: float = None,
    autohome_spec_id: int = None, dongchedi_car_id: int = None,
    yiche_car_id: int = None,
    platform: str = None,
) -> int:
    """写入或更新 car_spec 记录。
    - 精确匹配：series_id + name
    - 宽松匹配（P1 fix）：去年份后相同视为同款，补填平台ID不新建行
    - 平台独立 is_active 字段：更新对应平台字段并重算 is_active
    返回新增数量（0 或 1）
    """
    if not name:
        return 0

    # 精确查找
    existing = db.query(CarSpec).filter(
        CarSpec.series_id == series_id, CarSpec.name == name
    ).first()

    # 宽松匹配：去年份后相同
    if not existing:
        normalized = _normalize_spec_name(name)
        if normalized:
            candidates = db.query(CarSpec).filter(CarSpec.series_id == series_id).all()
            for c in candidates:
                if _normalize_spec_name(c.name) == normalized:
                    existing = c
                    break

    if existing:
        if autohome_spec_id and not existing.autohome_spec_id:
            existing.autohome_spec_id = autohome_spec_id
        if dongchedi_car_id and not existing.dongchedi_car_id:
            existing.dongchedi_car_id = dongchedi_car_id
        if yiche_car_id and not existing.yiche_car_id:
            existing.yiche_car_id = yiche_car_id
        if guide_price and not existing.guide_price:
            existing.guide_price = guide_price
        # 更新平台 is_active，重算综合 is_active
        _set_platform_active(existing, platform, True)
        # 不在此处 commit，由调用方（fetch_specs）批量 commit
        return 0
    else:
        spec = CarSpec(
            series_id=series_id, name=name, guide_price=guide_price,
            autohome_spec_id=autohome_spec_id,
            dongchedi_car_id=dongchedi_car_id,
            yiche_car_id=yiche_car_id,
        )
        _set_platform_active(spec, platform, True)
        db.add(spec)
        # 不在此处 commit，由调用方批量 commit
        return 1


def _set_platform_active(spec: CarSpec, platform: str | None, value: bool):
    """设置平台 is_active 字段，同时重算综合 is_active"""
    if platform == "autohome":
        spec.ah_is_active = value
    elif platform == "dongchedi":
        spec.dcd_is_active = value
    elif platform == "yiche":
        spec.yc_is_active = value
    # 重算综合 is_active：任意平台在售即为 True
    spec.is_active = bool(spec.ah_is_active or spec.dcd_is_active or spec.yc_is_active)


def deactivate_missing_specs(
    db: Session, series_id: int, platform: str, active_ids: list
):
    """将不在 active_ids 中的旧款的平台 is_active 标为 False，重算综合 is_active
    注意：active_ids 为空时仍然执行（表示该平台该车系全部下线）
    """
    col_map = {
        "autohome": (CarSpec.autohome_spec_id, "ah_is_active"),
        "dongchedi": (CarSpec.dongchedi_car_id, "dcd_is_active"),
        "yiche": (CarSpec.yiche_car_id, "yc_is_active"),
    }
    if platform not in col_map:
        return
    id_col, active_field = col_map[platform]
    # active_ids 为空时查询所有有该平台ID的记录（全部标为下线）
    stale_query = db.query(CarSpec).filter(
        CarSpec.series_id == series_id,
        id_col.isnot(None),
        getattr(CarSpec, active_field) == True,
    )
    if active_ids:
        stale_query = stale_query.filter(id_col.notin_(active_ids))
    stale = stale_query.all()
    for spec in stale:
        setattr(spec, active_field, False)
        spec.is_active = bool(spec.ah_is_active or spec.dcd_is_active or spec.yc_is_active)
    if stale:
        db.commit()


# ========== 经销商 upsert ==========

def ensure_dealer(
    db: Session, name: str, province: str, city: str,
    dealer_type: str = "4S店",
    autohome_dealer_id: int = None, autohome_name: str = None,
    dongchedi_dealer_id: str = None, dongchedi_name: str = None,
    yiche_dealer_id: str = None, yiche_name: str = None,
) -> "Dealer | None":
    """查找或新建经销商，返回 Dealer 对象；name 为空返回 None"""
    if not name:
        return None
    # 按平台ID查找
    if autohome_dealer_id:
        d = db.query(Dealer).filter(Dealer.autohome_dealer_id == autohome_dealer_id).first()
        if d:
            _fill_dealer_ids(d, db, autohome_dealer_id=autohome_dealer_id,
                             autohome_name=autohome_name)
            return d
    if dongchedi_dealer_id:
        d = db.query(Dealer).filter(Dealer.dongchedi_dealer_id == dongchedi_dealer_id).first()
        if d:
            _fill_dealer_ids(d, db, dongchedi_dealer_id=dongchedi_dealer_id,
                             dongchedi_name=dongchedi_name)
            return d
    if yiche_dealer_id:
        d = db.query(Dealer).filter(Dealer.yiche_dealer_id == yiche_dealer_id).first()
        if d:
            _fill_dealer_ids(d, db, yiche_dealer_id=yiche_dealer_id,
                             yiche_name=yiche_name)
            return d
    # 新建
    short = extract_short_name(name)
    dealer = Dealer(
        name=name, short_name=short,
        province=province, city=city, dealer_type=dealer_type,
        autohome_dealer_id=autohome_dealer_id, autohome_name=autohome_name,
        dongchedi_dealer_id=dongchedi_dealer_id, dongchedi_name=dongchedi_name,
        yiche_dealer_id=yiche_dealer_id, yiche_name=yiche_name,
    )
    db.add(dealer)
    db.commit()
    db.refresh(dealer)
    return dealer


def _fill_dealer_ids(dealer: "Dealer", db: Session, **kwargs):
    """将缺失的平台ID填充到已有经销商记录"""
    changed = False
    for key, val in kwargs.items():
        if val and not getattr(dealer, key, None):
            setattr(dealer, key, val)
            changed = True
    if changed:
        db.commit()


# ========== 报价 upsert ==========

def upsert_dealer_price(
    db: Session, crawl_date: date, dealer_id: int,
    series_id: int, spec_id: "int | None",
    source: str, dealer_price: "float | None",
    guide_price: "float | None", discount: "float | None",
    price_level: str, raw_data: str = None,
) -> int:
    """写入 dealer_price（INSERT ON DUPLICATE KEY UPDATE），返回 1 表示成功"""
    effective_spec_id = spec_id if spec_id is not None else 0
    row = {
        "crawl_date": crawl_date,
        "dealer_id": dealer_id,
        "series_id": series_id,
        "spec_id": effective_spec_id,
        "source": source,
        "dealer_price": dealer_price,
        "guide_price": guide_price,
        "discount": discount,
        "price_level": price_level,
        "raw_data": raw_data,
    }
    try:
        stmt = mysql_insert(DealerPrice).values(**row)
        stmt = stmt.on_duplicate_key_update(
            dealer_price=stmt.inserted.dealer_price,
            guide_price=stmt.inserted.guide_price,
            discount=stmt.inserted.discount,
            price_level=stmt.inserted.price_level,
            raw_data=stmt.inserted.raw_data,
        )
        db.execute(stmt)
        db.commit()
        return 1
    except Exception as e:
        db.rollback()
        logger.warning(f"[upsert_price] dealer={dealer_id} series={series_id}: {e}")
        return 0


# ========== raw 表写入 ==========

def write_raw_autohome_spec(db: Session, task_id: int, series_id: int, spec: dict):
    stmt = mysql_insert(RawAutohomeSpec).values(
        task_id=task_id, series_id=series_id,
        autohome_spec_id=spec["spec_id"],
        spec_name=spec.get("spec_name", ""),
        guide_price=round(spec["guide_price"] / 10000, 2) if spec.get("guide_price") else None,
        state=spec.get("state"),
        raw_json=json.dumps(spec, ensure_ascii=False)[:2000],
    ).on_duplicate_key_update(fetched_at=_cn_now())
    db.execute(stmt)


def write_raw_autohome_price(db: Session, task_id: int, series_id: int,
                              spec_id: int, province_id: int, item: dict):
    stmt = mysql_insert(RawAutohomePrice).values(
        task_id=task_id, series_id=series_id,
        autohome_spec_id=spec_id,
        province_id=province_id,
        autohome_dealer_id=item["dealer_id"],
        dealer_name=item.get("dealer_name", ""),
        city=item.get("city", ""),
        dealer_price=round(item["news_price"] / 10000, 2) if item.get("news_price") else None,
        guide_price=round(item["original_price"] / 10000, 2) if item.get("original_price") else None,
        raw_json=json.dumps(item, ensure_ascii=False)[:2000],
    ).on_duplicate_key_update(fetched_at=_cn_now())
    db.execute(stmt)


def write_raw_dongchedi_spec(db: Session, task_id: int, series_id: int,
                              car: dict, tab_key: str = "online_all"):
    stmt = mysql_insert(RawDongchediSpec).values(
        task_id=task_id, series_id=series_id,
        dongchedi_car_id=car["car_id"],
        car_name=car.get("car_name", ""),
        tab_key=tab_key,
        raw_json=json.dumps(car, ensure_ascii=False)[:2000],
    ).on_duplicate_key_update(fetched_at=_cn_now())
    db.execute(stmt)


def write_raw_dongchedi_price(db: Session, task_id: int, series_id: int,
                               car_id: int, city_name: str, item: dict,
                               price: float, discount: "float | None"):
    dealer_id = str(item.get("dealer_id") or item.get("dealer_id_v2", ""))
    stmt = mysql_insert(RawDongchediPrice).values(
        task_id=task_id, series_id=series_id,
        dongchedi_car_id=car_id,
        city_name=city_name,
        dongchedi_dealer_id=dealer_id,
        dealer_name=item.get("dealer_name", ""),
        price=price,
        discount=discount,
        raw_json=json.dumps(item, ensure_ascii=False)[:2000],
    ).on_duplicate_key_update(fetched_at=_cn_now())
    db.execute(stmt)


def write_raw_yiche_spec(db: Session, task_id: int, series_id: int, car: dict):
    stmt = mysql_insert(RawYicheSpec).values(
        task_id=task_id, series_id=series_id,
        yiche_car_id=car["car_id"],
        spec_name=car.get("name", ""),
        guide_price=float(car["refer_price"]) if car.get("refer_price") else None,
        raw_json=json.dumps(car.get("raw", {}), ensure_ascii=False)[:2000],
    ).on_duplicate_key_update(fetched_at=_cn_now())
    db.execute(stmt)


def write_raw_yiche_price(db: Session, task_id: int, series_id: int,
                           car_id: int, city_id: int, item: dict, price: float):
    stmt = mysql_insert(RawYichePrice).values(
        task_id=task_id, series_id=series_id,
        yiche_car_id=car_id,
        yiche_city_id=city_id,
        yiche_dealer_id=str(item["dealer_id"]),
        dealer_name=item.get("dealer_name", ""),
        price=price,
        raw_json=json.dumps(item.get("raw", {}), ensure_ascii=False)[:2000],
    ).on_duplicate_key_update(fetched_at=_cn_now())
    db.execute(stmt)


def write_fetch_log(db: Session, task_id: int, platform: str,
                    series_id: int, request_key: str,
                    status: str, error_msg: str = ""):
    """记录失败或空响应到 raw_fetch_log"""
    try:
        log = RawFetchLog(
            task_id=task_id, platform=platform, series_id=series_id,
            request_key=request_key, status=status,
            error_msg=error_msg[:500] if error_msg else "",
        )
        db.add(log)
        db.commit()
    except Exception:
        db.rollback()
