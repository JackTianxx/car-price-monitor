import asyncio
import json
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import func, distinct, case, text
from app.database import get_db, SessionLocal
from app.models import (
    CrawlTask, CarSeries, CarSpec, Dealer, DealerPrice, City,
    AhCarSpec, AhDealer, AhPrice, DcdCarSpec, DcdDealer, DcdPrice,
    YcCarSpec, YcDealer, YcPrice, ApiCallLog,
)
from app.orchestrator import run_full
from app.scrapers.base import _breakers, _limiters
from app.scrapers.search import (
    discover_all_platform_ids,
    autohome_search_series,
    dongchedi_search_series,
    yiche_search_series,
)
from app.scheduler import get_schedule_status, toggle_scheduler, update_schedule_time

router = APIRouter(prefix="/api")


# ========== 车系管理 ==========

@router.get("/series")
def list_series(brand_type: str = "", db: Session = Depends(get_db)):
    q = db.query(CarSeries)
    if brand_type:
        q = q.filter(CarSeries.brand_type == brand_type)
    rows = q.order_by(CarSeries.brand_type, CarSeries.brand, CarSeries.name).all()

    # 统计每个车系的车型数
    spec_counts = dict(
        db.query(CarSpec.series_id, func.count(CarSpec.id))
        .group_by(CarSpec.series_id).all()
    )
    # 统计每个车系的报价数（最新日期）
    latest_date = db.query(func.max(DealerPrice.crawl_date)).scalar()
    price_counts = {}
    if latest_date:
        price_counts = dict(
            db.query(DealerPrice.series_id, func.count(DealerPrice.id))
            .filter(DealerPrice.crawl_date == latest_date, DealerPrice.price_level == "dealer")
            .group_by(DealerPrice.series_id).all()
        )

    return [
        {
            "id": s.id, "name": s.name, "brand": s.brand,
            "brand_type": s.brand_type,
            "autohome_id": s.autohome_id,
            "dongchedi_id": s.dongchedi_id,
            "yiche_slug": s.yiche_slug,
            "is_active": s.is_active,
            "spec_count": spec_counts.get(s.id, 0),
            "price_count": price_counts.get(s.id, 0),
        }
        for s in rows
    ]


@router.post("/series")
async def add_series(
    name: str, brand: str, brand_type: str = "competitor",
    autohome_id: int = None, dongchedi_id: int = None, yiche_slug: str = None,
    skip_discovery: bool = False,
    db: Session = Depends(get_db),
):
    exists = db.query(CarSeries).filter(CarSeries.name == name).first()
    if exists:
        return {"error": f"车系「{name}」已存在", "id": exists.id}
    s = CarSeries(name=name, brand=brand, brand_type=brand_type)
    db.add(s)
    db.commit()
    db.refresh(s)

    discovered = {}
    if skip_discovery:
        # 使用前端预检索到的ID直接保存
        if autohome_id:
            s.autohome_id = autohome_id
            discovered["autohome_id"] = autohome_id
        if dongchedi_id:
            s.dongchedi_id = dongchedi_id
            discovered["dongchedi_id"] = dongchedi_id
        if yiche_slug:
            s.yiche_slug = yiche_slug
            discovered["yiche_slug"] = yiche_slug
        if discovered:
            db.commit()
    else:
        # 自动发现三平台ID
        import httpx
        try:
            async with httpx.AsyncClient() as client:
                ah_id = await autohome_search_series(client, name)
                if ah_id:
                    s.autohome_id = ah_id
                    discovered["autohome_id"] = ah_id
                dcd_id = await dongchedi_search_series(client, name)
                if dcd_id:
                    s.dongchedi_id = dcd_id
                    discovered["dongchedi_id"] = dcd_id
                yc = await yiche_search_series(client, name)
                if yc:
                    s.yiche_slug = str(yc["id"])
                    discovered["yiche_slug"] = str(yc["id"])
            if discovered:
                db.commit()
        except Exception:
            pass

    # 自动触发采集任务
    auto_task = CrawlTask(
        series_name=s.name,
        series_id=s.id,
        source="autohome,dongchedi,yiche",
        scope="single",
        task_type="full",
        status="pending",
    )
    db.add(auto_task)
    db.commit()
    db.refresh(auto_task)
    asyncio.create_task(run_full(auto_task.id, SessionLocal, ["autohome", "dongchedi", "yiche"]))

    return {"id": s.id, "message": f"已添加「{name}」", "discovered": discovered, "task_id": auto_task.id}


@router.put("/series/{series_id}")
def update_series(
    series_id: int,
    name: str = None, brand: str = None, brand_type: str = None,
    autohome_id: int = None, dongchedi_id: int = None,
    yiche_slug: str = None, is_active: bool = None,
    db: Session = Depends(get_db),
):
    s = db.query(CarSeries).get(series_id)
    if not s:
        return {"error": "车系不存在"}
    if name is not None:
        s.name = name
    if brand is not None:
        s.brand = brand
    if brand_type is not None:
        s.brand_type = brand_type
    if autohome_id is not None:
        s.autohome_id = autohome_id
    if dongchedi_id is not None:
        s.dongchedi_id = dongchedi_id
    if yiche_slug is not None:
        s.yiche_slug = yiche_slug
    if is_active is not None:
        s.is_active = is_active
    db.commit()
    return {"message": "更新成功"}


@router.delete("/series/{series_id}")
def delete_series(series_id: int, db: Session = Depends(get_db)):
    s = db.query(CarSeries).get(series_id)
    if not s:
        return {"error": "车系不存在"}
    db.delete(s)
    db.commit()
    return {"message": f"已删除「{s.name}」"}


@router.post("/series/auto-discover")
async def auto_discover_platform_ids(force: bool = False, db: Session = Depends(get_db)):
    """手动触发：自动发现并校正三平台车系ID（force=true时强制刷新全部）"""
    result = await discover_all_platform_ids(db, force=force)
    fixed_summary = []
    for r in result.get("fixed", []):
        item = {"name": r["name"], "changes": {}}
        for field, (old, new) in r["changes"].items():
            item["changes"][field] = f"{old}→{new}"
        fixed_summary.append(item)
    return {
        "message": f"共{result['total_series']}个车系，{'强制' if force else ''}发现并校正{len(fixed_summary)}个",
        "fixed": fixed_summary,
    }


# ========== 车型管理 ==========

@router.get("/specs")
def list_specs(series_id: int = 0, db: Session = Depends(get_db)):
    q = db.query(CarSpec)
    if series_id:
        q = q.filter(CarSpec.series_id == series_id)
    rows = q.order_by(CarSpec.series_id, CarSpec.name).all()
    return [
        {
            "id": sp.id, "series_id": sp.series_id,
            "name": sp.name, "guide_price": sp.guide_price,
            "autohome_spec_id": sp.autohome_spec_id,
            "dongchedi_car_id": sp.dongchedi_car_id,
            "yiche_car_id": sp.yiche_car_id,
            "is_active": sp.is_active,
        }
        for sp in rows
    ]


@router.put("/specs/{spec_id}")
def update_spec(
    spec_id: int,
    name: str = None, guide_price: float = None,
    autohome_spec_id: int = None, dongchedi_car_id: int = None,
    yiche_car_id: int = None, is_active: bool = None,
    db: Session = Depends(get_db),
):
    sp = db.query(CarSpec).get(spec_id)
    if not sp:
        return {"error": "车型不存在"}
    if name is not None:
        sp.name = name
    if guide_price is not None:
        sp.guide_price = guide_price
    if autohome_spec_id is not None:
        sp.autohome_spec_id = autohome_spec_id
    if dongchedi_car_id is not None:
        sp.dongchedi_car_id = dongchedi_car_id
    if yiche_car_id is not None:
        sp.yiche_car_id = yiche_car_id
    if is_active is not None:
        sp.is_active = is_active
    db.commit()
    return {"message": "更新成功"}


# ========== 城市管理 ==========

