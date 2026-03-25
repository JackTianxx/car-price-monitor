from sqlalchemy import Column, Integer, String, Date, DateTime, Float, Boolean, Text, UniqueConstraint
from datetime import datetime, timezone, timedelta
from app.database import Base

_CN_TZ = timezone(timedelta(hours=8))

def _cn_now():
    return datetime.now(_CN_TZ).replace(tzinfo=None)


class MonitorCity(Base):
    """监测城市表 - 统一三平台城市ID"""
    __tablename__ = "monitor_city"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(50), nullable=False, comment="城市名称")
    province = Column(String(50), nullable=False, comment="所属省份")
    autohome_province_id = Column(Integer, comment="汽车之家省份ID（用于经销商接口按省筛选）")
    autohome_city_id = Column(Integer, comment="汽车之家城市ID（用于 GetDealerListSpecNew 接口）")
    dongchedi_name = Column(String(50), comment="懂车帝城市名称（用于接口 city_name 参数）")
    yiche_city_id = Column(Integer, comment="易车网城市ID（用于 serial_dealers 接口）")
    is_active = Column(Boolean, default=True, comment="是否启用")
    created_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("name", "province", name="uk_city_province"),
    )


class CarSeries(Base):
    """车系配置表 - 跨平台 ID 映射"""
    __tablename__ = "car_series"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False, unique=True, comment="车系名称")
    brand = Column(String(50), nullable=False, comment="品牌名称")
    brand_type = Column(String(20), nullable=False, comment="own=本品牌 / competitor=竞品")
    autohome_id = Column(Integer, comment="汽车之家车系ID")
    dongchedi_id = Column(Integer, comment="懂车帝车系ID")
    yiche_slug = Column(String(100), comment="易车网 serialId（纯数字）")
    is_active = Column(Boolean, default=True, comment="是否参与采集")
    created_at = Column(DateTime, default=_cn_now)


class CarSpec(Base):
    """车型配置表 - 车系下的具体车型，跨平台ID映射"""
    __tablename__ = "car_spec"

    id = Column(Integer, primary_key=True, autoincrement=True)
    series_id = Column(Integer, nullable=False, comment="关联 car_series.id")
    name = Column(String(200), nullable=False, comment="车型名称，如：2024款 轩逸 1.6L CVT 舒适版")
    guide_price = Column(Float, comment="厂商指导价（万元）")
    autohome_spec_id = Column(Integer, comment="汽车之家车型specId")
    dongchedi_car_id = Column(Integer, comment="懂车帝车型car_id")
    yiche_car_id = Column(Integer, comment="易车网车型carId")
    # 平台级在售标记（各自独立，避免并发写竞争）
    ah_is_active = Column(Boolean, default=True, comment="汽车之家侧是否在售")
    dcd_is_active = Column(Boolean, default=True, comment="懂车帝侧是否在售")
    yc_is_active = Column(Boolean, default=True, comment="易车网侧是否在售")
    is_active = Column(Boolean, default=True, comment="是否启用")
    created_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("series_id", "name", name="uk_series_spec"),
    )


class Dealer(Base):
    """经销商表 - 跨平台经销商统一管理"""
    __tablename__ = "dealer"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False, comment="经销商全称（首次入库时的名称）")
    short_name = Column(String(100), comment="核心商号（去品牌/城市/后缀，用于模糊匹配）")
    province = Column(String(50), comment="所在省份")
    city = Column(String(50), comment="所在城市")
    dealer_type = Column(String(20), comment="经销商类型，如：4S店")
    # 汽车之家
    autohome_dealer_id = Column(Integer, comment="汽车之家经销商ID")
    autohome_name = Column(String(200), comment="汽车之家中的经销商名称")
    # 懂车帝
    dongchedi_dealer_id = Column(String(50), comment="懂车帝经销商ID")
    dongchedi_name = Column(String(200), comment="懂车帝中的经销商名称")
    # 易车网
    yiche_dealer_id = Column(String(50), comment="易车网经销商ID")
    yiche_name = Column(String(200), comment="易车网中的经销商名称")
    # 匹配状态
    match_status = Column(String(20), default="unmatched",
                          comment="匹配状态：unmatched/auto_matched/manual_matched")
    is_active = Column(Boolean, default=True, comment="是否启用")
    created_at = Column(DateTime, default=_cn_now)


class DealerPrice(Base):
    """经销商报价明细表 - 替代旧 car_price 表"""
    __tablename__ = "dealer_price"

    id = Column(Integer, primary_key=True, autoincrement=True)
    crawl_date = Column(Date, nullable=False, comment="采集日期")
    dealer_id = Column(Integer, nullable=False, comment="关联 dealer.id")
    series_id = Column(Integer, nullable=False, comment="关联 car_series.id")
    spec_id = Column(Integer, comment="关联 car_spec.id（null=车系级数据，如易车网）")
    source = Column(String(20), nullable=False, comment="数据来源：autohome/dongchedi/yiche")
    dealer_price = Column(Float, comment="经销商报价（万元）")
    guide_price = Column(Float, comment="厂商指导价（万元）")
    discount = Column(Float, comment="优惠金额（万元）")
    price_level = Column(String(10), default="dealer",
                         comment="dealer=经销商报价 / reference=平台参考价")
    raw_data = Column(Text, comment="原始 JSON 数据备份")
    created_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("crawl_date", "dealer_id", "series_id", "spec_id", "source",
                         name="uk_daily_dealer_series_spec"),
    )


