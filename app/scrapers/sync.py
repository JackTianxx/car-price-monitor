"""
Sync 聚合模块 - 从 Platform Layer 读取数据，匹配聚合后写入 Unified Layer

sync_specs(db_factory, series_ids)  → 跨平台车型匹配
sync_dealers(db_factory)            → 跨平台经销商匹配
sync_prices(db_factory, crawl_date) → 通过 spec/dealer 映射写入统一报价
"""
import re
import json
import logging
from datetime import date
from difflib import SequenceMatcher

from sqlalchemy.orm import Session
from sqlalchemy import func, delete as sa_delete
from sqlalchemy.dialects.mysql import insert as mysql_insert

from app.models import (
    CarSpec, Dealer, DealerPrice,
    AhCarSpec, AhDealer, AhPrice,
    DcdCarSpec, DcdDealer, DcdPrice,
    YcCarSpec, YcDealer, YcPrice,
)
from app.scrapers.db_ops import fuzzy_match_dealer
from app.scrapers.base import _cn_now

logger = logging.getLogger(__name__)


# ========== Spec 名称归一化 ==========

def _normalize_spec_name(name: str) -> str:
    """归一化车型名称用于跨平台匹配"""
    n = re.sub(r'\d{4}款\s*', '', name)  # 去年份
    n = re.sub(r'\s+', '', n)            # 折叠空白
    n = n.replace('版', '款')             # 统一款/版
    return n.strip()


# ========== sync_specs ==========

def sync_specs(db_factory, series_ids: list[int], task_id: int = None) -> dict:
    """跨平台车型匹配，写入 unified car_spec。返回统计 {matched, created, total}
    task_id: 只处理该任务的origin数据（None=全量，兼容旧调用）
    """
    db: Session = db_factory()
    stats = {"matched": 0, "created": 0, "total": 0}
    try:
        for sid in series_ids:
            _sync_specs_for_series(db, sid, stats, task_id=task_id)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[sync_specs] 失败: {e}")
        raise
    finally:
        db.close()
    logger.info(f"[sync_specs] 完成: matched={stats['matched']} created={stats['created']} total={stats['total']}")
    return stats