@router.get("/cities")
def list_cities(
    province: str = "",
    is_active: bool = None,
    db: Session = Depends(get_db),
):
    q = db.query(City)
    if province:
        q = q.filter(City.province == province)
    if is_active is not None:
        q = q.filter(City.is_active == is_active)
    rows = q.order_by(City.province, City.name).all()
    return [
        {
            "id": c.id, "name": c.name, "province": c.province,
            "region_id": c.region_id,
            "province_id": c.province_id,
            "yiche_city_id": c.yiche_city_id,
            "is_active": c.is_active,
        }
        for c in rows
    ]


@router.put("/cities/{city_id}")
def update_city(
    city_id: int,
    is_active: bool = None,
    db: Session = Depends(get_db),
):
    c = db.query(City).get(city_id)
    if not c:
        return {"error": "城市不存在"}
    if is_active is not None:
        c.is_active = is_active
    db.commit()
    return {"message": "更新成功"}


# ========== 经销商管理 ==========

@router.get("/dealers/stats")
def dealer_stats(db: Session = Depends(get_db)):
    """经销商统计概览"""
    total = db.query(func.count(Dealer.id)).filter(Dealer.is_active == True).scalar() or 0
    unmatched = db.query(func.count(Dealer.id)).filter(
        Dealer.is_active == True, Dealer.match_status == "unmatched"
    ).scalar() or 0
    auto_matched = db.query(func.count(Dealer.id)).filter(
        Dealer.is_active == True, Dealer.match_status == "auto_matched"
    ).scalar() or 0
    manual_matched = db.query(func.count(Dealer.id)).filter(
        Dealer.is_active == True, Dealer.match_status == "manual_matched"
    ).scalar() or 0
    # 平台覆盖
    has_autohome = db.query(func.count(Dealer.id)).filter(
        Dealer.is_active == True, Dealer.autohome_dealer_id.isnot(None)
    ).scalar() or 0
    has_dongchedi = db.query(func.count(Dealer.id)).filter(
        Dealer.is_active == True, Dealer.dongchedi_dealer_id.isnot(None)
    ).scalar() or 0
    has_yiche = db.query(func.count(Dealer.id)).filter(
        Dealer.is_active == True, Dealer.yiche_dealer_id.isnot(None)
    ).scalar() or 0
    return {
        "total": total,
        "unmatched": unmatched,
        "auto_matched": auto_matched,
        "manual_matched": manual_matched,
        "has_autohome": has_autohome,
        "has_dongchedi": has_dongchedi,
        "has_yiche": has_yiche,
    }


@router.get("/dealers")
def list_dealers(
    city: str = "", province: str = "",
    match_status: str = "", search: str = "",
    platform: str = "",
    page: int = 1, size: int = 20,
    db: Session = Depends(get_db),
):
    q = db.query(Dealer).filter(Dealer.is_active == True)
    if city:
        q = q.filter(Dealer.city == city)
    if province:
        q = q.filter(Dealer.province == province)
    if match_status:
        q = q.filter(Dealer.match_status == match_status)
    if search:
        q = q.filter(Dealer.name.like(f"%{search}%"))
    if platform:
        platform_col = {
            "autohome": Dealer.autohome_dealer_id,
            "dongchedi": Dealer.dongchedi_dealer_id,
            "yiche": Dealer.yiche_dealer_id,
        }.get(platform)
        if platform_col is not None:
            q = q.filter(platform_col.isnot(None))

    total = q.count()
    rows = q.order_by(Dealer.province, Dealer.city, Dealer.name)\
        .offset((page - 1) * size).limit(size).all()

    return {
        "total": total,
        "page": page,
        "size": size,
        "data": [
            {
                "id": d.id, "name": d.name, "short_name": d.short_name,
                "province": d.province, "city": d.city,
                "dealer_type": d.dealer_type,
                "autohome_dealer_id": d.autohome_dealer_id,
                "autohome_name": d.autohome_name,
                "dongchedi_dealer_id": d.dongchedi_dealer_id,
                "dongchedi_name": d.dongchedi_name,
                "yiche_dealer_id": d.yiche_dealer_id,
                "yiche_name": d.yiche_name,
                "match_status": d.match_status,
                "platform_count": sum([
                    1 if d.autohome_dealer_id else 0,
                    1 if d.dongchedi_dealer_id else 0,
                    1 if d.yiche_dealer_id else 0,
                ]),
            }
            for d in rows
        ],
    }


@router.get("/dealers/{dealer_id}/detail")
def dealer_detail(dealer_id: int, db: Session = Depends(get_db)):
    """经销商详情：基本信息 + 三平台映射详情（名称、地址等）"""
    d = db.query(Dealer).get(dealer_id)
    if not d:
        return {"error": "经销商不存在"}

    result = {
        "id": d.id, "name": d.name, "short_name": d.short_name,
        "province": d.province, "city": d.city,
        "dealer_type": d.dealer_type,
        "match_status": d.match_status,
        "autohome_dealer_id": d.autohome_dealer_id,
        "autohome_name": d.autohome_name,
        "dongchedi_dealer_id": d.dongchedi_dealer_id,
        "dongchedi_name": d.dongchedi_name,
        "yiche_dealer_id": d.yiche_dealer_id,
        "yiche_name": d.yiche_name,
        "platforms": {},
    }

    # 从 origin 表查各平台详情（取 updated_at 最新的一条）
    if d.autohome_dealer_id:
        ah = db.query(AhDealer).filter(
            AhDealer.ah_dealer_id == d.autohome_dealer_id
        ).order_by(AhDealer.updated_at.desc()).first()
        if ah:
            result["platforms"]["autohome"] = {
                "platform_id": ah.ah_dealer_id,
                "name": ah.name,
                "short_name": ah.short_name,
                "address": ah.address,
                "city": ah.city,
                "province": ah.province,
            }

    if d.dongchedi_dealer_id:
        dcd = db.query(DcdDealer).filter(
            DcdDealer.dcd_dealer_id == d.dongchedi_dealer_id
        ).order_by(DcdDealer.updated_at.desc()).first()
        if dcd:
            result["platforms"]["dongchedi"] = {
                "platform_id": dcd.dcd_dealer_id,
                "name": dcd.name,
                "short_name": dcd.short_name,
                "address": dcd.address,
                "city": dcd.city,
                "province": dcd.province,
            }

    if d.yiche_dealer_id:
        yc = db.query(YcDealer).filter(
            YcDealer.yc_dealer_id == d.yiche_dealer_id
        ).order_by(YcDealer.updated_at.desc()).first()
        if yc:
            result["platforms"]["yiche"] = {
                "platform_id": yc.yc_dealer_id,
                "name": yc.name,
                "short_name": yc.short_name,
                "address": None,  # 易车无地址字段
                "city": yc.city,
                "province": yc.province,
            }

    return result


@router.post("/dealers/merge")
def merge_dealers(source_id: int, target_id: int, db: Session = Depends(get_db)):
    """手动合并两个经销商"""
    source = db.query(Dealer).get(source_id)
    target = db.query(Dealer).get(target_id)
    if not source or not target:
        return {"error": "经销商不存在"}
    # 合并平台ID
    if source.autohome_dealer_id and not target.autohome_dealer_id:
        target.autohome_dealer_id = source.autohome_dealer_id
        target.autohome_name = source.autohome_name
    if source.dongchedi_dealer_id and not target.dongchedi_dealer_id:
        target.dongchedi_dealer_id = source.dongchedi_dealer_id
        target.dongchedi_name = source.dongchedi_name
    if source.yiche_dealer_id and not target.yiche_dealer_id:
        target.yiche_dealer_id = source.yiche_dealer_id
        target.yiche_name = source.yiche_name
    target.match_status = "manual_matched"
    # 迁移报价数据
    db.query(DealerPrice).filter(DealerPrice.dealer_id == source.id)\
        .update({"dealer_id": target.id})
    source.is_active = False
    db.commit()
    return {"message": f"已将「{source.name}」合并到「{target.name}」"}


