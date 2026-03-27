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


# ========== 辅助函数 ==========

def _count_matched(db, platform, dtype, task_id):
    """统计某平台某类型在指定任务中已匹配到统一表的数量"""
    MATCH_MAP = {
        ("autohome", "spec"): (AhCarSpec, "ah_spec_id", CarSpec, "autohome_spec_id"),
        ("autohome", "dealer"): (AhDealer, "ah_dealer_id", Dealer, "autohome_dealer_id"),
        ("dongchedi", "spec"): (DcdCarSpec, "dcd_spec_id", CarSpec, "dongchedi_car_id"),
        ("dongchedi", "dealer"): (DcdDealer, "dcd_dealer_id", Dealer, "dongchedi_dealer_id"),
        ("yiche", "spec"): (YcCarSpec, "yc_spec_id", CarSpec, "yiche_car_id"),
        ("yiche", "dealer"): (YcDealer, "yc_dealer_id", Dealer, "yiche_dealer_id"),
    }
    mapping = MATCH_MAP.get((platform, dtype))
    if not mapping:
        return 0
    origin_model, origin_id_field, unified_model, unified_id_field = mapping
    origin_ids = db.query(getattr(origin_model, origin_id_field)) \
        .filter(origin_model.task_id == task_id).subquery()
    return db.query(func.count()).select_from(unified_model) \
        .filter(getattr(unified_model, unified_id_field).in_(origin_ids)).scalar() or 0


def _reverse_match_spec(db, platform, row):
    field_map = {"autohome": "autohome_spec_id", "dongchedi": "dongchedi_car_id", "yiche": "yiche_car_id"}
    plat_id_fields = {"autohome": "ah_spec_id", "dongchedi": "dcd_spec_id", "yiche": "yc_spec_id"}
    pid_field = plat_id_fields.get(platform)
    if not pid_field or not hasattr(row, pid_field):
        return None
    pid = getattr(row, pid_field, None)
    if not pid:
        return None
    unified_field = field_map.get(platform)
    spec = db.query(CarSpec.id).filter(getattr(CarSpec, unified_field) == pid).first()
    return spec[0] if spec else None


def _reverse_match_dealer(db, platform, row):
    field_map = {"autohome": "autohome_dealer_id", "dongchedi": "dongchedi_dealer_id", "yiche": "yiche_dealer_id"}
    plat_id_fields = {"autohome": "ah_dealer_id", "dongchedi": "dcd_dealer_id", "yiche": "yc_dealer_id"}
    pid_field = plat_id_fields.get(platform)
    if not pid_field or not hasattr(row, pid_field):
        return None
    pid = getattr(row, pid_field, None)
    if not pid:
        return None
    unified_field = field_map.get(platform)
    dealer = db.query(Dealer.id).filter(getattr(Dealer, unified_field) == str(pid)).first()
    return dealer[0] if dealer else None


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
                "address": yc.address,
                "city": yc.city,
                "province": yc.province,
            }

    return result


@router.post("/dealers/merge-multi")
def merge_multi_dealers(
    dealer_ids: str,
    name: str = "", address: str = "",
    db: Session = Depends(get_db),
):
    """合并多个经销商为一个（工作台核心操作）
    dealer_ids: 逗号分隔的 dealer id 列表（2-3个）
    name: 用户确认的名称（空则取第一个）
    address: 用户确认的地址（可选）
    """
    from app.scrapers.db_ops import extract_short_name

    ids = [int(x.strip()) for x in dealer_ids.split(",") if x.strip()]
    if len(ids) < 2:
        return {"error": "至少选择2个经销商"}

    dealers_to_merge = [db.query(Dealer).get(did) for did in ids]
    if any(d is None for d in dealers_to_merge):
        return {"error": "经销商不存在"}

    # 选第一个作为主记录
    primary = dealers_to_merge[0]
    others = dealers_to_merge[1:]

    # 合并平台ID到主记录
    for other in others:
        if other.autohome_dealer_id and not primary.autohome_dealer_id:
            primary.autohome_dealer_id = other.autohome_dealer_id
            primary.autohome_name = other.autohome_name
        if other.dongchedi_dealer_id and not primary.dongchedi_dealer_id:
            primary.dongchedi_dealer_id = other.dongchedi_dealer_id
            primary.dongchedi_name = other.dongchedi_name
        if other.yiche_dealer_id and not primary.yiche_dealer_id:
            primary.yiche_dealer_id = other.yiche_dealer_id
            primary.yiche_name = other.yiche_name

    # 更新名称
    if name:
        primary.name = name
        primary.short_name = extract_short_name(name)
    primary.match_status = "manual_matched"

    # 迁移报价数据 + 删除空壳
    for other in others:
        db.query(DealerPrice).filter(DealerPrice.dealer_id == other.id)\
            .update({"dealer_id": primary.id})
        db.delete(other)

    db.commit()
    return {"ok": True, "dealer_id": primary.id}