def _sync_specs_for_series(db: Session, series_id: int, stats: dict, task_id: int = None):
    """处理单个车系的 spec 同步"""
    # 加载 unified 表已有记录
    unified = db.query(CarSpec).filter(CarSpec.series_id == series_id).all()
    unified_by_ah = {s.autohome_spec_id: s for s in unified if s.autohome_spec_id}
    unified_by_dcd = {s.dongchedi_car_id: s for s in unified if s.dongchedi_car_id}
    unified_by_yc = {s.yiche_car_id: s for s in unified if s.yiche_car_id}

    # 预计算 normalized name → unified spec 映射
    norm_map: dict[str, CarSpec] = {}
    for s in unified:
        nn = _normalize_spec_name(s.name)
        if nn:
            norm_map[nn] = s

    # 处理汽车之家 specs
    ah_q = db.query(AhCarSpec).filter(
        AhCarSpec.series_id == series_id, AhCarSpec.is_active == True
    )
    if task_id:
        ah_q = ah_q.filter(AhCarSpec.task_id == task_id)
    ah_specs = ah_q.all()
    for ah in ah_specs:
        stats["total"] += 1
        target = _match_spec(
            ah.ah_spec_id, ah.name, ah.guide_price,
            unified_by_ah, "autohome_spec_id",
            norm_map, unified,
        )
        if target:
            target.autohome_spec_id = ah.ah_spec_id
            if ah.guide_price and not target.guide_price:
                target.guide_price = ah.guide_price
            target.is_active = True
            stats["matched"] += 1
        else:
            new_spec = CarSpec(
                series_id=series_id, name=ah.name,
                guide_price=ah.guide_price,
                autohome_spec_id=ah.ah_spec_id,
                is_active=True,
            )
            db.add(new_spec)
            db.flush()
            unified.append(new_spec)
            unified_by_ah[ah.ah_spec_id] = new_spec
            nn = _normalize_spec_name(ah.name)
            if nn:
                norm_map[nn] = new_spec
            stats["created"] += 1

    # 处理懂车帝 specs
    dcd_q = db.query(DcdCarSpec).filter(
        DcdCarSpec.series_id == series_id, DcdCarSpec.is_active == True
    )
    if task_id:
        dcd_q = dcd_q.filter(DcdCarSpec.task_id == task_id)
    dcd_specs = dcd_q.all()
    for dcd in dcd_specs:
        stats["total"] += 1
        target = _match_spec(
            dcd.dcd_car_id, dcd.name, dcd.guide_price,
            unified_by_dcd, "dongchedi_car_id",
            norm_map, unified,
        )
        if target:
            target.dongchedi_car_id = dcd.dcd_car_id
            if dcd.guide_price and not target.guide_price:
                target.guide_price = dcd.guide_price
            target.is_active = True
            stats["matched"] += 1
        else:
            new_spec = CarSpec(
                series_id=series_id, name=dcd.name,
                guide_price=dcd.guide_price,
                dongchedi_car_id=dcd.dcd_car_id,
                is_active=True,
            )
            db.add(new_spec)
            db.flush()
            unified.append(new_spec)
            unified_by_dcd[dcd.dcd_car_id] = new_spec
            nn = _normalize_spec_name(dcd.name)
            if nn:
                norm_map[nn] = new_spec
            stats["created"] += 1

    # 处理易车网 specs
    yc_q = db.query(YcCarSpec).filter(
        YcCarSpec.series_id == series_id, YcCarSpec.is_active == True
    )
    if task_id:
        yc_q = yc_q.filter(YcCarSpec.task_id == task_id)
    yc_specs = yc_q.all()
    for yc in yc_specs:
        stats["total"] += 1
        target = _match_spec(
            yc.yc_car_id, yc.name, yc.guide_price,
            unified_by_yc, "yiche_car_id",
            norm_map, unified,
        )
        if target:
            target.yiche_car_id = yc.yc_car_id
            if yc.guide_price and not target.guide_price:
                target.guide_price = yc.guide_price
            target.is_active = True
            stats["matched"] += 1
        else:
            new_spec = CarSpec(
                series_id=series_id, name=yc.name,
                guide_price=yc.guide_price,
                yiche_car_id=yc.yc_car_id,
                is_active=True,
            )
            db.add(new_spec)
            db.flush()
            unified.append(new_spec)
            unified_by_yc[yc.yc_car_id] = new_spec
            nn = _normalize_spec_name(yc.name)
            if nn:
                norm_map[nn] = new_spec
            stats["created"] += 1


def _match_spec(
    platform_id, name: str, guide_price: float,
    id_map: dict, id_field: str,
    norm_map: dict, all_unified: list,
) -> CarSpec | None:
    """按优先级匹配 unified spec：① 平台ID → ② normalized_name → ③ guide_price"""
    # ① 已有平台ID
    if platform_id in id_map:
        return id_map[platform_id]

    # ② normalized_name 精确匹配
    nn = _normalize_spec_name(name)
    if nn and nn in norm_map:
        return norm_map[nn]

    # ③ guide_price 差值 ≤ 0.05万（同系列同价格视为同款）
    if guide_price:
        for s in all_unified:
            if s.guide_price and abs(s.guide_price - guide_price) <= 0.05:
                # 额外检查：name 不能完全不同（防误匹配）
                s_nn = _normalize_spec_name(s.name)
                if nn and s_nn and SequenceMatcher(None, nn, s_nn).ratio() > 0.7:
                    return s

    return None


# ========== sync_dealers ==========

