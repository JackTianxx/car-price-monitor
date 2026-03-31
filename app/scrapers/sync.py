"""
Sync 聚合模块 - 增量模式

sync_specs:   从 origin_spec 增量匹配到 car_spec（不推翻重建）
sync_dealers: 从 origin_dealer 增量匹配到 dealer（不推翻重建）
sync_prices:  从 origin_price 映射聚合到 dealer_price（按 task_id 幂等）
"""
import logging
from difflib import SequenceMatcher

from sqlalchemy.orm import Session
from sqlalchemy import delete as sa_delete

from app.models import (
    CarSpec, Dealer, DealerPrice,
    OriginSpec, OriginDealer, OriginPrice,
)
from app.scrapers.db_ops import normalize_spec_name, fuzzy_match_dealer, extract_short_name

logger = logging.getLogger(__name__)

# 平台 → unified 字段映射
PLATFORM_SPEC_FIELD = {
    "autohome": "autohome_spec_id",
    "dongchedi": "dongchedi_car_id",
    "yiche": "yiche_car_id",
}

PLATFORM_DEALER_FIELD = {
    "autohome": ("autohome_dealer_id", "autohome_name"),
    "dongchedi": ("dongchedi_dealer_id", "dongchedi_name"),
    "yiche": ("yiche_dealer_id", "yiche_name"),
}


# ========== sync_specs ==========

def sync_specs(db_factory, task_id: int, series_ids: list[int]) -> dict:
    """增量车型匹配：从本次 origin_spec 快照补充 car_spec。
    不清空已有映射，match_status='manual' 的只做平台ID精确匹配。
    """
    db: Session = db_factory()
    stats = {"matched": 0, "created": 0, "total": 0}
    try:
        origins = db.query(OriginSpec).filter(
            OriginSpec.task_id == task_id,
            OriginSpec.series_id.in_(series_ids),
        ).all()

        for o in origins:
            stats["total"] += 1
            unified_field = PLATFORM_SPEC_FIELD.get(o.platform)
            if not unified_field:
                continue

            # ① 平台ID精确匹配（所有记录都做，含 manual）
            target = db.query(CarSpec).filter(
                CarSpec.series_id == o.series_id,
                getattr(CarSpec, unified_field) == int(o.platform_spec_id),
            ).first()
            if target:
                target.is_active = True
                stats["matched"] += 1
                continue

            # manual 记录保护：检查是否已被人工归到某个 manual spec
            existing_manual = db.query(CarSpec).filter(
                CarSpec.series_id == o.series_id,
                CarSpec.match_status == "manual",
            ).all()
            skip = False
            for m in existing_manual:
                if _spec_already_covered(m, o.platform, o.platform_spec_id):
                    skip = True
                    break
            if skip:
                stats["matched"] += 1
                continue

            # ② 模糊匹配（仅 auto 记录作为候选）
            candidates = db.query(CarSpec).filter(
                CarSpec.series_id == o.series_id,
                CarSpec.match_status != "manual",
            ).all()
            target = _match_spec_fuzzy(o.name, o.guide_price, candidates)
            if target:
                setattr(target, unified_field, int(o.platform_spec_id))
                if o.guide_price and not target.guide_price:
                    target.guide_price = o.guide_price
                target.is_active = True
                stats["matched"] += 1
                continue

            # ③ 新建
            new_spec = CarSpec(
                series_id=o.series_id, name=o.name,
                guide_price=o.guide_price, is_active=True,
                match_status="auto",
            )
            setattr(new_spec, unified_field, int(o.platform_spec_id))
            db.add(new_spec)
            db.flush()
            stats["created"] += 1

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[sync_specs] 失败: {e}")
        raise
    finally:
        db.close()

    logger.info(f"[sync_specs] task#{task_id}: matched={stats['matched']} created={stats['created']} total={stats['total']}")
    return stats


def _spec_already_covered(spec: CarSpec, platform: str, platform_spec_id: str) -> bool:
    """检查某个 manual car_spec 是否已包含该平台ID"""
    field = PLATFORM_SPEC_FIELD.get(platform)
    if not field:
        return False
    return str(getattr(spec, field, "") or "") == str(platform_spec_id)


def _match_spec_fuzzy(name: str, guide_price: float, candidates: list[CarSpec]) -> CarSpec | None:
    """同车系内模糊匹配：指导价 ±0.05 + 名称相似度 > 0.85"""
    if not guide_price or not name:
        return None
    nn = normalize_spec_name(name)
    best = None
    best_score = 0.0
    for c in candidates:
        if not c.guide_price or abs(c.guide_price - guide_price) > 0.05:
            continue
        c_nn = normalize_spec_name(c.name)
        if not nn or not c_nn:
            continue
        score = SequenceMatcher(None, nn, c_nn).ratio()
        if score > best_score and score > 0.85:
            best_score = score
            best = c
    return best


# ========== sync_dealers ==========