class CrawlTask(Base):
    """采集任务记录表"""
    __tablename__ = "crawl_task"

    id = Column(Integer, primary_key=True, autoincrement=True)
    series_name = Column(String(100), nullable=False, comment="触发采集的车系名称")
    series_id = Column(Integer, comment="关联 car_series.id")
    source = Column(String(100), nullable=False, comment="采集平台，逗号分隔")
    scope = Column(String(20), default="single",
                   comment="采集范围：single=单车系 / brand=整品牌 / all=全量")
    phase = Column(String(20), default="all",
                   comment="采集阶段：specs/dealers/prices/match/all")
    status = Column(String(20), default="pending",
                    comment="任务状态：pending/running/done/error")
    total = Column(Integer, default=0, comment="本次采集到的记录条数")
    message = Column(String(500), default="", comment="任务进度或错误信息")
    progress_detail = Column(Text, comment="JSON格式的详细进度数据")
    created_at = Column(DateTime, default=_cn_now)
    finished_at = Column(DateTime, nullable=True, comment="任务完成时间")


class RawAutohomeSpec(Base):
    """汽车之家车型原始数据 - 每次采集审计日志"""
    __tablename__ = "raw_autohome_spec"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False, comment="关联 crawl_task.id")
    series_id = Column(Integer, nullable=False, comment="关联 car_series.id")
    autohome_spec_id = Column(Integer, nullable=False)
    spec_name = Column(String(200))
    guide_price = Column(Float, comment="指导价（万元）")
    state = Column(Integer, comment="API返回state: 20=在售 30=即将上市")
    raw_json = Column(Text)
    fetched_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "series_id", "autohome_spec_id",
                         name="uk_raw_ah_spec"),
    )


class RawAutohomePrice(Base):
    """汽车之家报价原始数据"""
    __tablename__ = "raw_autohome_price"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False)
    series_id = Column(Integer, nullable=False)
    autohome_spec_id = Column(Integer, nullable=False)
    province_id = Column(Integer, nullable=False)
    autohome_dealer_id = Column(Integer, nullable=False)
    dealer_name = Column(String(200))
    city = Column(String(50))
    dealer_price = Column(Float, comment="万元")
    guide_price = Column(Float, comment="万元")
    raw_json = Column(Text)
    fetched_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "autohome_spec_id", "province_id", "autohome_dealer_id",
                         name="uk_raw_ah_price"),
    )


class RawDongchediSpec(Base):
    """懂车帝车型原始数据"""
    __tablename__ = "raw_dongchedi_spec"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False)
    series_id = Column(Integer, nullable=False)
    dongchedi_car_id = Column(Integer, nullable=False)
    car_name = Column(String(200))
    tab_key = Column(String(50), comment="online_all/offline等")
    raw_json = Column(Text)
    fetched_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "series_id", "dongchedi_car_id",
                         name="uk_raw_dcd_spec"),
    )


class RawDongchediPrice(Base):
    """懂车帝报价原始数据"""
    __tablename__ = "raw_dongchedi_price"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False)
    series_id = Column(Integer, nullable=False)
    dongchedi_car_id = Column(Integer, nullable=False)
    city_name = Column(String(50), nullable=False)
    dongchedi_dealer_id = Column(String(50), nullable=False)
    dealer_name = Column(String(200))
    price = Column(Float, comment="万元")
    discount = Column(Float, comment="万元")
    raw_json = Column(Text)
    fetched_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "dongchedi_car_id", "city_name", "dongchedi_dealer_id",
                         name="uk_raw_dcd_price"),
    )


class RawYicheSpec(Base):
    """易车网车型原始数据"""
    __tablename__ = "raw_yiche_spec"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False)
    series_id = Column(Integer, nullable=False)
    yiche_car_id = Column(Integer, nullable=False)
    spec_name = Column(String(200))
    guide_price = Column(Float, comment="万元")
    raw_json = Column(Text)
    fetched_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "series_id", "yiche_car_id",
                         name="uk_raw_yc_spec"),
    )


class RawYichePrice(Base):
    """易车网报价原始数据"""
    __tablename__ = "raw_yiche_price"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False)
    series_id = Column(Integer, nullable=False)
    yiche_car_id = Column(Integer, nullable=False)
    yiche_city_id = Column(Integer, nullable=False)
    yiche_dealer_id = Column(String(50), nullable=False)
    dealer_name = Column(String(200))
    price = Column(Float, comment="万元")
    raw_json = Column(Text)
    fetched_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "yiche_car_id", "yiche_city_id", "yiche_dealer_id",
                         name="uk_raw_yc_price"),
    )


class RawFetchLog(Base):
    """采集请求日志 - 记录失败和空响应，便于调试"""
    __tablename__ = "raw_fetch_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False)
    platform = Column(String(20), nullable=False, comment="autohome/dongchedi/yiche")
    series_id = Column(Integer)
    request_key = Column(String(200), comment="请求标识，如 spec=1234&province=1")
    status = Column(String(20), nullable=False, comment="empty=无数据 / error=请求失败")
    error_msg = Column(String(500))
    created_at = Column(DateTime, default=_cn_now)
