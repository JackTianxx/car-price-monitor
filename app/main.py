import logging
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from app.database import engine, Base
import app.models  # noqa: F401 — 确保所有 ORM 模型注册到 Base.metadata（create_all 依赖）
import sqlalchemy

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

app = FastAPI(title="汽车报价监测系统")


def init_db():
    """
    初始化数据库：
    1. 自动创建 car_price 数据库（若不存在）
    2. 根据 ORM 模型建表
    3. 增量迁移：给已有表加新列（create_all 不会修改已存在的表）
    种子数据请使用 docs/init_data.sql 初始化
    """
    from app.database import DB_USER, DB_PASS, DB_HOST, DB_PORT

    # 先连接不指定库名，创建数据库
    tmp_url = f"mysql+pymysql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/?charset=utf8mb4"
    tmp_engine = sqlalchemy.create_engine(tmp_url)
    with tmp_engine.connect() as conn:
        conn.execute(sqlalchemy.text("CREATE DATABASE IF NOT EXISTS car_price DEFAULT CHARSET utf8mb4"))
        conn.commit()
    tmp_engine.dispose()

    # 根据 models.py 中的 ORM 类自动建表（含索引，已存在的表不会重建）
    Base.metadata.create_all(bind=engine)

    # 增量迁移：给已有表加新列（create_all 不会修改已存在的表）
    _migrate_add_columns(engine)