@router.post("/dealers/bind-origin")
def bind_origin_dealer(
    unified_dealer_id: int,
    platform: str,
    platform_id: str,
    origin_name: str = "",
    db: Session = Depends(get_db),
):
    """直接将 origin 平台经销商绑定到已有的统一经销商（追加模式用）"""
    dealer = db.query(Dealer).get(unified_dealer_id)
    if not dealer:
        return {"error": "统一经销商不存在"}

    pid = int(platform_id)
    if platform == "autohome":
        if dealer.autohome_dealer_id:
            return {"error": "该统一经销商已关联汽车之家"}
        dealer.autohome_dealer_id = pid
        dealer.autohome_name = origin_name
    elif platform == "dongchedi":
        if dealer.dongchedi_dealer_id:
            return {"error": "该统一经销商已关联懂车帝"}
        dealer.dongchedi_dealer_id = pid
        dealer.dongchedi_name = origin_name
    elif platform == "yiche":
        if dealer.yiche_dealer_id:
            return {"error": "该统一经销商已关联易车网"}
        dealer.yiche_dealer_id = pid
        dealer.yiche_name = origin_name
    else:
        return {"error": f"未知平台: {platform}"}

    dealer.match_status = "manual_matched"
    if origin_name and not dealer.name:
        from app.scrapers.db_ops import extract_short_name
        dealer.name = origin_name
        dealer.short_name = extract_short_name(origin_name)
    db.commit()
    return {"ok": True, "dealer_id": dealer.id}


# ========== 经销商匹配工作台 ==========

@router.get("/dealers/workbench")
def dealer_workbench(city: str, db: Session = Depends(get_db)):
    """经销商匹配工作台 v7：以统一经销商为主视图，展示三平台关联"""
    dealers = db.query(Dealer).filter(
        Dealer.city == city, Dealer.is_active == True
    ).order_by(Dealer.name).all()

    # 预加载 origin 名称映射
    ah_ids = [d.autohome_dealer_id for d in dealers if d.autohome_dealer_id]
    dcd_ids = [d.dongchedi_dealer_id for d in dealers if d.dongchedi_dealer_id]
    yc_ids = [d.yiche_dealer_id for d in dealers if d.yiche_dealer_id]

    ah_names = {}
    if ah_ids:
        for r in db.query(AhDealer.ah_dealer_id, AhDealer.name).filter(AhDealer.ah_dealer_id.in_(ah_ids)).distinct():
            ah_names[r[0]] = r[1]
    dcd_names = {}
    if dcd_ids:
        for r in db.query(DcdDealer.dcd_dealer_id, DcdDealer.name).filter(DcdDealer.dcd_dealer_id.in_(dcd_ids)).distinct():
            dcd_names[r[0]] = r[1]
    yc_names = {}
    if yc_ids:
        for r in db.query(YcDealer.yc_dealer_id, YcDealer.name).filter(YcDealer.yc_dealer_id.in_(yc_ids)).distinct():
            yc_names[r[0]] = r[1]

    result = []
    for d in dealers:
        pc = sum([bool(d.autohome_dealer_id), bool(d.dongchedi_dealer_id), bool(d.yiche_dealer_id)])
        result.append({
            "id": d.id,
            "name": d.name,
            "short_name": d.short_name or "",
            "match_status": d.match_status or "",
            "platform_count": pc,
            "ah": {"id": str(d.autohome_dealer_id), "name": ah_names.get(d.autohome_dealer_id, d.autohome_name or "")} if d.autohome_dealer_id else None,
            "dcd": {"id": str(d.dongchedi_dealer_id), "name": dcd_names.get(d.dongchedi_dealer_id, d.dongchedi_name or "")} if d.dongchedi_dealer_id else None,
            "yc": {"id": str(d.yiche_dealer_id), "name": yc_names.get(d.yiche_dealer_id, d.yiche_name or "")} if d.yiche_dealer_id else None,
        })
    # 排序：单平台在前（待处理），多平台在后
    result.sort(key=lambda x: (-x["platform_count"] == 3, x["platform_count"], x["name"]))

    return {"city": city, "dealers": result}


@router.post("/dealers/unlink")
def unlink_dealer(dealer_id: int, platform: str, db: Session = Depends(get_db)):
    """解绑统一经销商的某平台映射，拆分为独立 dealer"""
    from app.scrapers.db_ops import extract_short_name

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
    platform_id = getattr(dealer, id_field)
    platform_name = getattr(dealer, name_field) or dealer.name

    if not platform_id:
        return {"error": "该平台未绑定"}

    # 从当前 dealer 移除该平台
    setattr(dealer, id_field, None)
    setattr(dealer, name_field, None)

    # 检查原 dealer 是否变成空壳
    remaining = sum([
        bool(dealer.autohome_dealer_id),
        bool(dealer.dongchedi_dealer_id),
        bool(dealer.yiche_dealer_id),
    ])
    if remaining == 0:
        db.delete(dealer)
    else:
        # 更新匹配状态
        dealer.match_status = "unmatched" if remaining < 3 else dealer.match_status

    # 新建独立 dealer 承接被解绑的平台
    new_dealer = Dealer(
        name=platform_name,
        short_name=extract_short_name(platform_name),
        province=dealer.province,
        city=dealer.city,
        dealer_type=dealer.dealer_type or "4S店",
        match_status="unmatched",
        is_active=True,
    )
    setattr(new_dealer, id_field, platform_id)
    setattr(new_dealer, name_field, platform_name)
    db.add(new_dealer)

    # 迁移该平台的报价数据到新 dealer
    db.flush()
    db.query(DealerPrice).filter(
        DealerPrice.dealer_id == dealer_id,
        DealerPrice.source == platform,
    ).update({"dealer_id": new_dealer.id})

    db.commit()
    return {"ok": True, "new_dealer_id": new_dealer.id}