def sync_dealers(db_factory, task_id: int) -> dict:
    """增量经销商匹配：从本次 origin_dealer 快照补充 dealer。
    不清空已有映射，match_status='manual_matched' 的只做平台ID精确匹配。
    """
    db: Session = db_factory()
    stats = {"matched": 0, "fuzzy_matched": 0, "created": 0, "total": 0}
    try:
        origins = db.query(OriginDealer).filter(
            OriginDealer.task_id == task_id,
        ).all()

        # 构建平台ID索引加速查找
        all_dealers = db.query(Dealer).all()
        id_indexes = {
            "autohome_dealer_id": {str(d.autohome_dealer_id): d for d in all_dealers if d.autohome_dealer_id},
            "dongchedi_dealer_id": {str(d.dongchedi_dealer_id): d for d in all_dealers if d.dongchedi_dealer_id},
            "yiche_dealer_id": {str(d.yiche_dealer_id): d for d in all_dealers if d.yiche_dealer_id},
        }

        for o in origins:
            stats["total"] += 1
            fields = PLATFORM_DEALER_FIELD.get(o.platform)
            if not fields:
                continue
            id_field, name_field = fields

            # ① 平台ID精确匹配
            target = id_indexes[id_field].get(str(o.platform_dealer_id))
            if target:
                setattr(target, name_field, o.name)
                target.is_active = True
                stats["matched"] += 1
                continue

            # ② 模糊名称匹配（仅非 manual_matched）
            target = _fuzzy_find_dealer(o.name, o.city, all_dealers)
            if target and target.match_status != "manual_matched":
                setattr(target, id_field, o.platform_dealer_id)
                setattr(target, name_field, o.name)
                id_indexes[id_field][str(o.platform_dealer_id)] = target
                target.is_active = True
                _update_dealer_match_status(target)
                stats["fuzzy_matched"] += 1
                continue

            # ③ 新建
            new_d = Dealer(
                name=o.name,
                short_name=extract_short_name(o.name),
                province=o.province or "",
                city=o.city or "",
                dealer_type=o.dealer_type or "4S店",
                match_status="unmatched",
                is_active=True,
            )
            setattr(new_d, id_field, o.platform_dealer_id)
            setattr(new_d, name_field, o.name)
            db.add(new_d)
            db.flush()
            all_dealers.append(new_d)
            id_indexes[id_field][str(o.platform_dealer_id)] = new_d
            stats["created"] += 1

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[sync_dealers] 失败: {e}")
        raise
    finally:
        db.close()

    logger.info(
        f"[sync_dealers] task#{task_id}: matched={stats['matched']} "
        f"fuzzy={stats['fuzzy_matched']} created={stats['created']} total={stats['total']}"
    )
    return stats


def _fuzzy_find_dealer(name: str, city: str, all_dealers: list) -> Dealer | None:
    if not name or not city:
        return None
    dealer_id = fuzzy_match_dealer(name, city, all_dealers, threshold=0.85)
    if dealer_id:
        for d in all_dealers:
            if d.id == dealer_id:
                return d
    return None


def _update_dealer_match_status(dealer: Dealer):
    if dealer.match_status == "manual_matched":
        return
    count = sum([
        bool(dealer.autohome_dealer_id),
        bool(dealer.dongchedi_dealer_id),
        bool(dealer.yiche_dealer_id),
    ])
    if count >= 2:
        dealer.match_status = "auto_matched"


# ========== sync_prices ==========

def sync_prices(db_factory, task_id: int) -> dict:
    """从 origin_price 映射到 dealer_price（按 task_id 幂等）。
    先 DELETE 再 INSERT，保证重跑安全。
    """
    db: Session = db_factory()
    stats = {"written": 0, "dealer_miss": 0, "spec_miss": 0, "total": 0}
    try:
        # 幂等清除
        db.execute(sa_delete(DealerPrice).where(DealerPrice.task_id == task_id))
        db.flush()

        # 构建映射索引
        all_dealers = db.query(Dealer).all()
        dealer_indexes = {
            "autohome": {str(d.autohome_dealer_id): d.id for d in all_dealers if d.autohome_dealer_id},
            "dongchedi": {str(d.dongchedi_dealer_id): d.id for d in all_dealers if d.dongchedi_dealer_id},
            "yiche": {str(d.yiche_dealer_id): d.id for d in all_dealers if d.yiche_dealer_id},
        }

        all_specs = db.query(CarSpec).all()
        spec_indexes = {
            "autohome": {str(s.autohome_spec_id): s.id for s in all_specs if s.autohome_spec_id},
            "dongchedi": {str(s.dongchedi_car_id): s.id for s in all_specs if s.dongchedi_car_id},
            "yiche": {str(s.yiche_car_id): s.id for s in all_specs if s.yiche_car_id},
        }

        # 批量读取 origin_price
        origins = db.query(OriginPrice).filter(OriginPrice.task_id == task_id).all()

        batch = []
        for o in origins:
            stats["total"] += 1
            dealer_id = dealer_indexes.get(o.platform, {}).get(str(o.platform_dealer_id))
            if not dealer_id:
                stats["dealer_miss"] += 1
                continue

            spec_id = 0
            if o.platform_spec_id:
                spec_id = spec_indexes.get(o.platform, {}).get(str(o.platform_spec_id), 0)
                if spec_id == 0:
                    stats["spec_miss"] += 1

            batch.append(DealerPrice(
                task_id=task_id, crawl_date=o.crawl_date,
                dealer_id=dealer_id, series_id=o.series_id,
                spec_id=spec_id, source=o.platform,
                dealer_price=o.dealer_price,
                guide_price=o.guide_price,
                discount=o.discount,
                price_level="dealer",
            ))

            if len(batch) >= 500:
                db.bulk_save_objects(batch)
                db.flush()
                batch.clear()

        if batch:
            db.bulk_save_objects(batch)

        db.commit()
        stats["written"] = stats["total"] - stats["dealer_miss"]
    except Exception as e:
        db.rollback()
        logger.error(f"[sync_prices] 失败: {e}")
        raise
    finally:
        db.close()

    logger.info(
        f"[sync_prices] task#{task_id}: written={stats['written']} "
        f"dealer_miss={stats['dealer_miss']} spec_miss={stats['spec_miss']} total={stats['total']}"
    )
    return stats