@router.post("/dealers/unmatch/{dealer_id}")
def unmatch_dealer(dealer_id: int, db: Session = Depends(get_db)):
    """取消经销商匹配"""
    d = db.query(Dealer).get(dealer_id)
    if not d:
        return {"error": "经销商不存在"}
    d.match_status = "unmatched"
    db.commit()
    return {"message": "已取消匹配"}


# ========== 经销商匹配工作台 ==========

@router.get("/dealers/workbench")
def dealer_workbench(city: str, db: Session = Depends(get_db)):
    """经销商匹配工作台：按城市展示三平台 origin 经销商 + 统一经销商"""
    # 已映射的平台ID集合
    dealers = db.query(Dealer).filter(Dealer.city == city).all()
    ah_mapped = {d.autohome_dealer_id for d in dealers if d.autohome_dealer_id}
    dcd_mapped = {d.dongchedi_dealer_id for d in dealers if d.dongchedi_dealer_id}
    yc_mapped = {d.yiche_dealer_id for d in dealers if d.yiche_dealer_id}

    def _origin_list(model, id_field, platform, mapped_set):
        from app.scrapers.db_ops import fuzzy_match_dealer, extract_short_name
        from difflib import SequenceMatcher

        subq = db.query(func.max(model.id)).filter(
            model.city == city
        ).group_by(getattr(model, id_field)).subquery()
        rows = db.query(model).filter(model.id.in_(subq)).all()
        result = []
        for r in rows:
            pid = str(getattr(r, id_field))
            is_mapped = getattr(r, id_field) in mapped_set
            item = {
                "platform_dealer_id": pid,
                "name": r.name,
                "short_name": getattr(r, "short_name", ""),
                "address": getattr(r, "address", None),
                "is_mapped": is_mapped,
                "unified_dealer_id": next(
                    (d.id for d in dealers if getattr(d, f"{platform}_dealer_id") == getattr(r, id_field)),
                    None
                ),
            }
            # 未匹配的 origin dealer 计算推荐
            if not is_mapped:
                matched_id = fuzzy_match_dealer(r.name, city, dealers, threshold=0.85)
                if matched_id:
                    matched_d = next((d for d in dealers if d.id == matched_id), None)
                    if matched_d:
                        new_short = extract_short_name(r.name)
                        old_short = matched_d.short_name or extract_short_name(matched_d.name)
                        sim = round(SequenceMatcher(None, new_short, old_short).ratio(), 2)
                        item["recommended_dealer_id"] = matched_d.id
                        item["recommended_dealer_name"] = matched_d.name
                        item["similarity"] = sim
            result.append(item)
        return result

    origin_ah = _origin_list(AhDealer, "ah_dealer_id", "autohome", ah_mapped)
    origin_dcd = _origin_list(DcdDealer, "dcd_dealer_id", "dongchedi", dcd_mapped)
    origin_yc = _origin_list(YcDealer, "yc_dealer_id", "yiche", yc_mapped)

    unified = [{
        "id": d.id, "name": d.name, "short_name": d.short_name,
        "autohome_dealer_id": d.autohome_dealer_id, "autohome_name": d.autohome_name,
        "dongchedi_dealer_id": d.dongchedi_dealer_id, "dongchedi_name": d.dongchedi_name,
        "yiche_dealer_id": d.yiche_dealer_id, "yiche_name": d.yiche_name,
        "match_status": d.match_status,
    } for d in dealers]

    return {
        "city": city,
        "unified_dealers": unified,
        "origin_ah": origin_ah,
        "origin_dcd": origin_dcd,
        "origin_yc": origin_yc,
    }


@router.post("/dealers/link")
def link_dealer(dealer_id: int, platform: str, platform_dealer_id: str,
                db: Session = Depends(get_db)):
    """将 origin 经销商关联到统一 dealer"""
    dealer = db.query(Dealer).get(dealer_id)
    if not dealer:
        return {"error": "经销商不存在"}

    field_map = {
        "autohome": ("autohome_dealer_id", "autohome_name"),
        "dongchedi": ("dongchedi_dealer_id", "dongchedi_name"),
        "yiche": ("yiche_dealer_id", "yiche_name"),
    }
    if platform not in field_map:
        return {"error": f"不支持的平台: {platform}"}

    id_field, name_field = field_map[platform]
    origin_name = _get_origin_dealer_name(db, platform, platform_dealer_id)

    setattr(dealer, id_field, platform_dealer_id if platform != "autohome" else int(platform_dealer_id))
    setattr(dealer, name_field, origin_name)
    dealer.match_status = "manual_matched"
    db.commit()
    return {"ok": True}


@router.post("/dealers/create-and-link")
def create_and_link_dealer(
    platform: str, platform_dealer_id: str, city: str,
    db: Session = Depends(get_db),
):
    """从 origin 数据创建统一 dealer 并关联"""
    from app.scrapers.db_ops import extract_short_name

    origin = _get_origin_dealer_info(db, platform, platform_dealer_id)
    if not origin:
        return {"error": "未找到 origin 经销商"}

    new_dealer = Dealer(
        name=origin["name"],
        short_name=origin.get("short_name") or extract_short_name(origin["name"]),
        province=origin.get("province", ""),
        city=city,
        dealer_type=origin.get("dealer_type", "4S店"),
        match_status="manual_matched",
    )
    field_map = {
        "autohome": ("autohome_dealer_id", "autohome_name"),
        "dongchedi": ("dongchedi_dealer_id", "dongchedi_name"),
        "yiche": ("yiche_dealer_id", "yiche_name"),
    }
    id_field, name_field = field_map[platform]
    setattr(new_dealer, id_field, platform_dealer_id if platform != "autohome" else int(platform_dealer_id))
    setattr(new_dealer, name_field, origin["name"])
    db.add(new_dealer)
    db.commit()
    return {"ok": True, "dealer_id": new_dealer.id}



@router.post("/dealers/unlink")
def unlink_dealer(dealer_id: int, platform: str, db: Session = Depends(get_db)):
    """解绑统一经销商的某平台映射"""
    dealer = db.query(Dealer).get(dealer_id)
    if not dealer:
        return {"error": "经销商不存在"}

    field_map = {
        "autohome": ("autohome_dealer_id", "autohome_name"),
        "dongchedi": ("dongchedi_dealer_id", "dongchedi_name"),
        "yiche": ("yiche_dealer_id", "yiche_name"),
    }
    if platform not in field_map:
        return {"error": f"不支持的平台: {platform}"}

    id_field, name_field = field_map[platform]
    setattr(dealer, id_field, None)
    setattr(dealer, name_field, None)

    # 空壳处理：三个平台 ID 全空则删除
    if not dealer.autohome_dealer_id and not dealer.dongchedi_dealer_id and not dealer.yiche_dealer_id:
        db.delete(dealer)
        db.commit()
        return {"ok": True, "deleted": True}

    db.commit()
    return {"ok": True, "deleted": False}


@router.get("/dealers/workbench/progress")
def workbench_progress(db: Session = Depends(get_db)):
    """匹配工作台进度：按城市统计待处理 origin dealer 数量"""
    all_dealers = db.query(Dealer).all()
    ah_mapped = {d.autohome_dealer_id for d in all_dealers if d.autohome_dealer_id}
    dcd_mapped = {d.dongchedi_dealer_id for d in all_dealers if d.dongchedi_dealer_id}
    yc_mapped = {d.yiche_dealer_id for d in all_dealers if d.yiche_dealer_id}

    city_pending = {}

    def _count_pending(model, id_field, mapped_set):
        pids_by_city = db.query(model.city, getattr(model, id_field)).filter(
            model.city.isnot(None)
        ).distinct().all()
        for city_name, pid in pids_by_city:
            if not city_name or pid is None:
                continue
            if city_name not in city_pending:
                city_pending[city_name] = 0
            if pid not in mapped_set:
                city_pending[city_name] += 1

    _count_pending(AhDealer, "ah_dealer_id", ah_mapped)
    _count_pending(DcdDealer, "dcd_dealer_id", dcd_mapped)
    _count_pending(YcDealer, "yc_dealer_id", yc_mapped)

    result = [{"city": city, "pending": count} for city, count in city_pending.items()]
    result.sort(key=lambda x: (-x["pending"], x["city"]))
    return result