@router.get("/dealers/workbench/progress")
def workbench_progress(db: Session = Depends(get_db)):
    """匹配工作台进度：按城市统计未完全匹配（<3个平台ID）的 unified dealer 数量"""
    all_dealers = db.query(Dealer).filter(Dealer.is_active == True).all()
    city_stats = {}
    for d in all_dealers:
        if not d.city:
            continue
        if d.city not in city_stats:
            city_stats[d.city] = {"pending": 0, "total": 0}
        city_stats[d.city]["total"] += 1
        platform_count = sum([
            bool(d.autohome_dealer_id),
            bool(d.dongchedi_dealer_id),
            bool(d.yiche_dealer_id),
        ])
        if platform_count < 3:
            city_stats[d.city]["pending"] += 1

    result = [{"city": city, "pending": s["pending"], "total": s["total"]}
              for city, s in city_stats.items()]
    result.sort(key=lambda x: (-x["pending"], x["city"]))
    return result


@router.get("/dealers/workbench/v2")
def dealer_workbench_v2(city: str, db: Session = Depends(get_db)):
    """工作台V8：按平台分组返回 origin dealer，附带匹配状态"""
    # 该城市所有活跃的统一经销商
    unified = db.query(Dealer).filter(
        Dealer.city == city, Dealer.is_active == True
    ).all()

    # 构建 unified dealer 索引: platform_id -> unified info
    def _unified_info(d):
        pc = sum([bool(d.autohome_dealer_id), bool(d.dongchedi_dealer_id), bool(d.yiche_dealer_id)])
        matched = []
        if d.autohome_dealer_id: matched.append("autohome")
        if d.dongchedi_dealer_id: matched.append("dongchedi")
        if d.yiche_dealer_id: matched.append("yiche")
        return {"id": d.id, "name": d.name, "platform_count": pc, "platforms_matched": matched}

    ah_unified = {}
    dcd_unified = {}
    yc_unified = {}
    for d in unified:
        info = _unified_info(d)
        if d.autohome_dealer_id:
            ah_unified[d.autohome_dealer_id] = info
        if d.dongchedi_dealer_id:
            dcd_unified[d.dongchedi_dealer_id] = info
        if d.yiche_dealer_id:
            yc_unified[d.yiche_dealer_id] = info

    def _query_origin(model, id_field, unified_map):
        # 按 platform_id 去重取最新
        subq = db.query(
            getattr(model, id_field),
            func.max(model.id).label("max_id")
        ).filter(
            model.city == city
        ).group_by(getattr(model, id_field)).subquery()

        rows = db.query(model).join(
            subq, model.id == subq.c.max_id
        ).all()

        result = []
        for r in rows:
            pid = getattr(r, id_field)
            ui = unified_map.get(pid)
            result.append({
                "origin_id": r.id,
                "platform_id": str(pid),
                "name": r.name or "",
                "short_name": r.short_name or "",
                "address": r.address or "",
                "unified_dealer_id": ui["id"] if ui else None,
                "unified_dealer_name": ui["name"] if ui else None,
                "platform_count": ui["platform_count"] if ui else 0,
                "platforms_matched": ui["platforms_matched"] if ui else [],
            })
        # 排序：2平台 → 1平台 → 3平台 → 0平台
        def _sort_key(x):
            pc = x["platform_count"]
            if pc == 2: return (0, x["name"])
            if pc == 1: return (1, x["name"])
            if pc == 0: return (1, x["name"])
            return (2, x["name"])
        result.sort(key=_sort_key)
        return result

    ah_dealers = _query_origin(AhDealer, "ah_dealer_id", ah_unified)
    dcd_dealers = _query_origin(DcdDealer, "dcd_dealer_id", dcd_unified)
    yc_dealers = _query_origin(YcDealer, "yc_dealer_id", yc_unified)

    return {
        "city": city,
        "platforms": {
            "autohome": {"total": len(ah_dealers), "dealers": ah_dealers},
            "dongchedi": {"total": len(dcd_dealers), "dealers": dcd_dealers},
            "yiche": {"total": len(yc_dealers), "dealers": yc_dealers},
        }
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


def _build_city_quality(db: Session, task_id: int) -> list:
    """城市采集质量：合并三平台采集量 + 失败次数，只返回有问题的城市"""
    from sqlalchemy import func
    from collections import defaultdict

    # ---- 1. 三平台采集量（同 city_coverage）----
    ah_rows = db.query(City.name, func.count().label("cnt")).join(
        AhPrice, AhPrice.ah_city_id == City.ah_city_id
    ).filter(AhPrice.task_id == task_id).group_by(City.name).all()
    ah_cnt = {r.name: r.cnt for r in ah_rows}

    dcd_rows = db.query(DcdPrice.city_name, func.count().label("cnt")).filter(
        DcdPrice.task_id == task_id
    ).group_by(DcdPrice.city_name).all()
    dcd_cnt = {r.city_name: r.cnt for r in dcd_rows}

    yc_rows = db.query(City.name, func.count().label("cnt")).join(
        YcPrice, YcPrice.yc_city_id == City.yiche_city_id
    ).filter(YcPrice.task_id == task_id).group_by(City.name).all()
    yc_cnt = {r.name: r.cnt for r in yc_rows}

    # ---- 2. 失败次数（prices 接口，从 api_call_log + request_params 解析城市）----
    # api_call_log 里 request_params 是 JSON，含 cityId（AH）或 city_name/cityId 等
    # 用 failure_analysis 的 by_city 结果更简单：重用 _build_failure_analysis 的城市维度
    fail_logs = db.query(ApiCallLog).filter(
        ApiCallLog.task_id == task_id,
        ApiCallLog.success == False,
        ApiCallLog.api_name == "prices",
    ).all()
    # 解析城市名（AH 用 cityId 反查，DCD/YC 用 city_name 字段）
    all_cities_db = {c.ah_city_id: c.name for c in db.query(City).all()}
    # platform→city→fail_count
    fail_by_city: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for log in fail_logs:
        try:
            params = json.loads(log.request_params or "{}")
        except Exception:
            params = {}
        city_name = None
        if log.platform == "autohome":
            cid = params.get("cityId")
            city_name = all_cities_db.get(int(cid)) if cid else None
        elif log.platform == "dongchedi":
            city_name = params.get("city_name") or params.get("cityName")
        elif log.platform == "yiche":
            # yc request_params 有 cityId，但 yiche_city_id→name 需要查
            cid = params.get("cityId")
            if cid:
                matched = db.query(City.name).filter(City.yiche_city_id == int(cid)).first()
                city_name = matched.name if matched else None
        if city_name:
            plat_key = {"autohome": "ah", "dongchedi": "dcd", "yiche": "yc"}.get(log.platform)
            if plat_key:
                fail_by_city[city_name][plat_key] += 1

    # ---- 3. 合并，只保留有问题的城市 ----
    all_cities = set(ah_cnt) | set(dcd_cnt) | set(yc_cnt) | set(fail_by_city)
    result = []
    for city in all_cities:
        a, d, y = ah_cnt.get(city, 0), dcd_cnt.get(city, 0), yc_cnt.get(city, 0)
        fa = fail_by_city[city].get("ah", 0)
        fd = fail_by_city[city].get("dcd", 0)
        fy = fail_by_city[city].get("yc", 0)

        counts = [c for c in (a, d, y) if c > 0]
        max_cnt = max(counts) if counts else 0
        # 标记数据偏少（<70%）
        low_ah = bool(max_cnt and a < max_cnt * 0.7)
        low_dcd = bool(max_cnt and d < max_cnt * 0.7)
        low_yc = bool(max_cnt and y < max_cnt * 0.7)

        has_issue = any([low_ah, low_dcd, low_yc, fa > 0, fd > 0, fy > 0])
        if not has_issue:
            continue

        min_ratio = round(min(counts) / max_cnt * 100, 0) if max_cnt and len(counts) >= 2 else 100
        result.append({
            "city": city,
            "ah": a, "dcd": d, "yc": y,
            "fa": fa, "fd": fd, "fy": fy,
            "low_ah": low_ah, "low_dcd": low_dcd, "low_yc": low_yc,
            "min_ratio": min_ratio,
            "total_fail": fa + fd + fy,
        })

    # 先按有无失败排，再按 min_ratio 升序
    result.sort(key=lambda x: (-x["total_fail"], x["min_ratio"]))
    return result


def _build_failure_analysis(db: Session, task_id: int) -> dict:
    """从 api_call_log 聚合失败分析报告"""
    failed_logs = db.query(ApiCallLog).filter(
        ApiCallLog.task_id == task_id,
        ApiCallLog.success == False,
        ApiCallLog.api_name == "prices",
    ).all()

    if not failed_logs:
        return {"total_failed": 0, "by_city": [], "by_series": [], "by_platform": []}

    # 预加载城市和车系名称映射
    all_cities = db.query(City).all()
    ah_city_map = {c.ah_city_id: c.name for c in all_cities if c.ah_city_id}
    yiche_city_map = {c.yiche_city_id: c.name for c in all_cities if c.yiche_city_id}
    series_map = {s.id: s.name for s in db.query(CarSeries).all()}

    # 解析 request_params 提取 cityId
    from collections import defaultdict
    city_stats = defaultdict(lambda: {"total": 0, "failed": 0, "platforms": set(), "errors": defaultdict(int)})
    series_stats = defaultdict(lambda: {"total": 0, "failed": 0, "platforms": set()})
    platform_stats = defaultdict(lambda: {"total": 0, "failed": 0, "errors": defaultdict(int)})

    # 先统计全部 prices 请求的总量（成功+失败）
    all_prices_logs = db.query(
        ApiCallLog.platform,
        ApiCallLog.series_id,
        ApiCallLog.request_params,
        ApiCallLog.success,
        ApiCallLog.error_type,
    ).filter(
        ApiCallLog.task_id == task_id,
        ApiCallLog.api_name == "prices",
    ).all()

    for log in all_prices_logs:
        # 解析 city 标识（AH/YC 用 cityId，DCD 用 city 城市名）
        city_name = None
        if log.request_params:
            try:
                params = json.loads(log.request_params)
                if "city" in params:
                    # DCD: 直接存城市名
                    city_name = params["city"]
                elif "cityId" in params:
                    city_id = int(params["cityId"])
                    if log.platform == "autohome":
                        city_name = ah_city_map.get(city_id)
                    else:
                        city_name = yiche_city_map.get(city_id)
            except Exception:
                pass
        city_key = city_name or "未知"
        series_name = series_map.get(log.series_id, f"ID:{log.series_id}")

        city_stats[city_key]["total"] += 1
        series_stats[series_name]["total"] += 1
        platform_stats[log.platform]["total"] += 1

        if not log.success:
            city_stats[city_key]["failed"] += 1
            city_stats[city_key]["platforms"].add(log.platform)
            city_stats[city_key]["errors"][log.error_type or "unknown"] += 1
            series_stats[series_name]["failed"] += 1
            series_stats[series_name]["platforms"].add(log.platform)
            platform_stats[log.platform]["failed"] += 1
            platform_stats[log.platform]["errors"][log.error_type or "unknown"] += 1

    # 按失败率排序，只返回有失败的
    by_city = sorted([
        {
            "city": k,
            "total": v["total"],
            "failed": v["failed"],
            "fail_rate": round(v["failed"] / v["total"] * 100, 1) if v["total"] else 0,
            "platforms": sorted(v["platforms"]),
            "errors": dict(v["errors"]),
        }
        for k, v in city_stats.items() if v["failed"] > 0
    ], key=lambda x: x["failed"], reverse=True)

    by_series = sorted([
        {
            "series": k,
            "total": v["total"],
            "failed": v["failed"],
            "fail_rate": round(v["failed"] / v["total"] * 100, 1) if v["total"] else 0,
            "platforms": sorted(v["platforms"]),
        }
        for k, v in series_stats.items() if v["failed"] > 0
    ], key=lambda x: x["failed"], reverse=True)

    by_platform = [
        {
            "platform": k,
            "total": v["total"],
            "failed": v["failed"],
            "fail_rate": round(v["failed"] / v["total"] * 100, 1) if v["total"] else 0,
            "errors": dict(v["errors"]),
        }
        for k, v in platform_stats.items() if v["failed"] > 0
    ]

    return {
        "total_failed": len(failed_logs),
        "by_city": by_city[:50],  # 前50个失败最多的城市
        "by_series": by_series,
        "by_platform": by_platform,
    }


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

    # 按平台汇总 API 调用（全量统计，不受 limit 限制）
    all_logs = db.query(ApiCallLog).filter(ApiCallLog.task_id == task_id).all()
    platform_summary = {}
    error_types = {}
    for log in all_logs:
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
        if not log.success and log.error_type:
            error_types[log.error_type] = error_types.get(log.error_type, 0) + 1
    for p, s in platform_summary.items():
        s["avg_ms"] = round(s["total_ms"] / s["total"]) if s["total"] else 0
        s["fail_rate"] = round(s["failed"] / s["total"] * 100, 1) if s["total"] else 0
        del s["total_ms"]

    # API 调用日志（最近200条用于列表展示）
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

    # 城市采集质量：合并采集量 + 失败次数
    city_quality = _build_city_quality(db, task_id)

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
        "city_quality": city_quality,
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

    # 覆盖城市数（最新日期有报价的城市）
    covered_city_count = 0
    if latest_date:
        covered_city_count = db.query(func.count(distinct(Dealer.city))) \
            .join(DealerPrice, DealerPrice.dealer_id == Dealer.id) \
            .filter(DealerPrice.crawl_date == latest_date).scalar() or 0

    # 三平台匹配率
    all_dealers = db.query(func.count(Dealer.id)).scalar() or 0
    three_plat = db.query(func.count(Dealer.id)).filter(
        Dealer.autohome_dealer_id.isnot(None),
        Dealer.dongchedi_dealer_id.isnot(None),
        Dealer.yiche_dealer_id.isnot(None),
    ).scalar() or 0
    three_platform_match_rate = round(three_plat / all_dealers * 100, 1) if all_dealers else 0

    return {
        "total_records": total_records,
        "total_series": total_series,
        "total_dealers": total_dealer_count,
        "total_specs": total_specs,
        "total_cities": total_cities,
        "covered_city_count": covered_city_count,
        "matched_dealers": matched_count,
        "match_rate": match_rate,
        "three_platform_match_rate": three_platform_match_rate,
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


# ========== 采集监控 ==========

@router.get("/crawl/monitor/summary")
def crawl_monitor_summary(task_id: int = None, db: Session = Depends(get_db)):
    """最近一次（或指定）任务的监控指标"""
    if not task_id:
        task = db.query(CrawlTask).filter(CrawlTask.status == "done", CrawlTask.task_type == "full") \
            .order_by(CrawlTask.id.desc()).first()
        if not task:
            return {"error": "无已完成任务"}
        task_id = task.id
    else:
        task = db.query(CrawlTask).filter(CrawlTask.id == task_id).first()

    # 各平台报价数
    platform_counts = {}
    for model, pname in [(AhPrice, "autohome"), (DcdPrice, "dongchedi"), (YcPrice, "yiche")]:
        platform_counts[pname] = db.query(func.count(model.id)).filter(model.task_id == task_id).scalar() or 0
    total_prices = sum(platform_counts.values())

    # 耗时
    duration_sec = None
    if task and task.finished_at and task.created_at:
        duration_sec = int((task.finished_at - task.created_at).total_seconds())

    # 各平台成功率（从 api_call_log，只统计首次尝试）
    platform_stats = {}
    for pname in ["autohome", "dongchedi", "yiche"]:
        total_req = db.query(func.count(ApiCallLog.id)) \
            .filter(ApiCallLog.task_id == task_id, ApiCallLog.platform == pname, ApiCallLog.attempt_num == 1).scalar() or 0
        failed_req = db.query(func.count(ApiCallLog.id)) \
            .filter(ApiCallLog.task_id == task_id, ApiCallLog.platform == pname,
                    ApiCallLog.attempt_num == 1, ApiCallLog.success == False).scalar() or 0
        platform_stats[pname] = {"total": total_req, "failed": failed_req, "success": total_req - failed_req}
    total_requests = sum(s["total"] for s in platform_stats.values())
    total_failed = sum(s["failed"] for s in platform_stats.values())
    success_rate = round((1 - total_failed / total_requests) * 100, 2) if total_requests > 0 else 100

    # 经销商数
    dealer_count = 0
    for model in [AhDealer, DcdDealer, YcDealer]:
        dealer_count += db.query(func.count(model.id)).filter(model.task_id == task_id).scalar() or 0

    # 较上次变化
    prev_task = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full", CrawlTask.id < task_id
    ).order_by(CrawlTask.id.desc()).first()
    prev_total = 0
    if prev_task:
        for model in [AhPrice, DcdPrice, YcPrice]:
            prev_total += db.query(func.count(model.id)).filter(model.task_id == prev_task.id).scalar() or 0

    return {
        "task_id": task_id,
        "total_prices": total_prices,
        "price_delta": total_prices - prev_total if prev_task else None,
        "duration_sec": duration_sec,
        "success_rate": success_rate,
        "dealer_count": dealer_count,
        "platform_stats": platform_stats,
        "platform_counts": platform_counts,
    }


@router.get("/crawl/monitor/city-failures")
def crawl_city_failures(task_id: int, db: Session = Depends(get_db)):
    """按城市聚合失败详情"""
    rows = db.query(
        ApiCallLog.city,
        ApiCallLog.platform,
        func.count(ApiCallLog.id).label("total"),
        func.sum(case((ApiCallLog.success == False, 1), else_=0)).label("failed"),
    ).filter(
        ApiCallLog.task_id == task_id,
        ApiCallLog.city.isnot(None),
        ApiCallLog.attempt_num == 1,
    ).group_by(ApiCallLog.city, ApiCallLog.platform).all()

    error_rows = db.query(
        ApiCallLog.city, ApiCallLog.platform, ApiCallLog.error_type,
        func.count(ApiCallLog.id).label("cnt"),
    ).filter(
        ApiCallLog.task_id == task_id, ApiCallLog.city.isnot(None), ApiCallLog.success == False,
    ).group_by(ApiCallLog.city, ApiCallLog.platform, ApiCallLog.error_type).all()

    city_map = {}
    for r in rows:
        if r.city not in city_map:
            city_map[r.city] = {"city": r.city, "platforms": {}, "total_failed": 0, "total_requests": 0}
        city_map[r.city]["platforms"][r.platform] = {"total": r.total, "failed": r.failed}
        city_map[r.city]["total_failed"] += r.failed
        city_map[r.city]["total_requests"] += r.total

    for r in error_rows:
        if r.city in city_map:
            plat = city_map[r.city]["platforms"].get(r.platform, {})
            errors = plat.setdefault("errors", {})
            errors[r.error_type] = r.cnt

    failed_cities = [v for v in city_map.values() if v["total_failed"] > 0]
    failed_cities.sort(key=lambda x: x["total_failed"], reverse=True)
    total_all = sum(v["total_requests"] for v in city_map.values())
    failed_all = sum(v["total_failed"] for v in city_map.values())

    return {
        "total_cities": len(city_map),
        "failed_cities_count": len(failed_cities),
        "total_requests": total_all,
        "total_failed": failed_all,
        "success_rate": round((1 - failed_all / total_all) * 100, 2) if total_all else 100,
        "cities": failed_cities,
    }


@router.get("/crawl/monitor/request-log")
def crawl_request_log(
    task_id: int, city: str = "", platform: str = "",
    status: str = "fail", page: int = 1, size: int = 20,
    db: Session = Depends(get_db),
):
    """请求级日志（含重试链）"""
    q = db.query(ApiCallLog).filter(ApiCallLog.task_id == task_id)
    if city:
        q = q.filter(ApiCallLog.city == city)
    if platform:
        q = q.filter(ApiCallLog.platform == platform)
    if status == "fail":
        q = q.filter(ApiCallLog.success == False)
    q = q.filter(ApiCallLog.attempt_num == 1)
    total = q.count()
    main_logs = q.order_by(ApiCallLog.id.desc()).offset((page - 1) * size).limit(size).all()

    result = []
    for log in main_logs:
        retries = []
        if log.id:
            retry_rows = db.query(ApiCallLog).filter(
                ApiCallLog.parent_log_id == log.id
            ).order_by(ApiCallLog.attempt_num).all()
            retries = [{"attempt_num": r.attempt_num, "proxy_ip": r.proxy_ip,
                        "error_type": r.error_type, "http_status": r.http_status,
                        "success": r.success, "duration_ms": r.duration_ms} for r in retry_rows]

        result.append({
            "id": log.id, "platform": log.platform, "city": log.city,
            "api_name": log.api_name,
            "request_url_readable": log.request_url_readable,
            "request_params": log.request_params,
            "http_status": log.http_status, "success": log.success,
            "error_type": log.error_type, "error_msg": log.error_msg,
            "duration_ms": log.duration_ms, "proxy_ip": log.proxy_ip,
            "response_body": (log.response_body or "")[:500],
            "created_at": str(log.created_at) if log.created_at else None,
            "retry_chain": [
                {"attempt_num": 1, "proxy_ip": log.proxy_ip, "error_type": log.error_type,
                 "http_status": log.http_status, "success": log.success, "duration_ms": log.duration_ms}
            ] + retries,
        })
    return {"total": total, "page": page, "size": size, "items": result}


@router.get("/crawl/monitor/trend")
def crawl_monitor_trend(db: Session = Depends(get_db)):
    """近10次full任务各平台报价量"""
    tasks = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full"
    ).order_by(CrawlTask.id.desc()).limit(10).all()

    result = []
    for t in reversed(tasks):
        item = {"task_id": t.id, "crawl_date": str(t.created_at.date()) if t.created_at else ""}
        for model, pname in [(AhPrice, "ah_count"), (DcdPrice, "dcd_count"), (YcPrice, "yc_count")]:
            item[pname] = db.query(func.count(model.id)).filter(model.task_id == t.id).scalar() or 0
        result.append(item)
    return result


