from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from app.database import engine, Base
from app.models import CarSeries, MonitorCity
import sqlalchemy

app = FastAPI(title="汽车报价监测系统")


def init_db():
    """
    初始化数据库：
    1. 自动创建 car_price 数据库（若不存在）
    2. 根据 ORM 模型建表
    3. 插入预置车系和城市种子数据（首次运行时）
    """
    from app.database import DB_USER, DB_PASS, DB_HOST, DB_PORT, SessionLocal

    # 先连接不指定库名，创建数据库
    tmp_url = f"mysql+pymysql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/?charset=utf8mb4"
    tmp_engine = sqlalchemy.create_engine(tmp_url)
    with tmp_engine.connect() as conn:
        conn.execute(sqlalchemy.text("CREATE DATABASE IF NOT EXISTS car_price DEFAULT CHARSET utf8mb4"))
        conn.commit()
    tmp_engine.dispose()

    # 根据 models.py 中的 ORM 类自动建表（已存在的表不会重建）
    Base.metadata.create_all(bind=engine)

    # ========== 种子数据：车系 ==========
    db = SessionLocal()
    try:
        if db.query(CarSeries).count() == 0:
            seed_series = [
                # 东风日产本品车系（三平台ID由启动时自动发现填充）
                CarSeries(name="轩逸", brand="东风日产", brand_type="own"),
                CarSeries(name="天籁", brand="东风日产", brand_type="own"),
                CarSeries(name="奇骏", brand="东风日产", brand_type="own"),
                CarSeries(name="逍客", brand="东风日产", brand_type="own"),
                CarSeries(name="劲客", brand="东风日产", brand_type="own"),
                # 竞品车系
                CarSeries(name="卡罗拉", brand="一汽丰田", brand_type="competitor"),
                CarSeries(name="朗逸", brand="上汽大众", brand_type="competitor"),
                CarSeries(name="思域", brand="东风本田", brand_type="competitor"),
                CarSeries(name="凯美瑞", brand="广汽丰田", brand_type="competitor"),
                CarSeries(name="雅阁", brand="广汽本田", brand_type="competitor"),
                CarSeries(name="帕萨特", brand="上汽大众", brand_type="competitor"),
                CarSeries(name="RAV4荣放", brand="一汽丰田", brand_type="competitor"),
                CarSeries(name="CR-V", brand="东风本田", brand_type="competitor"),
            ]
            db.add_all(seed_series)
            db.commit()
    finally:
        db.close()

    # ========== 种子数据：30个核心监测城市 ==========
    # autohome_province_id: 汽车之家按省份查经销商时使用
    # dongchedi_name: 懂车帝 city_name 参数
    # yiche_city_id: 易车网城市ID
    # 注：部分平台ID需实际验证，先填入已知值，未知的留空待补充
    db = SessionLocal()
    try:
        if db.query(MonitorCity).count() == 0:
            # autohome_province_id: 汽车之家省份行政区划编码
            # yiche_city_id: 易车网城市CityId（从 get_area_list API 获取）
            seed_cities = [
                # 直辖市
                MonitorCity(name="北京", province="北京", autohome_province_id=110000, dongchedi_name="北京", yiche_city_id=201),
                MonitorCity(name="上海", province="上海", autohome_province_id=310000, dongchedi_name="上海", yiche_city_id=2401),
                MonitorCity(name="天津", province="天津", autohome_province_id=120000, dongchedi_name="天津", yiche_city_id=2601),
                MonitorCity(name="重庆", province="重庆", autohome_province_id=500000, dongchedi_name="重庆", yiche_city_id=3101),
                # 华东
                MonitorCity(name="南京", province="江苏", autohome_province_id=320000, dongchedi_name="南京", yiche_city_id=1501),
                MonitorCity(name="苏州", province="江苏", autohome_province_id=320000, dongchedi_name="苏州", yiche_city_id=1502),
                MonitorCity(name="杭州", province="浙江", autohome_province_id=330000, dongchedi_name="杭州", yiche_city_id=3001),
                MonitorCity(name="宁波", province="浙江", autohome_province_id=330000, dongchedi_name="宁波", yiche_city_id=3002),
                MonitorCity(name="合肥", province="安徽", autohome_province_id=340000, dongchedi_name="合肥", yiche_city_id=101),
                MonitorCity(name="济南", province="山东", autohome_province_id=370000, dongchedi_name="济南", yiche_city_id=2101),
                MonitorCity(name="青岛", province="山东", autohome_province_id=370000, dongchedi_name="青岛", yiche_city_id=2102),
                MonitorCity(name="福州", province="福建", autohome_province_id=350000, dongchedi_name="福州", yiche_city_id=301),
                # 华南
                MonitorCity(name="广州", province="广东", autohome_province_id=440000, dongchedi_name="广州", yiche_city_id=501),
                MonitorCity(name="深圳", province="广东", autohome_province_id=440000, dongchedi_name="深圳", yiche_city_id=502),
                MonitorCity(name="东莞", province="广东", autohome_province_id=440000, dongchedi_name="东莞", yiche_city_id=504),
                MonitorCity(name="佛山", province="广东", autohome_province_id=440000, dongchedi_name="佛山", yiche_city_id=518),
                MonitorCity(name="南宁", province="广西", autohome_province_id=450000, dongchedi_name="南宁", yiche_city_id=601),
                # 华中
                MonitorCity(name="武汉", province="湖北", autohome_province_id=420000, dongchedi_name="武汉", yiche_city_id=1201),
                MonitorCity(name="长沙", province="湖南", autohome_province_id=430000, dongchedi_name="长沙", yiche_city_id=1301),
                MonitorCity(name="郑州", province="河南", autohome_province_id=410000, dongchedi_name="郑州", yiche_city_id=1001),
                # 华北
                MonitorCity(name="石家庄", province="河北", autohome_province_id=130000, dongchedi_name="石家庄", yiche_city_id=901),
                MonitorCity(name="太原", province="山西", autohome_province_id=140000, dongchedi_name="太原", yiche_city_id=2201),
                # 东北
                MonitorCity(name="沈阳", province="辽宁", autohome_province_id=210000, dongchedi_name="沈阳", yiche_city_id=1701),
                MonitorCity(name="大连", province="辽宁", autohome_province_id=210000, dongchedi_name="大连", yiche_city_id=1708),
                MonitorCity(name="哈尔滨", province="黑龙江", autohome_province_id=230000, dongchedi_name="哈尔滨", yiche_city_id=1101),
                MonitorCity(name="长春", province="吉林", autohome_province_id=220000, dongchedi_name="长春", yiche_city_id=1401),
                # 西南
                MonitorCity(name="成都", province="四川", autohome_province_id=510000, dongchedi_name="成都", yiche_city_id=2501),
                MonitorCity(name="昆明", province="云南", autohome_province_id=530000, dongchedi_name="昆明", yiche_city_id=2901),
                # 西北
                MonitorCity(name="西安", province="陕西", autohome_province_id=610000, dongchedi_name="西安", yiche_city_id=2301),
                MonitorCity(name="兰州", province="甘肃", autohome_province_id=620000, dongchedi_name="兰州", yiche_city_id=401),
            ]
            db.add_all(seed_cities)
            db.commit()
    finally:
        db.close()