def _get_origin_dealer_name(db, platform, platform_dealer_id):
    model_map = {
        "autohome": (AhDealer, "ah_dealer_id"),
        "dongchedi": (DcdDealer, "dcd_dealer_id"),
        "yiche": (YcDealer, "yc_dealer_id"),
    }
    model, field = model_map[platform]
    row = db.query(model).filter(
        getattr(model, field) == platform_dealer_id
    ).order_by(model.updated_at.desc()).first()
    return row.name if row else ""


def _get_origin_dealer_info(db, platform, platform_dealer_id):
    model_map = {
        "autohome": (AhDealer, "ah_dealer_id"),
        "dongchedi": (DcdDealer, "dcd_dealer_id"),
        "yiche": (YcDealer, "yc_dealer_id"),
    }
    model, field = model_map[platform]
    row = db.query(model).filter(
        getattr(model, field) == platform_dealer_id
    ).order_by(model.updated_at.desc()).first()
    if not row:
        return None
    return {
        "name": row.name,
        "short_name": getattr(row, "short_name", ""),
        "province": getattr(row, "province", ""),
        "city": getattr(row, "city", ""),
        "dealer_type": getattr(row, "dealer_type", ""),
        "address": getattr(row, "address", ""),
    }


# ========== 采集任务 ==========