def sync_dealers(db_factory, task_id: int = None) -> dict:
    """跨平台经销商匹配同步。
    处理顺序 AH → DCD → YC，未匹配时自动创建 unified dealer 并实时加入索引，
    后续平台可立即模糊匹配到前面创建的 dealer，实现跨平台自动关联。
    返回统计 {matched, fuzzy_matched, created, total}
    """
    from app.scrapers.db_ops import extract_short_name

    db: Session = db_factory()
    stats = {"matched": 0, "fuzzy_matched": 0, "created": 0, "total": 0}
    try:
        # 加载 unified 全量经销商 + 构建索引
        all_dealers = db.query(Dealer).all()
        ah_id_idx = {d.autohome_dealer_id: d for d in all_dealers if d.autohome_dealer_id}
        dcd_id_idx = {d.dongchedi_dealer_id: d for d in all_dealers if d.dongchedi_dealer_id}
        yc_id_idx = {d.yiche_dealer_id: d for d in all_dealers if d.yiche_dealer_id}

        def _create_dealer(name, city, province, dealer_type, platform, platform_id):
            """自动创建 unified dealer 并加入内存索引"""
            new_d = Dealer(
                name=name,
                short_name=extract_short_name(name),
                province=province or "",
                city=city or "",
                dealer_type=dealer_type or "4S店",
                match_status="unmatched",
                is_active=True,
            )
            field_map = {
                "autohome": ("autohome_dealer_id", "autohome_name"),
                "dongchedi": ("dongchedi_dealer_id", "dongchedi_name"),
                "yiche": ("yiche_dealer_id", "yiche_name"),
            }
            id_field, name_field = field_map[platform]
            setattr(new_d, id_field, platform_id)
            setattr(new_d, name_field, name)
            db.add(new_d)
            db.flush()  # 获取 id，让后续 fuzzy_match 能找到
            all_dealers.append(new_d)
            return new_d

        # 处理汽车之家经销商
        ah_q = db.query(AhDealer)
        if task_id:
            ah_q = ah_q.filter(AhDealer.task_id == task_id)
        for ah in ah_q.all():
            stats["total"] += 1
            target = ah_id_idx.get(ah.ah_dealer_id)
            if target:
                target.autohome_name = ah.name
                stats["matched"] += 1
                continue
            target = _fuzzy_find(ah.name, ah.city, all_dealers, "autohome_dealer_id")
            if target:
                target.autohome_dealer_id = ah.ah_dealer_id
                ah_id_idx[ah.ah_dealer_id] = target
                target.autohome_name = ah.name
                _update_match_status(target)
                stats["fuzzy_matched"] += 1
            else:
                new_d = _create_dealer(
                    ah.name, ah.city, ah.province,
                    getattr(ah, "dealer_type", "4S店"),
                    "autohome", ah.ah_dealer_id,
                )
                ah_id_idx[ah.ah_dealer_id] = new_d
                stats["created"] += 1

        # 处理懂车帝经销商
        dcd_q = db.query(DcdDealer)
        if task_id:
            dcd_q = dcd_q.filter(DcdDealer.task_id == task_id)
        for dcd in dcd_q.all():
            stats["total"] += 1
            target = dcd_id_idx.get(dcd.dcd_dealer_id)
            if target:
                target.dongchedi_name = dcd.name
                stats["matched"] += 1
                continue
            target = _fuzzy_find(dcd.name, dcd.city, all_dealers, "dongchedi_dealer_id")
            if target:
                target.dongchedi_dealer_id = dcd.dcd_dealer_id
                dcd_id_idx[dcd.dcd_dealer_id] = target
                target.dongchedi_name = dcd.name
                _update_match_status(target)
                stats["fuzzy_matched"] += 1
            else:
                new_d = _create_dealer(
                    dcd.name, dcd.city, dcd.province,
                    getattr(dcd, "dealer_type", "4S店"),
                    "dongchedi", dcd.dcd_dealer_id,
                )
                dcd_id_idx[dcd.dcd_dealer_id] = new_d
                stats["created"] += 1

        # 处理易车网经销商
        yc_q = db.query(YcDealer)
        if task_id:
            yc_q = yc_q.filter(YcDealer.task_id == task_id)
        for yc in yc_q.all():
            stats["total"] += 1
            target = yc_id_idx.get(yc.yc_dealer_id)
            if target:
                target.yiche_name = yc.name
                stats["matched"] += 1
                continue
            target = _fuzzy_find(yc.name, yc.city, all_dealers, "yiche_dealer_id")
            if target:
                target.yiche_dealer_id = yc.yc_dealer_id
                yc_id_idx[yc.yc_dealer_id] = target
                target.yiche_name = yc.name
                _update_match_status(target)
                stats["fuzzy_matched"] += 1
            else:
                new_d = _create_dealer(
                    yc.name, yc.city, yc.province,
                    getattr(yc, "dealer_type", ""),
                    "yiche", yc.yc_dealer_id,
                )
                yc_id_idx[yc.yc_dealer_id] = new_d
                stats["created"] += 1

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[sync_dealers] 失败: {e}")
        raise
    finally:
        db.close()

    logger.info(
        f"[sync_dealers] 完成: matched={stats['matched']} "
        f"fuzzy={stats['fuzzy_matched']} "
        f"created={stats['created']} total={stats['total']}"
    )
    return stats



