import asyncio
import json
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import func, distinct, case, text
from app.database import get_db, SessionLocal
from app.models import (
    CrawlTask, CarSeries, CarSpec, Dealer, DealerPrice, City,
    AhCarSpec, AhDealer, DcdCarSpec, DcdDealer,
    YcCarSpec, YcDealer, ApiCallLog,
)
from app.orchestrator import run_specs, run_dealers, run_prices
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
        ("dongchedi", "spec"): (DcdCarSpec, "dcd_car_id", CarSpec, "dongchedi_car_id"),
        ("dongchedi", "dealer"): (DcdDealer, "dcd_dealer_id", Dealer, "dongchedi_dealer_id"),
        ("yiche", "spec"): (YcCarSpec, "yc_car_id", CarSpec, "yiche_car_id"),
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
    plat_id_fields = {"autohome": "ah_spec_id", "dongchedi": "dcd_car_id", "yiche": "yc_car_id"}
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
        task_type="specs",
        status="pending",
    )
    db.add(auto_task)
    db.commit()
    db.refresh(auto_task)
    asyncio.create_task(run_specs(auto_task.id, SessionLocal, ["autohome", "dongchedi", "yiche"]))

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
    """经销商统计概览（单条SQL条件聚合）"""
    row = db.query(
        func.count(Dealer.id).label("total"),
        func.sum(case((Dealer.match_status == "unmatched", 1), else_=0)).label("unmatched"),
        func.sum(case((Dealer.match_status == "auto_matched", 1), else_=0)).label("auto_matched"),
        func.sum(case((Dealer.match_status == "manual_matched", 1), else_=0)).label("manual_matched"),
        func.sum(case((Dealer.autohome_dealer_id.isnot(None), 1), else_=0)).label("has_autohome"),
        func.sum(case((Dealer.dongchedi_dealer_id.isnot(None), 1), else_=0)).label("has_dongchedi"),
        func.sum(case((Dealer.yiche_dealer_id.isnot(None), 1), else_=0)).label("has_yiche"),
    ).filter(Dealer.is_active == True).first()
    return {
        "total": int(row.total or 0),
        "unmatched": int(row.unmatched or 0),
        "auto_matched": int(row.auto_matched or 0),
        "manual_matched": int(row.manual_matched or 0),
        "has_autohome": int(row.has_autohome or 0),
        "has_dongchedi": int(row.has_dongchedi or 0),
        "has_yiche": int(row.has_yiche or 0),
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
    """匹配工作台进度：按城市统计未完全匹配（<3个平台ID）的 unified dealer 数量（纯SQL聚合）"""
    rows = db.execute(text("""
        SELECT city,
               COUNT(*) AS total,
               SUM(CASE WHEN (
                   (autohome_dealer_id IS NOT NULL) +
                   (dongchedi_dealer_id IS NOT NULL) +
                   (yiche_dealer_id IS NOT NULL)
               ) < 3 THEN 1 ELSE 0 END) AS pending
        FROM dealer
        WHERE is_active = 1 AND city IS NOT NULL AND city != ''
        GROUP BY city
        ORDER BY pending DESC, city
    """)).fetchall()
    return [{"city": r[0], "pending": int(r[2]), "total": int(r[1])} for r in rows]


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

@router.post("/crawl/specs")
async def start_crawl_specs(
    series_names: str = "", sources: str = "autohome,dongchedi,yiche",
    scope: str = "all", db: Session = Depends(get_db),
):
    """启动车型采集"""
    source_list = [s.strip() for s in sources.split(",") if s.strip()]
    names = [n.strip() for n in series_names.split(",") if n.strip()]
    if scope == "multi" and not names:
        return {"error": "请至少选择一个车系"}
    display_name = "全量" if scope == "all" else ",".join(names)
    series_id = None
    if scope == "multi" and len(names) == 1:
        s = db.query(CarSeries).filter(CarSeries.name == names[0]).first()
        if s:
            series_id = s.id
    task = CrawlTask(
        series_name=display_name, series_id=series_id,
        source=",".join(source_list), scope=scope, task_type="specs",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    asyncio.create_task(run_specs(task.id, SessionLocal, source_list))
    return {"task_id": task.id, "message": f"已启动「{display_name}」车型采集"}


@router.post("/crawl/dealers")
async def start_crawl_dealers(
    series_names: str = "", sources: str = "autohome,dongchedi,yiche",
    scope: str = "all", db: Session = Depends(get_db),
):
    """启动经销商采集"""
    source_list = [s.strip() for s in sources.split(",") if s.strip()]
    names = [n.strip() for n in series_names.split(",") if n.strip()]
    if scope == "multi" and not names:
        return {"error": "请至少选择一个车系"}
    display_name = "全量" if scope == "all" else ",".join(names)
    series_id = None
    if scope == "multi" and len(names) == 1:
        s = db.query(CarSeries).filter(CarSeries.name == names[0]).first()
        if s:
            series_id = s.id
    task = CrawlTask(
        series_name=display_name, series_id=series_id,
        source=",".join(source_list), scope=scope, task_type="dealers",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    asyncio.create_task(run_dealers(task.id, SessionLocal, source_list))
    return {"task_id": task.id, "message": f"已启动「{display_name}」经销商采集"}


@router.post("/crawl/prices")
async def start_crawl_prices(
    series_names: str = "", sources: str = "autohome,dongchedi,yiche",
    scope: str = "all", db: Session = Depends(get_db),
):
    """启动报价采集"""
    source_list = [s.strip() for s in sources.split(",") if s.strip()]
    names = [n.strip() for n in series_names.split(",") if n.strip()]
    if scope == "multi" and not names:
        return {"error": "请至少选择一个车系"}
    display_name = "全量" if scope == "all" else ",".join(names)
    series_id = None
    if scope == "multi" and len(names) == 1:
        s = db.query(CarSeries).filter(CarSeries.name == names[0]).first()
        if s:
            series_id = s.id
    task = CrawlTask(
        series_name=display_name, series_id=series_id,
        source=",".join(source_list), scope=scope, task_type="prices",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    asyncio.create_task(run_prices(task.id, SessionLocal, source_list))
    return {"task_id": task.id, "message": f"已启动「{display_name}」报价采集"}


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

    # 按平台汇总 API 调用（纯SQL聚合，不加载response_body到内存）
    plat_rows = db.execute(text("""
        SELECT platform,
               COUNT(*) AS total,
               SUM(success) AS success_count,
               COUNT(*) - SUM(success) AS fail_count,
               ROUND(AVG(duration_ms)) AS avg_ms
        FROM api_call_log WHERE task_id = :tid
        GROUP BY platform
    """), {"tid": task_id}).fetchall()
    platform_summary = {}
    for r in plat_rows:
        total_val = int(r[1])
        fail_val = int(r[3])
        platform_summary[r[0]] = {
            "total": total_val, "success": int(r[2]), "failed": fail_val,
            "avg_ms": int(r[4] or 0),
            "fail_rate": round(fail_val / total_val * 100, 1) if total_val else 0,
        }

    # 错误类型统计
    err_rows = db.execute(text("""
        SELECT error_type, COUNT(*) AS cnt
        FROM api_call_log
        WHERE task_id = :tid AND success = 0 AND error_type IS NOT NULL
        GROUP BY error_type
    """), {"tid": task_id}).fetchall()
    error_types = {r[0]: int(r[1]) for r in err_rows}

    # 按城市聚合失败率（仅prices接口，用于排查空数据城市）
    city_rows = db.execute(text("""
        SELECT city,
               COUNT(*) AS total,
               SUM(success) AS ok,
               COUNT(*) - SUM(success) AS fail,
               ROUND((COUNT(*) - SUM(success)) / COUNT(*) * 100, 1) AS fail_rate
        FROM api_call_log
        WHERE task_id = :tid AND api_name = 'prices' AND city IS NOT NULL AND city != ''
        GROUP BY city
        HAVING fail > 0
        ORDER BY fail_rate DESC, fail DESC
    """), {"tid": task_id}).fetchall()
    city_failures = [
        {"city": r[0], "total": r[1], "success": int(r[2]), "failed": int(r[3]), "fail_rate": float(r[4])}
        for r in city_rows
    ]

    duration_sec = None
    if task.created_at and task.finished_at:
        duration_sec = int((task.finished_at - task.created_at).total_seconds())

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
        "duration_sec": duration_sec,
        "platform_summary": platform_summary,
        "city_failures": city_failures,
    }


@router.get("/crawl/fail-logs/{task_id}")
def crawl_fail_logs(
    task_id: int,
    city: str = "",
    platform: str = "",
    page: int = 1,
    size: int = 50,
    db: Session = Depends(get_db),
):
    """任务失败请求明细"""
    q = db.query(ApiCallLog).filter(ApiCallLog.task_id == task_id, ApiCallLog.success == False)
    if city:
        q = q.filter(ApiCallLog.city == city)
    if platform:
        q = q.filter(ApiCallLog.platform == platform)

    total = q.count()
    rows = q.order_by(ApiCallLog.created_at.desc()).offset((page - 1) * size).limit(size).all()

    # 查车系名称映射
    series_ids = list(set(r.series_id for r in rows if r.series_id))
    series_map = {}
    if series_ids:
        for s in db.query(CarSeries).filter(CarSeries.id.in_(series_ids)).all():
            series_map[s.id] = s.name

    return {
        "total": total,
        "items": [
            {
                "id": log.id,
                "city": log.city or "",
                "platform": log.platform,
                "api_name": log.api_name,
                "series_name": series_map.get(log.series_id, ""),
                "error_type": log.error_type or "",
                "error_msg": log.error_msg or "",
                "http_status": log.http_status,
                "duration_ms": log.duration_ms,
                "attempt_num": log.attempt_num or 1,
                "proxy_ip": log.proxy_ip or "",
                "request_url": log.request_url_readable or log.request_url or "",
                "created_at": str(log.created_at) if log.created_at else None,
            }
            for log in rows
        ],
    }


# ========== 近7天采集趋势 ==========

@router.get("/crawl/monitor/trend")
def crawl_trend(db: Session = Depends(get_db)):
    """近7天每天各平台报价数"""
    rows = db.execute(text("""
        SELECT crawl_date,
               SUM(CASE WHEN source='autohome' THEN 1 ELSE 0 END) AS ah_count,
               SUM(CASE WHEN source='dongchedi' THEN 1 ELSE 0 END) AS dcd_count,
               SUM(CASE WHEN source='yiche' THEN 1 ELSE 0 END) AS yc_count
        FROM dealer_price
        WHERE crawl_date >= DATE_SUB(CURDATE(), INTERVAL 7 DAY)
        GROUP BY crawl_date ORDER BY crawl_date
    """)).fetchall()
    return [
        {"crawl_date": str(r[0]), "ah_count": r[1], "dcd_count": r[2], "yc_count": r[3]}
        for r in rows
    ]


# ========== 统计 ==========

@router.get("/stats/overview")
def stats_overview(db: Session = Depends(get_db)):
    """数据概览统计（合并为少量SQL）"""
    # SQL1: dealer_price 聚合（1条SQL替代5次查询）
    dp_row = db.execute(text("""
        SELECT COUNT(*) AS total_records,
               COUNT(DISTINCT series_id) AS total_series,
               COUNT(DISTINCT dealer_id) AS total_dealers,
               MAX(crawl_date) AS latest_date,
               SUM(CASE WHEN source='autohome' THEN 1 ELSE 0 END) AS ah_count,
               SUM(CASE WHEN source='dongchedi' THEN 1 ELSE 0 END) AS dcd_count,
               SUM(CASE WHEN source='yiche' THEN 1 ELSE 0 END) AS yc_count,
               SUM(CASE WHEN price_level='reference' THEN 1 ELSE 0 END) AS ref_count
        FROM dealer_price WHERE price_level = 'dealer' OR price_level = 'reference'
    """)).first()
    # dealer级别的统计（排除reference行）
    dp_dealer_row = db.execute(text("""
        SELECT COUNT(*) AS total_records,
               COUNT(DISTINCT series_id) AS total_series,
               COUNT(DISTINCT dealer_id) AS total_dealers,
               MAX(crawl_date) AS latest_date
        FROM dealer_price WHERE price_level = 'dealer'
    """)).first()
    total_records = int(dp_dealer_row[0] or 0)
    total_series = int(dp_dealer_row[1] or 0)
    total_dealers_in_price = int(dp_dealer_row[2] or 0)
    latest_date = dp_dealer_row[3]
    source_map = {}
    if dp_row[4]: source_map["autohome"] = int(dp_row[4])
    if dp_row[5]: source_map["dongchedi"] = int(dp_row[5])
    if dp_row[6]: source_map["yiche"] = int(dp_row[6])
    ref_count = int(dp_row[7] or 0)

    # SQL2: dealer表 + city表 + car_spec表（1条SQL替代6次查询）
    misc_row = db.execute(text("""
        SELECT
            (SELECT COUNT(*) FROM dealer WHERE is_active = 1) AS total_dealer_count,
            (SELECT COUNT(*) FROM dealer WHERE is_active = 1 AND match_status != 'unmatched') AS matched_count,
            (SELECT COUNT(*) FROM dealer WHERE autohome_dealer_id IS NOT NULL
                AND dongchedi_dealer_id IS NOT NULL AND yiche_dealer_id IS NOT NULL) AS three_plat,
            (SELECT COUNT(*) FROM dealer) AS all_dealers,
            (SELECT COUNT(*) FROM city WHERE is_active = 1) AS total_cities,
            (SELECT COUNT(*) FROM car_spec) AS total_specs
    """)).first()
    total_dealer_count = int(misc_row[0] or 0)
    matched_count = int(misc_row[1] or 0)
    three_plat = int(misc_row[2] or 0)
    all_dealers = int(misc_row[3] or 0)
    total_cities = int(misc_row[4] or 0)
    total_specs = int(misc_row[5] or 0)
    match_rate = round(matched_count / total_dealer_count * 100, 1) if total_dealer_count > 0 else 0
    three_platform_match_rate = round(three_plat / all_dealers * 100, 1) if all_dealers else 0

    # SQL3: 覆盖城市数（仅当有数据时）
    covered_city_count = 0
    if latest_date:
        covered_city_count = db.execute(text("""
            SELECT COUNT(DISTINCT d.city)
            FROM dealer_price dp JOIN dealer d ON dp.dealer_id = d.id
            WHERE dp.crawl_date = :dt
        """), {"dt": str(latest_date)}).scalar() or 0

    return {
        "total_records": total_records,
        "total_series": total_series,
        "total_dealers": total_dealer_count,
        "total_specs": total_specs,
        "total_cities": total_cities,
        "covered_city_count": int(covered_city_count),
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
        },
        "dongchedi": {
            "spec": _count(DcdCarSpec, DcdCarSpec.is_active == True),
            "dealer": _count(DcdDealer),
        },
        "yiche": {
            "spec": _count(YcCarSpec, YcCarSpec.is_active == True),
            "dealer": _count(YcDealer),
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
        else:  # price（已删除）
            return {"task_id": task_id, "total": 0, "data": []}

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
        else:  # price（已删除）
            return {"task_id": task_id, "total": 0, "data": []}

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
        else:  # price（已删除）
            return {"task_id": task_id, "total": 0, "data": []}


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


@router.get("/proxy/status")
def proxy_status():
    """获取代理池当前状态"""
    from app.scrapers.base import get_proxy_status
    return get_proxy_status()


# ========== 原始数据 ==========

@router.get("/raw/tasks")
def raw_task_list(db: Session = Depends(get_db)):
    """返回有原始数据的任务列表，供下拉筛选（批量统计替代逐任务COUNT）"""
    tasks = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type.in_(["full", "specs", "dealers", "prices"])
    ).order_by(CrawlTask.id.desc()).limit(20).all()
    if not tasks:
        return []

    task_ids = [t.id for t in tasks]
    tid_list = ",".join(str(tid) for tid in task_ids)

    # 一条SQL统计所有任务的三平台spec+dealer总数
    count_rows = db.execute(text(f"""
        SELECT task_id, SUM(cnt) AS total FROM (
            SELECT task_id, COUNT(*) AS cnt FROM origin_ah_spec WHERE task_id IN ({tid_list}) GROUP BY task_id
            UNION ALL
            SELECT task_id, COUNT(*) FROM origin_ah_dealer WHERE task_id IN ({tid_list}) GROUP BY task_id
            UNION ALL
            SELECT task_id, COUNT(*) FROM origin_dcd_spec WHERE task_id IN ({tid_list}) GROUP BY task_id
            UNION ALL
            SELECT task_id, COUNT(*) FROM origin_dcd_dealer WHERE task_id IN ({tid_list}) GROUP BY task_id
            UNION ALL
            SELECT task_id, COUNT(*) FROM origin_yc_spec WHERE task_id IN ({tid_list}) GROUP BY task_id
            UNION ALL
            SELECT task_id, COUNT(*) FROM origin_yc_dealer WHERE task_id IN ({tid_list}) GROUP BY task_id
        ) t GROUP BY task_id
    """)).fetchall()
    count_map = {int(r[0]): int(r[1]) for r in count_rows}

    result = []
    for t in tasks:
        count = count_map.get(t.id, 0)
        result.append({
            "task_id": t.id,
            "label": f"#{t.id} {str(t.created_at)[:16]}" + (f" ({count}条)" if count else " (无数据)"),
            "created_at": str(t.created_at)[:16] if t.created_at else None,
            "count": count,
        })
    return result


@router.get("/raw/summary")
def raw_summary(task_id: int = None, db: Session = Depends(get_db)):
    """原始数据9格汇总（3平台x3类型）"""
    if not task_id:
        task = db.query(CrawlTask).filter(CrawlTask.status == "done", CrawlTask.task_type.in_(["full", "specs", "dealers", "prices"])) \
            .order_by(CrawlTask.id.desc()).first()
        task_id = task.id if task else None
    if not task_id:
        return {"platforms": {}}

    prev_task = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type.in_(["full", "specs", "dealers", "prices"]), CrawlTask.id < task_id
    ).order_by(CrawlTask.id.desc()).first()

    recent_tasks = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type.in_(["full", "specs", "dealers", "prices"])
    ).order_by(CrawlTask.id.desc()).limit(5).all()
    recent_ids = [rt.id for rt in reversed(recent_tasks)]

    # 单条SQL批量统计所有9个origin表的count（当前+上一次+趋势任务）
    all_task_ids = [task_id]
    if prev_task:
        all_task_ids.append(prev_task.id)
    all_task_ids.extend([rid for rid in recent_ids if rid not in all_task_ids])
    tid_list = ",".join(str(t) for t in all_task_ids)

    # 批量count: 6个表 × N个task_id，一次性查完
    count_sql = f"""
        SELECT 'ah_spec' AS tbl, task_id, COUNT(*) AS cnt, COUNT(DISTINCT series_id) AS dim1, 0 AS dim2
        FROM origin_ah_spec WHERE task_id IN ({tid_list}) GROUP BY task_id
        UNION ALL
        SELECT 'ah_dealer', task_id, COUNT(*), COUNT(DISTINCT city), 0
        FROM origin_ah_dealer WHERE task_id IN ({tid_list}) GROUP BY task_id
        UNION ALL
        SELECT 'dcd_spec', task_id, COUNT(*), COUNT(DISTINCT series_id), 0
        FROM origin_dcd_spec WHERE task_id IN ({tid_list}) GROUP BY task_id
        UNION ALL
        SELECT 'dcd_dealer', task_id, COUNT(*), COUNT(DISTINCT city), 0
        FROM origin_dcd_dealer WHERE task_id IN ({tid_list}) GROUP BY task_id
        UNION ALL
        SELECT 'yc_spec', task_id, COUNT(*), COUNT(DISTINCT series_id), 0
        FROM origin_yc_spec WHERE task_id IN ({tid_list}) GROUP BY task_id
        UNION ALL
        SELECT 'yc_dealer', task_id, COUNT(*), COUNT(DISTINCT city), 0
        FROM origin_yc_dealer WHERE task_id IN ({tid_list}) GROUP BY task_id
    """
    count_rows = db.execute(text(count_sql)).fetchall()
    # {(tbl, task_id): (count, dim1, dim2)}
    count_map = {}
    for r in count_rows:
        count_map[(r[0], int(r[1]))] = (int(r[2]), int(r[3]), int(r[4]))

    # matched_count（9次子查询合并为3条）
    matched_counts = {}
    for pname, configs in [
        ("autohome", [
            ("spec", "origin_ah_spec", "ah_spec_id", "car_spec", "autohome_spec_id"),
            ("dealer", "origin_ah_dealer", "ah_dealer_id", "dealer", "autohome_dealer_id"),
        ]),
        ("dongchedi", [
            ("spec", "origin_dcd_spec", "dcd_car_id", "car_spec", "dongchedi_car_id"),
            ("dealer", "origin_dcd_dealer", "dcd_dealer_id", "dealer", "dongchedi_dealer_id"),
        ]),
        ("yiche", [
            ("spec", "origin_yc_spec", "yc_car_id", "car_spec", "yiche_car_id"),
            ("dealer", "origin_yc_dealer", "yc_dealer_id", "dealer", "yiche_dealer_id"),
        ]),
    ]:
        for dtype, origin_tbl, origin_col, unified_tbl, unified_col in configs:
            sql = f"""
                SELECT COUNT(*) FROM {unified_tbl}
                WHERE {unified_col} IN (
                    SELECT {origin_col} FROM {origin_tbl} WHERE task_id = :tid
                )
            """
            mc = db.execute(text(sql), {"tid": task_id}).scalar() or 0
            matched_counts[(pname, dtype)] = mc

    TBL_KEY = {
        "autohome": {"spec": "ah_spec", "dealer": "ah_dealer"},
        "dongchedi": {"spec": "dcd_spec", "dealer": "dcd_dealer"},
        "yiche": {"spec": "yc_spec", "dealer": "yc_dealer"},
    }

    result = {}
    for pname in ["autohome", "dongchedi", "yiche"]:
        pdata = {}
        for dtype in ["spec", "dealer"]:
            tbl_key = TBL_KEY[pname][dtype]
            count, dim1, dim2 = count_map.get((tbl_key, task_id), (0, 0, 0))
            prev_count = count_map.get((tbl_key, prev_task.id), (0, 0, 0))[0] if prev_task else 0
            trend = [count_map.get((tbl_key, tid), (0, 0, 0))[0] for tid in recent_ids]

            extra = {}
            if dtype == "dealer":
                extra["city_count"] = dim1
            if dtype == "spec":
                extra["series_count"] = dim1

            mc = matched_counts.get((pname, dtype), 0)
            pdata[dtype] = {
                "count": count, "matched_count": mc,
                "delta": count - prev_count if prev_task else None,
                "trend": trend, **extra,
            }
        result[pname] = pdata
    return {"task_id": task_id, "platforms": result}


@router.get("/origin/list")
def origin_list(
    platform: str = "autohome", type: str = "price",
    task_id: int = 0, city: str = "", series_id: int = 0, crawl_date: str = "",
    matched: str = "", search: str = "", page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    """原始数据列表，支持多维过滤，返回匹配状态和关联名称"""
    MODEL_MAP = {
        ("autohome", "spec"): AhCarSpec, ("autohome", "dealer"): AhDealer,
        ("dongchedi", "spec"): DcdCarSpec, ("dongchedi", "dealer"): DcdDealer,
        ("yiche", "spec"): YcCarSpec, ("yiche", "dealer"): YcDealer,
    }
    model = MODEL_MAP.get((platform, type))
    if not model:
        return {"error": "invalid platform/type"}

    if not task_id:
        if not crawl_date:
            task = db.query(CrawlTask).filter(CrawlTask.status == "done", CrawlTask.task_type.in_(["full", "specs", "dealers", "prices"])) \
                .order_by(CrawlTask.id.desc()).first()
            task_id = task.id if task else 0
        else:
            task = db.query(CrawlTask).filter(
                func.date(CrawlTask.created_at) == crawl_date, CrawlTask.status == "done"
            ).order_by(CrawlTask.id.desc()).first()
            task_id = task.id if task else 0

    q = db.query(model).filter(model.task_id == task_id)
    if city:
        if hasattr(model, "city"):
            q = q.filter(model.city == city)
        elif hasattr(model, "city_name"):
            q = q.filter(model.city_name == city)
    if series_id and hasattr(model, "series_id"):
        q = q.filter(model.series_id == series_id)
    if search and hasattr(model, "name"):
        q = q.filter(model.name.like(f"%{search}%"))

    total = q.count()
    rows = q.order_by(model.id.desc()).offset((page - 1) * size).limit(size).all()

    # 预加载关联名称（车系、车型、经销商、城市）
    series_ids = list(set(getattr(r, "series_id", None) for r in rows if getattr(r, "series_id", None)))
    series_map = {}
    if series_ids:
        for s in db.query(CarSeries).filter(CarSeries.id.in_(series_ids)).all():
            series_map[s.id] = s.name

    # 批量预加载 matched ID（替代逐行 N+1 查询）
    UNIFIED_SPEC_FIELD = {"autohome": "autohome_spec_id", "dongchedi": "dongchedi_car_id", "yiche": "yiche_car_id"}
    UNIFIED_DEALER_FIELD = {"autohome": "autohome_dealer_id", "dongchedi": "dongchedi_dealer_id", "yiche": "yiche_dealer_id"}
    PLAT_SPEC_ID = {"autohome": "ah_spec_id", "dongchedi": "dcd_car_id", "yiche": "yc_car_id"}
    PLAT_DEALER_ID = {"autohome": "ah_dealer_id", "dongchedi": "dcd_dealer_id", "yiche": "yc_dealer_id"}

    matched_spec_map = {}
    spec_pid_field = PLAT_SPEC_ID.get(platform)
    unified_spec_field = UNIFIED_SPEC_FIELD.get(platform)
    if spec_pid_field and unified_spec_field:
        spec_pids = list(set(getattr(r, spec_pid_field, None) for r in rows if getattr(r, spec_pid_field, None)))
        if spec_pids:
            unified_col = getattr(CarSpec, unified_spec_field)
            for s in db.query(CarSpec.id, unified_col).filter(unified_col.in_(spec_pids)).all():
                matched_spec_map[s[1]] = s[0]

    matched_dealer_map = {}
    dealer_pid_field = PLAT_DEALER_ID.get(platform)
    unified_dealer_field = UNIFIED_DEALER_FIELD.get(platform)
    if dealer_pid_field and unified_dealer_field:
        dealer_pids = list(set(getattr(r, dealer_pid_field, None) for r in rows if getattr(r, dealer_pid_field, None)))
        if dealer_pids:
            unified_col = getattr(Dealer, unified_dealer_field)
            for d in db.query(Dealer.id, unified_col).filter(unified_col.in_([str(p) for p in dealer_pids])).all():
                matched_dealer_map[d[1]] = d[0]

    items = []
    for row in rows:
        d = {c.name: getattr(row, c.name) for c in row.__table__.columns}
        for k, v in d.items():
            if hasattr(v, 'isoformat'):
                d[k] = str(v)
        d["series_name"] = series_map.get(d.get("series_id"), "")
        # 批量查找的 matched ID
        pid_spec = getattr(row, spec_pid_field, None) if spec_pid_field else None
        pid_dealer = getattr(row, dealer_pid_field, None) if dealer_pid_field else None
        d["matched_spec_id"] = matched_spec_map.get(pid_spec) if pid_spec else None
        d["matched_dealer_id"] = matched_dealer_map.get(str(pid_dealer)) if pid_dealer else None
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

    # 批量预加载 spec 和 series（替代逐行N+1查询）
    spec_ids = list(set(dp.spec_id for dp, _, _ in rows if dp.spec_id))
    series_ids = list(set(dp.series_id for dp, _, _ in rows if dp.series_id))
    spec_map = {}
    if spec_ids:
        for sp in db.query(CarSpec).filter(CarSpec.id.in_(spec_ids)).all():
            spec_map[sp.id] = sp
    series_map = {}
    if series_ids:
        for s in db.query(CarSeries).filter(CarSeries.id.in_(series_ids)).all():
            series_map[s.id] = s

    items = []
    for dp, dp_city, dealer_name in rows:
        spec = spec_map.get(dp.spec_id)
        series = series_map.get(dp.series_id)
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
    """指定spec+dealer的历史报价（单条SQL替代逐任务查询）"""
    rows = db.query(DealerPrice).filter(
        DealerPrice.spec_id == spec_id,
        DealerPrice.dealer_id == dealer_id,
    ).order_by(DealerPrice.crawl_date.asc()).all()
    return [
        {"crawl_date": str(p.crawl_date), "source": p.source, "price": p.dealer_price}
        for p in rows
    ]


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