def _migrate_add_columns(eng):
    """安全地给已有表添加新列，列已存在则忽略"""
    migrations = [
        "ALTER TABLE city ADD COLUMN dcd_city_name VARCHAR(50) COMMENT '懂车帝城市名（为空则跳过该城市）' AFTER province_id",
        "ALTER TABLE city ADD COLUMN ah_city_id INT COMMENT '汽车之家 cityId（=region_id）' AFTER yiche_city_id",
        "ALTER TABLE api_call_log ADD COLUMN request_url_readable VARCHAR(2000) COMMENT 'URL解码后的可读版本' AFTER request_url",
        "ALTER TABLE api_call_log MODIFY COLUMN response_body MEDIUMTEXT COMMENT '完整响应体（所有请求均保存）'",
        "ALTER TABLE origin_ah_dealer ADD COLUMN address VARCHAR(500) COMMENT '经销商地址' AFTER dealer_type",
        "ALTER TABLE origin_dcd_dealer ADD COLUMN address VARCHAR(500) COMMENT '经销商地址' AFTER dealer_type",
        "ALTER TABLE origin_ah_price ADD COLUMN ah_city_id INT COMMENT '汽车之家 cityId' AFTER province_id",
        "ALTER TABLE city DROP COLUMN ah_city_name",
        "ALTER TABLE dealer ADD COLUMN updated_at DATETIME DEFAULT NULL",
        # --- 2026-03-26: crawl_task 新增 task_type 字段 ---
        "ALTER TABLE crawl_task ADD COLUMN task_type VARCHAR(20) DEFAULT 'collect' COMMENT 'prepare=数据准备 collect=报价采集'",
        # --- 2026-03-26: 易车地址支持 ---
        "ALTER TABLE origin_yc_dealer ADD COLUMN address VARCHAR(500) COMMENT '经销商地址' AFTER dealer_type",
        # --- 2026-03-27: DCD price 去重，唯一约束去掉 city_name（价格是经销商维度，跟查询城市无关）
        "ALTER TABLE origin_dcd_price DROP INDEX uk_origin_dcd_price_task",
        "ALTER TABLE origin_dcd_price ADD UNIQUE INDEX uk_origin_dcd_price_task (task_id, dcd_car_id, dcd_dealer_id)",
        # --- 2026-03-27: api_call_log 新增采集监控字段 ---
        "ALTER TABLE api_call_log ADD COLUMN city VARCHAR(32) DEFAULT NULL COMMENT '请求城市名'",
        "ALTER TABLE api_call_log ADD COLUMN attempt_num TINYINT DEFAULT 1 COMMENT '第几次尝试(1/2/3)'",
        "ALTER TABLE api_call_log ADD COLUMN parent_log_id BIGINT DEFAULT NULL COMMENT '重试关联的首次日志ID'",
        "ALTER TABLE api_call_log ADD COLUMN proxy_ip VARCHAR(64) DEFAULT NULL COMMENT '代理IP(脱敏)'",
        "CREATE INDEX ix_acl_city ON api_call_log(task_id, city)",
        # --- 2026-03-31: 查询优化索引 ---
        "CREATE INDEX ix_dp_dealer_crawl_date ON dealer_price(dealer_id, crawl_date)",
        "CREATE INDEX ix_dp_spec_dealer ON dealer_price(spec_id, dealer_id)",
        "CREATE INDEX ix_acl_task_api_city ON api_call_log(task_id, api_name, city)",
        # --- 2026-03-31: 新增 normalized_name 字段（origin + unified） ---
        "ALTER TABLE car_spec ADD COLUMN normalized_name VARCHAR(200) COMMENT '归一化名称（去噪音，跨平台匹配用）' AFTER name",
        "ALTER TABLE origin_ah_spec ADD COLUMN normalized_name VARCHAR(200) COMMENT '归一化名称' AFTER name",
        "ALTER TABLE origin_dcd_spec ADD COLUMN normalized_name VARCHAR(200) COMMENT '归一化名称' AFTER name",
        "ALTER TABLE origin_yc_spec ADD COLUMN normalized_name VARCHAR(200) COMMENT '归一化名称' AFTER name",
        # --- 2026-03-31: 删除 origin_price 表（架构重构：dealer×series 维度） ---
        "DROP TABLE IF EXISTS origin_ah_price",
        "DROP TABLE IF EXISTS origin_dcd_price",
        "DROP TABLE IF EXISTS origin_yc_price",
        # --- 2026-03-31: 三层架构重整 ---
        # CarSpec: 删 normalized_name，加 match_status
        "ALTER TABLE car_spec ADD COLUMN match_status VARCHAR(20) DEFAULT 'auto' COMMENT '匹配状态：auto/manual'",
        "ALTER TABLE car_spec DROP COLUMN normalized_name",
        # DealerPrice: 加 task_id，改 id 为 BIGINT，删 raw_data，改唯一约束
        "ALTER TABLE dealer_price ADD COLUMN task_id INT NOT NULL DEFAULT 0 COMMENT '关联 crawl_task.id' AFTER id",
        "ALTER TABLE dealer_price MODIFY COLUMN id BIGINT AUTO_INCREMENT",
        "ALTER TABLE dealer_price DROP COLUMN raw_data",
        # 清理旧数据避免唯一约束冲突
        "DELETE dp1 FROM dealer_price dp1 INNER JOIN dealer_price dp2 ON dp1.dealer_id=dp2.dealer_id AND dp1.series_id=dp2.series_id AND dp1.spec_id=dp2.spec_id AND dp1.source=dp2.source AND dp1.task_id=dp2.task_id AND dp1.id < dp2.id",
        "ALTER TABLE dealer_price DROP INDEX uk_daily_dealer_series_spec",
        "ALTER TABLE dealer_price ADD UNIQUE INDEX uk_task_dealer_series_spec_source (task_id, dealer_id, series_id, spec_id, source)",
        # 删除旧 origin 表
        "DROP TABLE IF EXISTS origin_ah_spec",
        "DROP TABLE IF EXISTS origin_dcd_spec",
        "DROP TABLE IF EXISTS origin_yc_spec",
        "DROP TABLE IF EXISTS origin_ah_dealer",
        "DROP TABLE IF EXISTS origin_dcd_dealer",
        "DROP TABLE IF EXISTS origin_yc_dealer",
    ]
    with eng.connect() as conn:
        for sql in migrations:
            try:
                conn.execute(sqlalchemy.text(sql))
                conn.commit()
            except Exception:
                conn.rollback()
        # ah_city_id 回填：已有数据用 region_id 填充
        try:
            conn.execute(sqlalchemy.text("UPDATE city SET ah_city_id = region_id WHERE ah_city_id IS NULL"))
            conn.commit()
        except Exception:
            conn.rollback()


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
    from app.models import CarSeries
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

@app.on_event("shutdown")
async def shutdown_cleanup():
    """应用退出时关闭代理池Transport，释放TCP连接"""
    from app.scrapers.base import shutdown_pool_transport
    await shutdown_pool_transport()

# 挂载静态资源目录（前端 HTML/CSS/JS）
app.mount("/static", StaticFiles(directory="app/static"), name="static")


@app.get("/")
async def index():
    """根路径直接返回前端页面"""
    return FileResponse("app/static/index.html")