def _fuzzy_find(name: str, city: str, all_dealers: list, platform_id_field: str = None) -> Dealer | None:
    """同城市 short_name 模糊匹配（阈值 0.85）
    如果 platform_id_field 指定，跳过已有该平台ID的记录（防止同平台覆盖）
    """
    if not name or not city:
        return None
    # 过滤候选集：如果目标已有该平台ID，不参与模糊匹配
    candidates = all_dealers
    if platform_id_field:
        candidates = [d for d in all_dealers if not getattr(d, platform_id_field, None)]
    if not candidates:
        return None
    dealer_id = fuzzy_match_dealer(name, city, candidates, threshold=0.85)
    if dealer_id:
        for d in candidates:
            if d.id == dealer_id:
                return d
    return None


def _update_match_status(dealer: Dealer):
    """根据已有平台ID数量更新匹配状态（>=2 即 auto_matched）"""
    if dealer.match_status == "manual_matched":
        return  # 手动匹配不被自动逻辑覆盖
    count = sum([
        bool(dealer.autohome_dealer_id),
        bool(dealer.dongchedi_dealer_id),
        bool(dealer.yiche_dealer_id),
    ])
    if count >= 2:
        dealer.match_status = "auto_matched"


# ========== sync_prices ==========

def sync_prices(db_factory, crawl_date: date, task_id: int = None) -> dict:
    """通过 spec/dealer 映射，将平台 price 写入 unified dealer_price。
    task_id: 只处理该任务的origin数据（None=按crawl_date全量，兼容旧调用）
    """
    db: Session = db_factory()
    stats = {"synced": 0, "skipped_spec": 0, "skipped_dealer": 0, "total": 0}
    try:
        # 删除当天全量记录，重新写入（避免映射变更后残留冗余数据）
        db.execute(sa_delete(DealerPrice).where(DealerPrice.crawl_date == crawl_date))
        db.flush()

        # 构建映射表
        spec_ah_map = {s.autohome_spec_id: s for s in db.query(CarSpec).filter(CarSpec.autohome_spec_id.isnot(None)).all()}
        spec_dcd_map = {s.dongchedi_car_id: s for s in db.query(CarSpec).filter(CarSpec.dongchedi_car_id.isnot(None)).all()}
        spec_yc_map = {s.yiche_car_id: s for s in db.query(CarSpec).filter(CarSpec.yiche_car_id.isnot(None)).all()}

        dealer_ah_map = {d.autohome_dealer_id: d for d in db.query(Dealer).filter(Dealer.autohome_dealer_id.isnot(None)).all()}
        dealer_dcd_map = {d.dongchedi_dealer_id: d for d in db.query(Dealer).filter(Dealer.dongchedi_dealer_id.isnot(None)).all()}
        dealer_yc_map = {d.yiche_dealer_id: d for d in db.query(Dealer).filter(Dealer.yiche_dealer_id.isnot(None)).all()}

        # 汽车之家 prices
        ah_pq = db.query(AhPrice)
        if task_id:
            ah_pq = ah_pq.filter(AhPrice.task_id == task_id)
        else:
            ah_pq = ah_pq.filter(AhPrice.crawl_date == crawl_date)
        ah_prices = ah_pq.all()
        for p in ah_prices:
            stats["total"] += 1
            spec = spec_ah_map.get(p.ah_spec_id)
            dealer = dealer_ah_map.get(p.ah_dealer_id)
            if not spec:
                stats["skipped_spec"] += 1
                continue
            if not dealer:
                stats["skipped_dealer"] += 1
                continue
            disc = round(p.guide_price - p.dealer_price, 2) if p.guide_price and p.dealer_price and p.guide_price > p.dealer_price else None
            _upsert_unified_price(db, crawl_date, dealer.id, spec.series_id, spec.id,
                                  "autohome", p.dealer_price, p.guide_price, disc)
            stats["synced"] += 1

        # 懂车帝 prices
        dcd_pq = db.query(DcdPrice)
        if task_id:
            dcd_pq = dcd_pq.filter(DcdPrice.task_id == task_id)
        else:
            dcd_pq = dcd_pq.filter(DcdPrice.crawl_date == crawl_date)
        dcd_prices = dcd_pq.all()
        for p in dcd_prices:
            stats["total"] += 1
            spec = spec_dcd_map.get(p.dcd_car_id)
            dealer = dealer_dcd_map.get(p.dcd_dealer_id)
            if not spec:
                stats["skipped_spec"] += 1
                continue
            if not dealer:
                stats["skipped_dealer"] += 1
                continue
            guide = round(p.price + p.discount, 2) if p.discount else None
            _upsert_unified_price(db, crawl_date, dealer.id, spec.series_id, spec.id,
                                  "dongchedi", p.price, guide, p.discount)
            stats["synced"] += 1

        # 易车网 prices
        yc_pq = db.query(YcPrice)
        if task_id:
            yc_pq = yc_pq.filter(YcPrice.task_id == task_id)
        else:
            yc_pq = yc_pq.filter(YcPrice.crawl_date == crawl_date)
        yc_prices = yc_pq.all()
        for p in yc_prices:
            stats["total"] += 1
            spec = spec_yc_map.get(p.yc_car_id)
            dealer = dealer_yc_map.get(p.yc_dealer_id)
            if not spec:
                stats["skipped_spec"] += 1
                continue
            if not dealer:
                stats["skipped_dealer"] += 1
                continue
            guide = spec.guide_price
            disc = round(guide - p.price, 2) if guide and p.price and guide > p.price else None
            _upsert_unified_price(db, crawl_date, dealer.id, spec.series_id, spec.id,
                                  "yiche", p.price, guide, disc)
            stats["synced"] += 1

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[sync_prices] 失败: {e}")
        raise
    finally:
        db.close()
    logger.info(f"[sync_prices] 完成: synced={stats['synced']} skipped_spec={stats['skipped_spec']} skipped_dealer={stats['skipped_dealer']} total={stats['total']}")
    return stats


def _upsert_unified_price(
    db: Session, crawl_date: date, dealer_id: int,
    series_id: int, spec_id: int,
    source: str, price: float, guide_price: float, discount: float,
):
    effective_spec_id = spec_id if spec_id is not None else 0
    stmt = mysql_insert(DealerPrice).values(
        crawl_date=crawl_date, dealer_id=dealer_id,
        series_id=series_id, spec_id=effective_spec_id,
        source=source, dealer_price=price,
        guide_price=guide_price, discount=discount,
        price_level="dealer",
    )
    stmt = stmt.on_duplicate_key_update(
        dealer_price=stmt.inserted.dealer_price,
        guide_price=stmt.inserted.guide_price,
        discount=stmt.inserted.discount,
    )
    db.execute(stmt)