# ========== 原始数据 ==========

@router.get("/raw/summary")
def raw_summary(task_id: int = None, db: Session = Depends(get_db)):
    """原始数据9格汇总（3平台x3类型）"""
    if not task_id:
        task = db.query(CrawlTask).filter(CrawlTask.status == "done", CrawlTask.task_type == "full") \
            .order_by(CrawlTask.id.desc()).first()
        task_id = task.id if task else None
    if not task_id:
        return {"platforms": {}}

    prev_task = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full", CrawlTask.id < task_id
    ).order_by(CrawlTask.id.desc()).first()

    recent_tasks = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full"
    ).order_by(CrawlTask.id.desc()).limit(5).all()

    PLATFORM_MAP = {
        "autohome": {"spec": AhCarSpec, "dealer": AhDealer, "price": AhPrice},
        "dongchedi": {"spec": DcdCarSpec, "dealer": DcdDealer, "price": DcdPrice},
        "yiche": {"spec": YcCarSpec, "dealer": YcDealer, "price": YcPrice},
    }

    # 各平台价格字段映射
    PRICE_FIELD_MAP = {
        "autohome": ("dealer_price", "guide_price"),
        "dongchedi": ("price", None),
        "yiche": ("price", None),
    }

    result = {}
    for pname, models in PLATFORM_MAP.items():
        pdata = {}
        for dtype, model in models.items():
            count = db.query(func.count(model.id)).filter(model.task_id == task_id).scalar() or 0
            matched_count = _count_matched(db, pname, dtype, task_id)
            extra = {}
            if dtype == "dealer" and hasattr(model, "city"):
                extra["city_count"] = db.query(func.count(distinct(model.city))) \
                    .filter(model.task_id == task_id).scalar() or 0
            if dtype == "spec":
                extra["series_count"] = db.query(func.count(distinct(model.series_id))) \
                    .filter(model.task_id == task_id).scalar() or 0
            if dtype == "price":
                price_field_name, guide_field_name = PRICE_FIELD_MAP[pname]
                price_col = getattr(model, price_field_name)
                guide_col = getattr(model, guide_field_name) if guide_field_name and hasattr(model, guide_field_name) else None
                stats = db.query(func.avg(price_col), func.min(price_col)) \
                    .filter(model.task_id == task_id, price_col > 0).first()
                if stats and stats[0]:
                    extra["avg_price"] = round(float(stats[0]), 2)
                    extra["min_price"] = round(float(stats[1]), 2)
                if guide_col is not None:
                    avg_discount = db.query(func.avg(guide_col - price_col)) \
                        .filter(model.task_id == task_id, price_col > 0, guide_col > 0).scalar()
                    if avg_discount:
                        extra["avg_discount"] = round(float(avg_discount), 2)

            prev_count = 0
            if prev_task:
                prev_count = db.query(func.count(model.id)).filter(model.task_id == prev_task.id).scalar() or 0

            trend = []
            for rt in reversed(recent_tasks):
                trend.append(db.query(func.count(model.id)).filter(model.task_id == rt.id).scalar() or 0)

            pdata[dtype] = {"count": count, "matched_count": matched_count,
                           "delta": count - prev_count if prev_task else None, "trend": trend, **extra}
        result[pname] = pdata
    return {"task_id": task_id, "platforms": result}