init_db()

# 注册 API 路由（前缀 /api）
from app.routers.api import router as api_router
app.include_router(api_router)

# 初始化定时任务调度器
from app.scheduler import init_scheduler
init_scheduler()


@app.on_event("startup")
async def startup_auto_discover():
    """应用启动时自动发现三平台车系ID（填充空ID）"""
    from app.database import SessionLocal
    from app.scrapers.search import discover_all_platform_ids
    import logging
    logger = logging.getLogger("uvicorn")

    db = SessionLocal()
    try:
        need_fill = db.query(CarSeries).filter(
            CarSeries.is_active == True,
        ).filter(
            (CarSeries.autohome_id.is_(None)) |
            (CarSeries.dongchedi_id.is_(None)) |
            (CarSeries.yiche_slug.is_(None))
        ).count()
        if need_fill == 0:
            return
        logger.info(f"[Startup] {need_fill} 个车系缺少平台ID，启动自动发现...")
        result = await discover_all_platform_ids(db)
        if result["fixed"]:
            for r in result["fixed"]:
                logger.info(f"[Startup] 填充 {r['name']}: {r['changes']}")
        else:
            logger.info("[Startup] 所有平台ID均已填充，无需校正")
    except Exception as e:
        logger.warning(f"[Startup] 自动发现跳过: {e}")
    finally:
        db.close()

# 挂载静态资源目录（前端 HTML/CSS/JS）
app.mount("/static", StaticFiles(directory="app/static"), name="static")


@app.get("/")
async def index():
    """根路径直接返回前端页面"""
    return FileResponse("app/static/index.html")