@router.post("/crawl/start")
async def start_crawl(
    series_name: str,
    sources: str = "autohome,dongchedi,yiche",
    scope: str = "single",
    db: Session = Depends(get_db),
):
    """启动采集任务（specs → sync_specs → prices → sync_dealers → sync_prices）"""
    source_list = [s.strip() for s in sources.split(",") if s.strip()]
    series_id = None
    if scope == "single" and series_name != "全量":
        series = db.query(CarSeries).filter(CarSeries.name == series_name).first()
        if series:
            series_id = series.id

    task = CrawlTask(
        series_name=series_name,
        series_id=series_id,
        source=",".join(source_list),
        scope=scope,
        task_type="full",
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    asyncio.create_task(run_full(task.id, SessionLocal, source_list))
    return {"task_id": task.id, "message": f"已启动「{series_name}」采集任务 (sources={','.join(source_list)})"}


@router.get("/crawl/status/{task_id}")
def crawl_status(task_id: int, db: Session = Depends(get_db)):
    task = db.query(CrawlTask).get(task_id)
    if not task:
        return {"error": "任务不存在"}
    progress = None
    if task.progress_detail:
        try:
            progress = json.loads(task.progress_detail)
        except Exception:
            pass
    return {
        "id": task.id,
        "series_name": task.series_name,
        "source": task.source,
        "scope": task.scope,
        "phase": task.phase,
        "task_type": getattr(task, "task_type", "collect"),
        "status": task.status,
        "total": task.total,
        "message": task.message,
        "progress": progress,
        "created_at": str(task.created_at) if task.created_at else None,
        "finished_at": str(task.finished_at) if task.finished_at else None,
    }


@router.get("/crawl/latest")
def crawl_latest(db: Session = Depends(get_db)):
    """获取最新的采集任务状态（前端轮询用）"""
    task = db.query(CrawlTask).order_by(CrawlTask.id.desc()).first()
    if not task:
        return {"id": None, "status": "none"}
    progress = None
    if task.progress_detail:
        try:
            progress = json.loads(task.progress_detail)
        except Exception:
            pass
    return {
        "id": task.id,
        "series_name": task.series_name,
        "source": task.source,
        "scope": task.scope,
        "phase": task.phase,
        "task_type": getattr(task, "task_type", "collect"),
        "status": task.status,
        "total": task.total,
        "message": task.message,
        "progress": progress,
        "created_at": str(task.created_at) if task.created_at else None,
        "finished_at": str(task.finished_at) if task.finished_at else None,
    }


@router.get("/crawl/history")
def crawl_history(db: Session = Depends(get_db)):
    tasks = db.query(CrawlTask).order_by(CrawlTask.id.desc()).limit(50).all()
    result = []
    for t in tasks:
        progress = None
        if t.progress_detail:
            try:
                progress = json.loads(t.progress_detail)
            except Exception:
                pass
        result.append({
            "id": t.id,
            "series_name": t.series_name,
            "source": t.source,
            "scope": t.scope,
            "phase": t.phase,
            "task_type": getattr(t, "task_type", "collect"),
            "status": t.status,
            "total": t.total,
            "message": t.message,
            "progress": progress,
            "created_at": str(t.created_at) if t.created_at else None,
            "finished_at": str(t.finished_at) if t.finished_at else None,
        })
    return result


@router.get("/crawl/detail/{task_id}")
def crawl_detail(task_id: int, db: Session = Depends(get_db)):
    """任务详情：基本信息 + API调用日志 + 按平台汇总"""
    task = db.query(CrawlTask).get(task_id)
    if not task:
        return {"error": "任务不存在"}
    progress = None
    if task.progress_detail:
        try:
            progress = json.loads(task.progress_detail)
        except Exception:
            pass

    # API 调用日志
    logs = db.query(ApiCallLog).filter(ApiCallLog.task_id == task_id)\
        .order_by(ApiCallLog.created_at.desc()).limit(200).all()
    api_logs = []
    for log in logs:
        api_logs.append({
            "platform": log.platform,
            "api_name": log.api_name,
            "series_id": log.series_id,
            "success": log.success,
            "error_type": log.error_type,
            "error_msg": log.error_msg,
            "http_status": log.http_status,
            "duration_ms": log.duration_ms,
            "created_at": str(log.created_at) if log.created_at else None,
        })

    # 按平台汇总 API 调用
    platform_summary = {}
    for log in logs:
        p = log.platform
        if p not in platform_summary:
            platform_summary[p] = {"total": 0, "success": 0, "failed": 0, "avg_ms": 0, "total_ms": 0}
        platform_summary[p]["total"] += 1
        if log.success:
            platform_summary[p]["success"] += 1
        else:
            platform_summary[p]["failed"] += 1
        if log.duration_ms:
            platform_summary[p]["total_ms"] += log.duration_ms
    for p, s in platform_summary.items():
        s["avg_ms"] = round(s["total_ms"] / s["total"]) if s["total"] else 0
        del s["total_ms"]

    # 错误分类统计
    error_types = {}
    for log in logs:
        if not log.success and log.error_type:
            error_types[log.error_type] = error_types.get(log.error_type, 0) + 1

    return {
        "id": task.id,
        "series_name": task.series_name,
        "source": task.source,
        "scope": task.scope,
        "phase": task.phase,
        "task_type": getattr(task, "task_type", "collect"),
        "status": task.status,
        "total": task.total,
        "message": task.message,
        "progress": progress,
        "created_at": str(task.created_at) if task.created_at else None,
        "finished_at": str(task.finished_at) if task.finished_at else None,
        "platform_summary": platform_summary,
        "error_types": error_types,
        "api_logs": api_logs,
    }


@router.get("/crawl/breakers")
def crawl_breakers():
    """查看各平台熔断器和限速器状态"""
    breakers = {name: b.stats() for name, b in _breakers.items()}
    limiters = {
        name: {
            "name": l.name,
            "current_interval": round(l.current_interval, 2),
            "base_interval": l.base_interval,
            "max_interval": l.max_interval,
        }
        for name, l in _limiters.items()
    }
    return {"breakers": breakers, "limiters": limiters}


@router.get("/crawl/anomaly")
def crawl_anomaly(db: Session = Depends(get_db)):
    """数据量异常检测：对比最近两次全量采集的每平台报价数，跌幅>30%标记为异常"""
    tasks = db.query(CrawlTask).filter(
        CrawlTask.scope == "all",
        CrawlTask.status == "done",
        CrawlTask.phase.in_(["all", "prices"]),
    ).order_by(CrawlTask.id.desc()).limit(2).all()

    if len(tasks) < 2:
        return {"has_anomaly": False, "message": "历史数据不足，无法对比", "details": []}

    latest, prev = tasks[0], tasks[1]

    def get_source_counts(task_id):
        rows = db.query(DealerPrice.source, func.count(DealerPrice.id)).filter(
            DealerPrice.price_level == "dealer",
        ).join(CrawlTask, CrawlTask.id == task_id).group_by(DealerPrice.source).all()
        # 按 crawl_date 取当天数据
        crawl_date = db.query(func.max(DealerPrice.crawl_date)).scalar()
        if not crawl_date:
            return {}
        rows = db.query(DealerPrice.source, func.count(DealerPrice.id)).filter(
            DealerPrice.price_level == "dealer",
            DealerPrice.crawl_date == crawl_date,
        ).group_by(DealerPrice.source).all()
        return {source: cnt for source, cnt in rows}

    latest_date = db.query(func.max(DealerPrice.crawl_date)).scalar()
    prev_date = db.query(func.min(DealerPrice.crawl_date)).scalar()

    # 取最近两天的数据对比
    dates = db.query(DealerPrice.crawl_date).filter(
        DealerPrice.price_level == "dealer"
    ).distinct().order_by(DealerPrice.crawl_date.desc()).limit(2).all()
    dates = [d[0] for d in dates]

    if len(dates) < 2:
        return {"has_anomaly": False, "message": "只有一天数据，无法对比", "details": []}

    today_date, yesterday_date = dates[0], dates[1]

    today_counts = dict(db.query(DealerPrice.source, func.count(DealerPrice.id)).filter(
        DealerPrice.price_level == "dealer", DealerPrice.crawl_date == today_date,
    ).group_by(DealerPrice.source).all())

    yesterday_counts = dict(db.query(DealerPrice.source, func.count(DealerPrice.id)).filter(
        DealerPrice.price_level == "dealer", DealerPrice.crawl_date == yesterday_date,
    ).group_by(DealerPrice.source).all())

    details = []
    has_anomaly = False
    for source in ["autohome", "dongchedi", "yiche"]:
        today_cnt = today_counts.get(source, 0)
        yest_cnt = yesterday_counts.get(source, 0)
        if yest_cnt == 0:
            drop_pct = 0
        else:
            drop_pct = round((yest_cnt - today_cnt) / yest_cnt * 100, 1)
        is_anomaly = drop_pct > 30
        if is_anomaly:
            has_anomaly = True
        details.append({
            "source": source,
            "today": today_cnt,
            "yesterday": yest_cnt,
            "drop_pct": drop_pct,
            "is_anomaly": is_anomaly,
        })

    return {
        "has_anomaly": has_anomaly,
        "today_date": str(today_date),
        "yesterday_date": str(yesterday_date),
        "details": details,
    }


# ========== 报价查询（新表 dealer_price） ==========

@router.get("/prices")
def get_prices(
    series_name: str = "",
    city: str = "",
    province: str = "",
    source: str = "",
    crawl_date: str = "",
    price_level: str = "",
    dealer_search: str = "",
    page: int = 1,
    size: int = 20,
    db: Session = Depends(get_db),
):
    """查询报价数据（从 dealer_price + dealer + car_series + car_spec JOIN 查询）"""
    q = db.query(DealerPrice, Dealer, CarSeries, CarSpec)\
        .join(Dealer, DealerPrice.dealer_id == Dealer.id)\
        .join(CarSeries, DealerPrice.series_id == CarSeries.id)\
        .outerjoin(CarSpec, DealerPrice.spec_id == CarSpec.id)

    if series_name:
        q = q.filter(CarSeries.name.like(f"%{series_name}%"))
    if city:
        q = q.filter(Dealer.city == city)
    if province:
        q = q.filter(Dealer.province == province)
    if source:
        q = q.filter(DealerPrice.source == source)
    if crawl_date:
        q = q.filter(DealerPrice.crawl_date == crawl_date)
    if price_level:
        q = q.filter(DealerPrice.price_level == price_level)
    if dealer_search:
        q = q.filter(Dealer.name.like(f"%{dealer_search}%"))

    total = q.count()
    rows = q.order_by(DealerPrice.crawl_date.desc(), DealerPrice.source, Dealer.name)\
        .offset((page - 1) * size).limit(size).all()

    return {
        "total": total,
        "page": page,
        "size": size,
        "data": [
            {
                "id": dp.id,
                "crawl_date": str(dp.crawl_date),
                "dealer_name": dealer.name,
                "dealer_city": dealer.city,
                "dealer_province": dealer.province,
                "series_name": series.name,
                "spec_name": spec.name if spec else None,
                "dealer_price": dp.dealer_price,
                "guide_price": dp.guide_price,
                "discount": dp.discount,
                "source": dp.source,
                "price_level": dp.price_level,
            }
            for dp, dealer, series, spec in rows
        ],
    }


# ========== 统计 ==========

@router.get("/stats/overview")
def stats_overview(db: Session = Depends(get_db)):
    """数据概览统计"""
    dealer_filter = DealerPrice.price_level == "dealer"
    total_records = db.query(func.count(DealerPrice.id)).filter(dealer_filter).scalar() or 0
    total_series = db.query(func.count(distinct(DealerPrice.series_id))).filter(dealer_filter).scalar() or 0
    total_dealers = db.query(func.count(distinct(DealerPrice.dealer_id))).filter(dealer_filter).scalar() or 0

    # 城市数 - 从 city 表统计
    total_cities = db.query(func.count(City.id)).filter(City.is_active == True).scalar() or 0
    latest_date = db.query(func.max(DealerPrice.crawl_date)).scalar()

    # 按来源统计
    source_stats = db.query(
        DealerPrice.source, func.count(DealerPrice.id)
    ).filter(dealer_filter).group_by(DealerPrice.source).all()
    source_map = {s: c for s, c in source_stats}

    ref_count = db.query(func.count(DealerPrice.id)).filter(DealerPrice.price_level == "reference").scalar() or 0

    # 经销商统计
    total_dealer_count = db.query(func.count(Dealer.id)).filter(Dealer.is_active == True).scalar() or 0
    matched_count = db.query(func.count(Dealer.id)).filter(
        Dealer.is_active == True, Dealer.match_status != "unmatched"
    ).scalar() or 0
    match_rate = round(matched_count / total_dealer_count * 100, 1) if total_dealer_count > 0 else 0

    # 车型数
    total_specs = db.query(func.count(CarSpec.id)).scalar() or 0

    return {
        "total_records": total_records,
        "total_series": total_series,
        "total_dealers": total_dealer_count,
        "total_specs": total_specs,
        "total_cities": total_cities,
        "matched_dealers": matched_count,
        "match_rate": match_rate,
        "latest_date": str(latest_date) if latest_date else "暂无数据",
        "source_stats": source_map,
        "ref_count": ref_count,
    }


@router.get("/origin/stats")
def origin_stats(task_id: int = None, db: Session = Depends(get_db)):
    """原始数据层统计：每个平台的 spec/dealer/price 数量
    task_id: 指定任务ID，为空时取最新完成的任务
    """
    # 确定 task_id
    if not task_id:
        latest = db.query(CrawlTask.id).filter(CrawlTask.status == "done")\
            .order_by(CrawlTask.id.desc()).first()
        task_id = latest[0] if latest else None

    def _count(model, extra_filter=None):
        q = db.query(func.count(model.id))
        if task_id:
            q = q.filter(model.task_id == task_id)
        if extra_filter is not None:
            q = q.filter(extra_filter)
        return q.scalar() or 0

    platforms = {
        "autohome": {
            "spec": _count(AhCarSpec, AhCarSpec.is_active == True),
            "dealer": _count(AhDealer),
            "price": _count(AhPrice),
        },
        "dongchedi": {
            "spec": _count(DcdCarSpec, DcdCarSpec.is_active == True),
            "dealer": _count(DcdDealer),
            "price": _count(DcdPrice),
        },
        "yiche": {
            "spec": _count(YcCarSpec, YcCarSpec.is_active == True),
            "dealer": _count(YcDealer),
            "price": _count(YcPrice),
        },
    }
    # API 调用日志统计
    api_q = db.query(func.count(ApiCallLog.id))
    api_fail_q = db.query(func.count(ApiCallLog.id)).filter(ApiCallLog.success == False)
    if task_id:
        api_q = api_q.filter(ApiCallLog.task_id == task_id)
        api_fail_q = api_fail_q.filter(ApiCallLog.task_id == task_id)
    total_calls = api_q.scalar() or 0
    failed_calls = api_fail_q.scalar() or 0
    return {
        "task_id": task_id,
        "platforms": platforms,
        "api_calls": {"total": total_calls, "failed": failed_calls},
    }


@router.get("/origin/detail")
def origin_detail(
    platform: str = "autohome",
    tab: str = "spec",
    task_id: int = None,
    page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    """原始数据层详情：按平台查看 spec/dealer/price 明细
    task_id: 指定任务ID，为空时取最新完成的任务
    """
    if not task_id:
        latest = db.query(CrawlTask.id).filter(CrawlTask.status == "done")\
            .order_by(CrawlTask.id.desc()).first()
        task_id = latest[0] if latest else None

    offset = (page - 1) * size

    def _apply_task_filter(q, model):
        if task_id:
            return q.filter(model.task_id == task_id)
        return q

    if platform == "autohome":
        if tab == "spec":
            total = _apply_task_filter(db.query(func.count(AhCarSpec.id)), AhCarSpec).scalar() or 0
            q = db.query(AhCarSpec, CarSeries.name).outerjoin(CarSeries, AhCarSpec.series_id == CarSeries.id)
            q = _apply_task_filter(q, AhCarSpec)
            rows = q.order_by(AhCarSpec.id.desc()).offset(offset).limit(size).all()
            return {"task_id": task_id, "total": total, "data": [
                {"id": r[0].id, "task_id": r[0].task_id, "series_name": r[1], "ah_spec_id": r[0].ah_spec_id,
                 "name": r[0].name, "guide_price": r[0].guide_price, "is_active": r[0].is_active}
                for r in rows
            ]}
        elif tab == "dealer":
            total = _apply_task_filter(db.query(func.count(AhDealer.id)), AhDealer).scalar() or 0
            q = _apply_task_filter(db.query(AhDealer), AhDealer)
            rows = q.order_by(AhDealer.id.desc()).offset(offset).limit(size).all()
            return {"task_id": task_id, "total": total, "data": [
                {"id": r.id, "task_id": r.task_id, "ah_dealer_id": r.ah_dealer_id, "name": r.name,
                 "city": r.city, "province": r.province, "dealer_type": r.dealer_type}
                for r in rows
            ]}
        else:  # price
            total = _apply_task_filter(db.query(func.count(AhPrice.id)), AhPrice).scalar() or 0
            q = _apply_task_filter(db.query(AhPrice), AhPrice)
            rows = q.order_by(AhPrice.id.desc()).offset(offset).limit(size).all()
            return {"task_id": task_id, "total": total, "data": [
                {"id": r.id, "task_id": r.task_id, "crawl_date": str(r.crawl_date), "ah_spec_id": r.ah_spec_id,
                 "ah_dealer_id": r.ah_dealer_id, "dealer_price": r.dealer_price,
                 "guide_price": r.guide_price}
                for r in rows
            ]}

    elif platform == "dongchedi":
        if tab == "spec":
            total = _apply_task_filter(db.query(func.count(DcdCarSpec.id)), DcdCarSpec).scalar() or 0
            q = db.query(DcdCarSpec, CarSeries.name).outerjoin(CarSeries, DcdCarSpec.series_id == CarSeries.id)
            q = _apply_task_filter(q, DcdCarSpec)
            rows = q.order_by(DcdCarSpec.id.desc()).offset(offset).limit(size).all()
            return {"task_id": task_id, "total": total, "data": [
                {"id": r[0].id, "task_id": r[0].task_id, "series_name": r[1], "dcd_car_id": r[0].dcd_car_id,
                 "name": r[0].name, "guide_price": r[0].guide_price, "is_active": r[0].is_active}
                for r in rows
            ]}
        elif tab == "dealer":
            total = _apply_task_filter(db.query(func.count(DcdDealer.id)), DcdDealer).scalar() or 0
            q = _apply_task_filter(db.query(DcdDealer), DcdDealer)
            rows = q.order_by(DcdDealer.id.desc()).offset(offset).limit(size).all()
            return {"task_id": task_id, "total": total, "data": [
                {"id": r.id, "task_id": r.task_id, "dcd_dealer_id": r.dcd_dealer_id, "name": r.name,
                 "city": r.city, "province": r.province, "dealer_type": r.dealer_type}
                for r in rows
            ]}
        else:
            total = _apply_task_filter(db.query(func.count(DcdPrice.id)), DcdPrice).scalar() or 0
            q = _apply_task_filter(db.query(DcdPrice), DcdPrice)
            rows = q.order_by(DcdPrice.id.desc()).offset(offset).limit(size).all()
            return {"task_id": task_id, "total": total, "data": [
                {"id": r.id, "task_id": r.task_id, "crawl_date": str(r.crawl_date), "dcd_car_id": r.dcd_car_id,
                 "dcd_dealer_id": r.dcd_dealer_id, "city_name": r.city_name,
                 "price": r.price, "discount": r.discount}
                for r in rows
            ]}

    else:  # yiche
        if tab == "spec":
            total = _apply_task_filter(db.query(func.count(YcCarSpec.id)), YcCarSpec).scalar() or 0
            q = db.query(YcCarSpec, CarSeries.name).outerjoin(CarSeries, YcCarSpec.series_id == CarSeries.id)
            q = _apply_task_filter(q, YcCarSpec)
            rows = q.order_by(YcCarSpec.id.desc()).offset(offset).limit(size).all()
            return {"task_id": task_id, "total": total, "data": [
                {"id": r[0].id, "task_id": r[0].task_id, "series_name": r[1], "yc_car_id": r[0].yc_car_id,
                 "name": r[0].name, "guide_price": r[0].guide_price, "is_active": r[0].is_active}
                for r in rows
            ]}
        elif tab == "dealer":
            total = _apply_task_filter(db.query(func.count(YcDealer.id)), YcDealer).scalar() or 0
            q = _apply_task_filter(db.query(YcDealer), YcDealer)
            rows = q.order_by(YcDealer.id.desc()).offset(offset).limit(size).all()
            return {"task_id": task_id, "total": total, "data": [
                {"id": r.id, "task_id": r.task_id, "yc_dealer_id": r.yc_dealer_id, "name": r.name,
                 "city": r.city, "province": r.province, "dealer_type": r.dealer_type}
                for r in rows
            ]}
        else:
            total = _apply_task_filter(db.query(func.count(YcPrice.id)), YcPrice).scalar() or 0
            q = _apply_task_filter(db.query(YcPrice), YcPrice)
            rows = q.order_by(YcPrice.id.desc()).offset(offset).limit(size).all()
            return {"task_id": task_id, "total": total, "data": [
                {"id": r.id, "task_id": r.task_id, "crawl_date": str(r.crawl_date), "yc_car_id": r.yc_car_id,
                 "yc_dealer_id": r.yc_dealer_id, "yc_city_id": r.yc_city_id, "price": r.price}
                for r in rows
            ]}


@router.get("/stats/province")
def stats_by_province(series_name: str = "", source: str = "", db: Session = Depends(get_db)):
    """按省份统计"""
    q = db.query(
        Dealer.province,
        func.count(DealerPrice.id).label("count"),
        func.avg(DealerPrice.dealer_price).label("avg_price"),
        func.avg(DealerPrice.discount).label("avg_discount"),
    ).join(Dealer, DealerPrice.dealer_id == Dealer.id)\
     .filter(DealerPrice.price_level == "dealer")

    if series_name:
        q = q.join(CarSeries, DealerPrice.series_id == CarSeries.id)\
             .filter(CarSeries.name.like(f"%{series_name}%"))
    if source:
        q = q.filter(DealerPrice.source == source)

    rows = q.filter(Dealer.province != "").group_by(Dealer.province)\
        .order_by(func.count(DealerPrice.id).desc()).all()
    return [
        {
            "province": r.province, "count": r.count,
            "avg_price": round(r.avg_price or 0, 2),
            "avg_discount": round(r.avg_discount or 0, 2),
        }
        for r in rows
    ]


@router.get("/stats/matrix")
def stats_matrix(crawl_date: str = "", db: Session = Depends(get_db)):
    """数据核对矩阵：车系×平台 的经销商数/报价数/均价"""
    if not crawl_date:
        latest = db.query(func.max(DealerPrice.crawl_date)).scalar()
        if not latest:
            return {"date": None, "matrix": []}
        crawl_date = str(latest)

    # 查询每个 车系×来源 的统计
    rows = db.query(
        CarSeries.id, CarSeries.name, CarSeries.brand, CarSeries.brand_type,
        DealerPrice.source,
        func.count(distinct(DealerPrice.dealer_id)).label("dealer_count"),
        func.count(DealerPrice.id).label("price_count"),
        func.avg(DealerPrice.dealer_price).label("avg_price"),
        func.min(DealerPrice.dealer_price).label("min_price"),
        func.max(DealerPrice.dealer_price).label("max_price"),
    ).join(CarSeries, DealerPrice.series_id == CarSeries.id)\
     .filter(DealerPrice.crawl_date == crawl_date, DealerPrice.price_level == "dealer")\
     .group_by(CarSeries.id, CarSeries.name, CarSeries.brand, CarSeries.brand_type, DealerPrice.source)\
     .all()

    # 组装为矩阵
    series_map = {}
    for r in rows:
        sid = r[0]
        if sid not in series_map:
            series_map[sid] = {
                "series_id": sid, "series_name": r[1], "brand": r[2], "brand_type": r[3],
                "platforms": {}
            }
        series_map[sid]["platforms"][r[4]] = {
            "dealer_count": r[5], "price_count": r[6],
            "avg_price": round(float(r[7] or 0), 2),
            "min_price": round(float(r[8] or 0), 2),
            "max_price": round(float(r[9] or 0), 2),
        }

    # 按品牌类型排序：本品优先
    matrix = sorted(series_map.values(), key=lambda x: (0 if x["brand_type"] == "own" else 1, x["series_name"]))
    return {"date": crawl_date, "matrix": matrix}


@router.get("/stats/matrix/drill")
def stats_matrix_drill(
    series_id: int, source: str, crawl_date: str = "",
    page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    """矩阵下钻：某车系+某平台的报价明细"""
    if not crawl_date:
        latest = db.query(func.max(DealerPrice.crawl_date)).scalar()
        if not latest:
            return {"total": 0, "data": []}
        crawl_date = str(latest)

    q = db.query(DealerPrice, Dealer, CarSeries, CarSpec)\
        .join(Dealer, DealerPrice.dealer_id == Dealer.id)\
        .join(CarSeries, DealerPrice.series_id == CarSeries.id)\
        .outerjoin(CarSpec, DealerPrice.spec_id == CarSpec.id)\
        .filter(
            DealerPrice.series_id == series_id,
            DealerPrice.source == source,
            DealerPrice.crawl_date == crawl_date,
            DealerPrice.price_level == "dealer",
        )

    total = q.count()
    agg = db.query(
        func.count(distinct(DealerPrice.dealer_id)),
        func.avg(DealerPrice.dealer_price),
    ).filter(
        DealerPrice.series_id == series_id,
        DealerPrice.source == source,
        DealerPrice.crawl_date == crawl_date,
        DealerPrice.price_level == "dealer",
    ).first()
    distinct_dealers = agg[0] or 0
    avg_price = round(float(agg[1]), 2) if agg[1] else None
    rows = q.order_by(Dealer.city, Dealer.name).offset((page - 1) * size).limit(size).all()

    return {
        "total": total,
        "distinct_dealers": distinct_dealers,
        "avg_price": avg_price,
        "data": [
            {
                "dealer_name": dealer.name,
                "dealer_city": dealer.city,
                "dealer_province": dealer.province,
                "spec_name": spec.name if spec else None,
                "dealer_price": dp.dealer_price,
                "guide_price": dp.guide_price,
                "discount": dp.discount,
            }
            for dp, dealer, series, spec in rows
        ],
    }


@router.get("/filters")
def get_filters(db: Session = Depends(get_db)):
    """获取筛选项"""
    series = db.query(CarSeries.name).filter(CarSeries.is_active == True).all()
    dates = db.query(distinct(DealerPrice.crawl_date)).order_by(DealerPrice.crawl_date.desc()).limit(30).all()
    sources = db.query(distinct(DealerPrice.source)).all()
    # 省份→城市级联树（从 City 表构建，覆盖全部340城）
    city_rows = db.query(City.province, City.name)\
        .filter(City.is_active == True)\
        .order_by(City.province, City.name).all()
    tree_map = {}
    for prov, name in city_rows:
        tree_map.setdefault(prov, []).append(name)
    city_tree = [
        {"value": prov, "label": prov, "children": [{"value": c, "label": c} for c in clist]}
        for prov, clist in sorted(tree_map.items())
    ]
    return {
        "series": [s[0] for s in series],
        "city_tree": city_tree,
        "dates": [str(d[0]) for d in dates],
        "sources": [s[0] for s in sources],
    }


@router.get("/series/suggest")
def series_suggest(q: str = "", db: Session = Depends(get_db)):
    query = db.query(CarSeries)
    if q:
        query = query.filter(CarSeries.name.like(f"%{q}%"))
    rows = query.filter(CarSeries.is_active == True).all()
    return [r.name for r in rows]


@router.get("/series/search-ids")
async def search_series_platform_ids(name: str):
    """仅检索三平台车系ID，不保存到数据库"""
    import httpx
    result = {}
    try:
        async with httpx.AsyncClient() as client:
            ah_id = await autohome_search_series(client, name)
            if ah_id:
                result["autohome_id"] = ah_id
            dcd_id = await dongchedi_search_series(client, name)
            if dcd_id:
                result["dongchedi_id"] = dcd_id
            yc = await yiche_search_series(client, name)
            if yc:
                result["yiche_slug"] = str(yc["id"])
    except Exception as e:
        return {"error": str(e)}
    return result


# ========== 定时任务管理 ==========

@router.get("/schedule/status")
def schedule_status():
    return get_schedule_status()


@router.post("/schedule/toggle")
def schedule_toggle(enabled: bool):
    return toggle_scheduler(enabled)


@router.post("/schedule/update")
def schedule_update(hour: int, minute: int = 0):
    return update_schedule_time(hour, minute)


# ========== 风险分析 ==========

@router.get("/stats/risk-analysis")
def risk_analysis(db: Session = Depends(get_db)):
    """综合风险分析：返回5类风险指标"""
    from datetime import date, datetime, timedelta, timezone
    _CN_TZ = timezone(timedelta(hours=8))
    today = datetime.now(_CN_TZ).date()
    yesterday = today - timedelta(days=1)
    risks = []

    # 1. 价格异常波动（同车系同经销商日环比>5%）
    price_anomalies = []
    try:
        sql = text("""
            SELECT t.series_name, t.dealer_name, t.today_price, t.yest_price,
                   ROUND((t.today_price - t.yest_price) / t.yest_price * 100, 1) as change_pct
            FROM (
                SELECT cs.name as series_name, d.name as dealer_name,
                       dp1.dealer_price as today_price, dp2.dealer_price as yest_price
                FROM dealer_price dp1
                JOIN dealer_price dp2 ON dp1.dealer_id = dp2.dealer_id
                    AND dp1.series_id = dp2.series_id AND dp1.source = dp2.source
                    AND COALESCE(dp1.spec_id,0) = COALESCE(dp2.spec_id,0)
                JOIN dealer d ON dp1.dealer_id = d.id
                JOIN car_series cs ON dp1.series_id = cs.id
                WHERE dp1.crawl_date = :today AND dp2.crawl_date = :yesterday
                    AND dp1.price_level = 'dealer' AND dp2.price_level = 'dealer'
                    AND dp1.dealer_price > 0 AND dp2.dealer_price > 0
            ) t
            WHERE ABS(t.today_price - t.yest_price) / t.yest_price > 0.05
            ORDER BY ABS(t.today_price - t.yest_price) / t.yest_price DESC
            LIMIT 20
        """)
        rows = db.execute(sql, {"today": today, "yesterday": yesterday}).fetchall()
        for r in rows:
            price_anomalies.append({
                "series": r[0], "dealer": r[1],
                "today": r[2], "yesterday": r[3], "change_pct": r[4],
            })
    except Exception:
        pass
    risks.append({
        "type": "price_anomaly",
        "title": "价格异常波动",
        "desc": "同经销商同车系日环比变化>5%",
        "level": "high" if len(price_anomalies) > 5 else ("medium" if price_anomalies else "low"),
        "count": len(price_anomalies),
        "items": price_anomalies[:10],
    })

    # 2. 跨平台价差过大（同城市同车系不同平台均价差>10%）
    platform_gaps = []
    try:
        sql = text("""
            SELECT cs.name, d.city, dp.source,
                   ROUND(AVG(dp.dealer_price), 2) as avg_price,
                   COUNT(*) as cnt
            FROM dealer_price dp
            JOIN dealer d ON dp.dealer_id = d.id
            JOIN car_series cs ON dp.series_id = cs.id
            WHERE dp.crawl_date = (SELECT MAX(crawl_date) FROM dealer_price)
                AND dp.price_level = 'dealer' AND dp.dealer_price > 0
            GROUP BY cs.name, d.city, dp.source
            HAVING cnt >= 2
            ORDER BY cs.name, d.city
        """)
        rows = db.execute(sql).fetchall()
        # 分组计算同车系同城市跨平台价差
        group = {}
        for r in rows:
            key = (r[0], r[1])  # series, city
            group.setdefault(key, []).append({"source": r[2], "avg_price": float(r[3]), "count": r[4]})
        for (series, city), platforms in group.items():
            if len(platforms) < 2:
                continue
            prices = [p["avg_price"] for p in platforms]
            max_p, min_p = max(prices), min(prices)
            if min_p > 0 and (max_p - min_p) / min_p > 0.10:
                platform_gaps.append({
                    "series": series, "city": city,
                    "gap_pct": round((max_p - min_p) / min_p * 100, 1),
                    "platforms": platforms,
                })
        platform_gaps.sort(key=lambda x: x["gap_pct"], reverse=True)
    except Exception:
        pass
    risks.append({
        "type": "platform_gap",
        "title": "跨平台价差异常",
        "desc": "同城市同车系不同平台均价差>10%",
        "level": "high" if len(platform_gaps) > 10 else ("medium" if platform_gaps else "low"),
        "count": len(platform_gaps),
        "items": platform_gaps[:10],
    })

    # 3. 数据覆盖缺口（各车系×平台的城市覆盖率）
    coverage_gaps = []
    try:
        total_cities = db.query(func.count(City.id)).filter(City.is_active == True).scalar() or 1
        sql = text("""
            SELECT cs.name, dp.source,
                   COUNT(DISTINCT d.city) as covered_cities
            FROM dealer_price dp
            JOIN dealer d ON dp.dealer_id = d.id
            JOIN car_series cs ON dp.series_id = cs.id
            WHERE dp.crawl_date = (SELECT MAX(crawl_date) FROM dealer_price)
                AND dp.price_level = 'dealer'
            GROUP BY cs.name, dp.source
        """)
        rows = db.execute(sql).fetchall()
        for r in rows:
            coverage = round(r[2] / total_cities * 100, 1)
            if coverage < 50:
                coverage_gaps.append({
                    "series": r[0], "source": r[1],
                    "covered_cities": r[2], "total_cities": total_cities,
                    "coverage_pct": coverage,
                })
        coverage_gaps.sort(key=lambda x: x["coverage_pct"])
    except Exception:
        pass
    risks.append({
        "type": "coverage_gap",
        "title": "数据覆盖不足",
        "desc": "车系×平台城市覆盖率<50%",
        "level": "high" if len(coverage_gaps) > 10 else ("medium" if coverage_gaps else "low"),
        "count": len(coverage_gaps),
        "items": coverage_gaps[:10],
    })

    # 4. 优惠幅度异常（优惠金额>指导价15%）
    discount_anomalies = []
    try:
        sql = text("""
            SELECT cs.name, d.name as dealer_name, d.city,
                   dp.dealer_price, dp.guide_price, dp.discount,
                   ROUND(dp.discount / dp.guide_price * 100, 1) as disc_pct,
                   dp.source
            FROM dealer_price dp
            JOIN dealer d ON dp.dealer_id = d.id
            JOIN car_series cs ON dp.series_id = cs.id
            WHERE dp.crawl_date = (SELECT MAX(crawl_date) FROM dealer_price)
                AND dp.price_level = 'dealer'
                AND dp.discount IS NOT NULL AND dp.guide_price IS NOT NULL
                AND dp.guide_price > 0 AND dp.discount > 0
                AND dp.discount / dp.guide_price > 0.15
            ORDER BY dp.discount / dp.guide_price DESC
            LIMIT 20
        """)
        rows = db.execute(sql).fetchall()
        for r in rows:
            discount_anomalies.append({
                "series": r[0], "dealer": r[1], "city": r[2],
                "dealer_price": r[3], "guide_price": r[4],
                "discount": r[5], "disc_pct": r[6], "source": r[7],
            })
    except Exception:
        pass
    risks.append({
        "type": "discount_anomaly",
        "title": "优惠幅度异常",
        "desc": "优惠金额超过指导价15%",
        "level": "high" if len(discount_anomalies) > 10 else ("medium" if discount_anomalies else "low"),
        "count": len(discount_anomalies),
        "items": discount_anomalies[:10],
    })

    # 5. 经销商匹配率
    total_dealer_count = db.query(func.count(Dealer.id)).filter(Dealer.is_active == True).scalar() or 0
    matched_count = db.query(func.count(Dealer.id)).filter(
        Dealer.is_active == True, Dealer.match_status != "unmatched"
    ).scalar() or 0
    match_rate = round(matched_count / total_dealer_count * 100, 1) if total_dealer_count > 0 else 0
    # 按城市的匹配统计
    unmatched_by_city = []
    try:
        rows = db.query(
            Dealer.city, func.count(Dealer.id)
        ).filter(Dealer.is_active == True, Dealer.match_status == "unmatched")\
         .group_by(Dealer.city).order_by(func.count(Dealer.id).desc()).limit(10).all()
        unmatched_by_city = [{"city": r[0], "count": r[1]} for r in rows]
    except Exception:
        pass
    risks.append({
        "type": "match_rate",
        "title": "经销商匹配率",
        "desc": f"跨平台匹配率: {match_rate}%",
        "level": "high" if match_rate < 30 else ("medium" if match_rate < 60 else "low"),
        "count": total_dealer_count - matched_count,
        "items": unmatched_by_city,
        "extra": {"total": total_dealer_count, "matched": matched_count, "rate": match_rate},
    })

    # 汇总
    high_count = sum(1 for r in risks if r["level"] == "high")
    medium_count = sum(1 for r in risks if r["level"] == "medium")
    return {
        "summary": {
            "high": high_count,
            "medium": medium_count,
            "low": 5 - high_count - medium_count,
            "overall_level": "high" if high_count > 0 else ("medium" if medium_count > 0 else "low"),
        },
        "risks": risks,
    }
