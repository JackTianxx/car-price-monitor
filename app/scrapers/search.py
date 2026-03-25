import json
import asyncio
import random
import logging
import time as _time
import urllib.parse
import httpx
from app.scrapers.base import safe_request, AUTOHOME_HEADERS, DONGCHEDI_HEADERS, DONGCHEDI_AID

logger = logging.getLogger(__name__)


async def autohome_search_series(client: httpx.AsyncClient, name: str) -> int | None:
    """汽车之家: 通过搜索接口查找车系ID"""
    import uuid as _uuid
    ext = json.dumps({
        "plat": "pc", "pf": "h5", "q": name,
        "offset": 0, "size": 1, "cityid": 420100,
        "version": "1.0.3", "box_count": 0,
    }, ensure_ascii=False)
    url = (
        f"https://sou.api.autohome.com.cn/v1/search"
        f"?uuid={_uuid.uuid4()}&source=pc"
        f"&q={urllib.parse.quote(name)}"
        f"&query_sub_type=1&pid=90300023&offset=0&size=1&page=1"
        f"&ext={urllib.parse.quote(ext)}"
    )
    resp = await safe_request(client, url, {
        "Referer": "https://sou.autohome.com.cn/",
    }, platform="autohome", timeout=10)
    if not resp:
        return None
    try:
        data = resp.json()
        sid = data.get("result", {}).get("other", {}).get("series_id")
        return sid if sid else None
    except Exception:
        return None


async def yiche_search_series(client: httpx.AsyncClient, name: str) -> dict | None:
    """易车网: 通过搜索联想接口查找车系ID和slug，返回 {id, slug} 或 None"""
    param = json.dumps({"keyword": name}, ensure_ascii=False)
    url = (
        f"https://mapi.yiche.com/web_app/api/v1/search/suggest"
        f"?t={int(_time.time() * 1000)}&sign=&devid=&uid="
        f"&ver=guanwangPC&cid=508"
        f"&param={urllib.parse.quote(param)}"
    )
    resp = await safe_request(client, url, {
        "Referer": "https://www.yiche.com/",
    }, platform="yiche", timeout=10)
    if not resp:
        return None
    try:
        data = resp.json()
        items = data.get("data", [])
        if not items:
            return None
        first = items[0]
        return {"id": first["id"], "slug": first.get("allSpell", "")}
    except Exception:
        return None


async def dongchedi_search_series(client: httpx.AsyncClient, name: str) -> int | None:
    """懂车帝: 搜索车系ID"""
    encoded = urllib.parse.quote(name)
    url = (
        f"https://www.dongchedi.com/motor/searchapi/search_content/"
        f"?keyword={encoded}&offset=0&count=5&cur_tab=1"
        f"&city_name=%E5%8C%97%E4%BA%AC&motor_source=pc&format=json"
    )
    resp = await safe_request(client, url, DONGCHEDI_HEADERS, timeout=10, platform="dongchedi")
    if not resp:
        return None
    try:
        data = resp.json()
        items = data.get("data", [])
        if isinstance(items, list):
            for item in items:
                sid = item.get("series_id")
                if sid:
                    return sid
    except Exception:
        pass
    return None


async def discover_all_platform_ids(db_session=None, force: bool = False) -> dict:
    """三平台统一自动发现：按车系名称搜索，无需品牌映射配置。force=True时重新发现所有ID"""
    from app.database import SessionLocal
    from app.models import CarSeries

    db = db_session or SessionLocal()
    own_db = db_session is None
    try:
        series_list = db.query(CarSeries).filter(CarSeries.is_active == True).all()
        fixed_records = []

        async with httpx.AsyncClient() as client:
            for s in series_list:
                changes = {}

                # 汽车之家 - 搜索
                if force or not s.autohome_id:
                    ah_id = await autohome_search_series(client, s.name)
                    if ah_id and ah_id != s.autohome_id:
                        changes["autohome_id"] = (s.autohome_id, ah_id)
                        s.autohome_id = ah_id
                        logger.info(f"[AutoDiscover] 汽车之家 {s.name} → {ah_id}")
                    await asyncio.sleep(random.uniform(0.3, 0.6))

                # 懂车帝 - 搜索
                if force or not s.dongchedi_id:
                    dcd_id = await dongchedi_search_series(client, s.name)
                    if dcd_id and dcd_id != s.dongchedi_id:
                        changes["dongchedi_id"] = (s.dongchedi_id, dcd_id)
                        s.dongchedi_id = dcd_id
                        logger.info(f"[AutoDiscover] 懂车帝 {s.name} → {dcd_id}")
                    await asyncio.sleep(random.uniform(0.3, 0.6))

                # 易车网 - 搜索
                if force or not s.yiche_slug:
                    yc = await yiche_search_series(client, s.name)
                    if yc:
                        new_slug = str(yc["id"])
                        if new_slug != s.yiche_slug:
                            changes["yiche_slug"] = (s.yiche_slug, new_slug)
                            s.yiche_slug = new_slug
                            logger.info(f"[AutoDiscover] 易车 {s.name} → {yc['id']} ({yc['slug']})")
                    await asyncio.sleep(random.uniform(0.3, 0.6))

                if changes:
                    fixed_records.append({"name": s.name, "changes": changes})

        if fixed_records:
            db.commit()

        return {
            "total_series": len(series_list),
            "fixed": fixed_records,
        }
    finally:
        if own_db:
            db.close()