@router.get("/origin/list")
def origin_list(
    platform: str = "autohome", type: str = "price",
    city: str = "", series_id: int = 0, crawl_date: str = "",
    matched: str = "", page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    """原始数据列表，支持多维过滤，返回匹配状态"""
    MODEL_MAP = {
        ("autohome", "spec"): AhCarSpec, ("autohome", "dealer"): AhDealer, ("autohome", "price"): AhPrice,
        ("dongchedi", "spec"): DcdCarSpec, ("dongchedi", "dealer"): DcdDealer, ("dongchedi", "price"): DcdPrice,
        ("yiche", "spec"): YcCarSpec, ("yiche", "dealer"): YcDealer, ("yiche", "price"): YcPrice,
    }
    model = MODEL_MAP.get((platform, type))
    if not model:
        return {"error": "invalid platform/type"}

    if not crawl_date:
        task = db.query(CrawlTask).filter(CrawlTask.status == "done", CrawlTask.task_type == "full") \
            .order_by(CrawlTask.id.desc()).first()
        task_id = task.id if task else 0
    else:
        task = db.query(CrawlTask).filter(
            func.date(CrawlTask.created_at) == crawl_date, CrawlTask.status == "done"
        ).order_by(CrawlTask.id.desc()).first()
        task_id = task.id if task else 0

    q = db.query(model).filter(model.task_id == task_id)
    if city and hasattr(model, "city"):
        q = q.filter(model.city == city)
    if series_id and hasattr(model, "series_id"):
        q = q.filter(model.series_id == series_id)

    total = q.count()
    rows = q.order_by(model.id.desc()).offset((page - 1) * size).limit(size).all()

    items = []
    for row in rows:
        d = {c.name: getattr(row, c.name) for c in row.__table__.columns}
        # Convert datetime/date to string for JSON
        for k, v in d.items():
            if hasattr(v, 'isoformat'):
                d[k] = str(v)
        d["matched_spec_id"] = _reverse_match_spec(db, platform, row)
        d["matched_dealer_id"] = _reverse_match_dealer(db, platform, row)
        items.append(d)

    if matched == "true":
        items = [i for i in items if i.get("matched_dealer_id") or i.get("matched_spec_id")]
    elif matched == "false":
        items = [i for i in items if not i.get("matched_dealer_id") and not i.get("matched_spec_id")]

    return {"total": total, "page": page, "size": size, "task_id": task_id, "items": items}


# ========== 报价查询 ==========

@router.get("/prices")
def price_list(
    city: str = "", series_id: int = 0, source: str = "",
    crawl_date: str = "", price_min: float = 0, price_max: float = 0,
    page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    q = db.query(DealerPrice, Dealer.city, Dealer.name.label("dealer_name")) \
        .join(Dealer, DealerPrice.dealer_id == Dealer.id)

    if not crawl_date:
        latest = db.query(func.max(DealerPrice.crawl_date)).scalar()
        crawl_date = str(latest) if latest else ""
    if crawl_date:
        q = q.filter(DealerPrice.crawl_date == crawl_date)
    if city:
        q = q.filter(Dealer.city == city)
    if series_id:
        q = q.filter(DealerPrice.series_id == series_id)
    if source:
        q = q.filter(DealerPrice.source == source)
    if price_min > 0:
        q = q.filter(DealerPrice.dealer_price >= price_min)
    if price_max > 0:
        q = q.filter(DealerPrice.dealer_price <= price_max)

    total = q.count()
    agg = q.with_entities(
        func.avg(DealerPrice.dealer_price),
        func.min(DealerPrice.dealer_price),
        func.max(DealerPrice.dealer_price)
    ).first()
    summary = {
        "total": total,
        "avg_price": round(float(agg[0]), 2) if agg and agg[0] else 0,
        "min_price": round(float(agg[1]), 2) if agg and agg[1] else 0,
        "max_price": round(float(agg[2]), 2) if agg and agg[2] else 0,
    }

    rows = q.order_by(DealerPrice.id.desc()).offset((page - 1) * size).limit(size).all()
    items = []
    for dp, dp_city, dealer_name in rows:
        spec = db.query(CarSpec).filter(CarSpec.id == dp.spec_id).first() if dp.spec_id else None
        series = db.query(CarSeries).filter(CarSeries.id == dp.series_id).first() if dp.series_id else None
        items.append({
            "id": dp.id,
            "city": dp_city,
            "series_name": series.name if series else "",
            "spec_name": spec.name if spec else "",
            "dealer_name": dealer_name,
            "dealer_id": dp.dealer_id,
            "spec_id": dp.spec_id,
            "price": dp.dealer_price,
            "guide_price": spec.guide_price if spec else None,
            "discount": round(spec.guide_price - dp.dealer_price, 2) if spec and spec.guide_price and dp.dealer_price else None,
            "source": dp.source,
            "crawl_date": str(dp.crawl_date),
        })
    return {"summary": summary, "page": page, "size": size, "items": items}


@router.get("/prices/history")
def price_history(spec_id: int, dealer_id: int, db: Session = Depends(get_db)):
    """指定spec+dealer的历史报价"""
    tasks = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full"
    ).order_by(CrawlTask.id.desc()).limit(10).all()
    result = []
    for t in reversed(tasks):
        prices = db.query(DealerPrice).filter(
            DealerPrice.spec_id == spec_id,
            DealerPrice.dealer_id == dealer_id,
            DealerPrice.crawl_date == func.date(t.created_at),
        ).all()
        for p in prices:
            result.append({
                "crawl_date": str(p.crawl_date),
                "task_id": t.id,
                "source": p.source,
                "price": p.dealer_price,
            })
    return result


@router.get("/prices/cross-platform")
def price_cross_platform(spec_id: int, city: str, db: Session = Depends(get_db)):
    """同spec同城市三平台当前报价对比"""
    latest = db.query(func.max(DealerPrice.crawl_date)).scalar()
    if not latest:
        return []
    rows = db.query(DealerPrice, Dealer.name.label("dealer_name")) \
        .join(Dealer, DealerPrice.dealer_id == Dealer.id) \
        .filter(DealerPrice.spec_id == spec_id, DealerPrice.crawl_date == latest, Dealer.city == city).all()
    return [{"source": dp.source, "dealer_name": dn, "price": dp.dealer_price, "crawl_date": str(dp.crawl_date)}
            for dp, dn in rows]
