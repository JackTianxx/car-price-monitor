from sqlalchemy import Column, Integer, String, Date, DateTime, Float, Boolean, Text, UniqueConstraint, Index, BigInteger
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from datetime import datetime, timezone, timedelta
from app.database import Base

_CN_TZ = timezone(timedelta(hours=8))

def _cn_now():
    return datetime.now(_CN_TZ).replace(tzinfo=None)


# ========== 配置表 ==========

class City(Base):
    """城市字典表 - 统一三平台城市参数（省+市两级）"""
    __tablename__ = "city"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(50), nullable=False, comment="城市名称")
    province = Column(String(50), nullable=False, comment="所属省份")
    region_id = Column(Integer, nullable=False, comment="国标行政区划代码（如420100=武汉），autohome cityId 直接使用")
    province_id = Column(Integer, comment="省级行政区划代码（如420000=湖北），autohome provinceId")
    dcd_city_name = Column(String(50), comment="懂车帝城市名（为空则跳过该城市）")
    yiche_city_id = Column(Integer, comment="易车网 CityId（平台专属，如1201=武汉，为空则跳过）")
    ah_city_id = Column(Integer, comment="汽车之家 cityId（=region_id，有意冗余，让三平台城市字段对称）")
    is_active = Column(Boolean, default=True, comment="是否启用采集")
    created_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("region_id", name="uk_city_region_id"),
        Index("ix_city_province", "province"),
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


# ========== Unified Layer ==========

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
    is_active = Column(Boolean, default=True, comment="是否启用")
    created_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        UniqueConstraint("series_id", "name", name="uk_series_spec"),
        Index("ix_car_spec_series_id", "series_id"),
        Index("ix_car_spec_ah_spec_id", "autohome_spec_id"),
        Index("ix_car_spec_dcd_car_id", "dongchedi_car_id"),
        Index("ix_car_spec_yc_car_id", "yiche_car_id"),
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
    autohome_dealer_id = Column(Integer, comment="汽车之家经销商ID")
    autohome_name = Column(String(200), comment="汽车之家中的经销商名称")
    dongchedi_dealer_id = Column(String(50), comment="懂车帝经销商ID")
    dongchedi_name = Column(String(200), comment="懂车帝中的经销商名称")
    yiche_dealer_id = Column(String(50), comment="易车网经销商ID")
    yiche_name = Column(String(200), comment="易车网中的经销商名称")
    match_status = Column(String(20), default="unmatched",
                          comment="匹配状态：unmatched/auto_matched/manual_matched")
    is_active = Column(Boolean, default=True, comment="是否启用")
    created_at = Column(DateTime, default=_cn_now)
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        Index("ix_dealer_autohome_id", "autohome_dealer_id"),
        Index("ix_dealer_dongchedi_id", "dongchedi_dealer_id"),
        Index("ix_dealer_yiche_id", "yiche_dealer_id"),
        Index("ix_dealer_city", "city"),
        Index("ix_dealer_match_status", "match_status"),
    )


class DealerSkip(Base):
    """经销商跳过标记（匹配工作台中标记为不需要关联的 origin 经销商）"""
    __tablename__ = "dealer_skip"
    id = Column(Integer, primary_key=True, autoincrement=True)
    platform = Column(String(20), nullable=False, comment="autohome/dongchedi/yiche")
    platform_dealer_id = Column(String(50), nullable=False, comment="平台经销商ID")
    reason = Column(String(100), comment="跳过原因")
    created_at = Column(DateTime, default=_cn_now)
    __table_args__ = (
        UniqueConstraint("platform", "platform_dealer_id", name="uk_skip_platform_dealer"),
    )


class DealerPrice(Base):
    """经销商报价明细表"""
    __tablename__ = "dealer_price"

    id = Column(Integer, primary_key=True, autoincrement=True)
    crawl_date = Column(Date, nullable=False, comment="采集日期")
    dealer_id = Column(Integer, nullable=False, comment="关联 dealer.id")
    series_id = Column(Integer, nullable=False, comment="关联 car_series.id")
    spec_id = Column(Integer, comment="关联 car_spec.id（0=车系级数据，因MySQL unique约束对NULL不去重）")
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
        Index("ix_dp_crawl_date_source", "crawl_date", "source"),
        Index("ix_dp_series_id", "series_id"),
        Index("ix_dp_dealer_id", "dealer_id"),
        Index("ix_dp_crawl_date_price_level", "crawl_date", "price_level"),
    )


class CrawlTask(Base):
    """采集任务记录表"""
    __tablename__ = "crawl_task"

    id = Column(Integer, primary_key=True, autoincrement=True)
    series_name = Column(String(100), nullable=False, comment="触发采集的车系名称")
    series_id = Column(Integer, comment="关联 car_series.id")
    source = Column(String(100), nullable=False, comment="采集平台，逗号分隔")
    scope = Column(String(20), default="single",
                   comment="采集范围：single=单车系 / all=全量")
    phase = Column(String(20), default="all",
                   comment="采集阶段：all（采集+sync一起跑）")
    task_type = Column(String(20), default="collect", comment="prepare=数据准备 collect=报价采集")
    status = Column(String(20), default="pending",
                    comment="任务状态：pending/running/done/error")
    total = Column(Integer, default=0, comment="本次采集到的记录条数")
    message = Column(String(500), default="", comment="任务进度或错误信息")
    progress_detail = Column(Text, comment="JSON格式的详细进度数据")
    created_at = Column(DateTime, default=_cn_now)
    finished_at = Column(DateTime, nullable=True, comment="任务完成时间")


# ========== Platform Layer: 汽车之家 ==========

class AhCarSpec(Base):
    """汽车之家 - 平台车型表"""
    __tablename__ = "origin_ah_spec"

    id = Column(Integer, primary_key=True, autoincrement=True)
    series_id = Column(Integer, nullable=False, comment="关联 car_series.id")
    ah_spec_id = Column(Integer, nullable=False, comment="汽车之家 specId")
    name = Column(String(200), comment="车型名称")
    guide_price = Column(Float, comment="指导价（万元）")
    is_active = Column(Boolean, default=True, comment="在售状态")
    task_id = Column(Integer, comment="最近采集任务ID")
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "ah_spec_id", name="uk_origin_ah_spec_task"),
        Index("ix_origin_ah_spec_series", "series_id"),
    )


class AhDealer(Base):
    """汽车之家 - 平台经销商表"""
    __tablename__ = "origin_ah_dealer"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ah_dealer_id = Column(Integer, nullable=False, comment="汽车之家 dealerId")
    name = Column(String(200), comment="经销商名称")
    short_name = Column(String(100), comment="核心商号")
    province = Column(String(50), comment="省份")
    city = Column(String(50), comment="城市")
    dealer_type = Column(String(20), comment="类型（4S店等）")
    address = Column(String(500), comment="经销商地址")
    task_id = Column(Integer, comment="最近采集任务ID")
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "ah_dealer_id", name="uk_origin_ah_dealer_task"),
        Index("ix_origin_ah_dealer_city", "city"),
    )


class AhPrice(Base):
    """汽车之家 - 平台报价表"""
    __tablename__ = "origin_ah_price"

    id = Column(Integer, primary_key=True, autoincrement=True)
    crawl_date = Column(Date, nullable=False, comment="采集日期")
    series_id = Column(Integer, nullable=False, comment="车系ID")
    ah_spec_id = Column(Integer, nullable=False, comment="汽车之家 specId")
    ah_dealer_id = Column(Integer, nullable=False, comment="汽车之家 dealerId")
    province_id = Column(Integer, comment="省份行政编码")
    ah_city_id = Column(Integer, comment="汽车之家 cityId（对应 city.ah_city_id）")
    dealer_price = Column(Float, comment="经销商报价（万元）")
    guide_price = Column(Float, comment="指导价（万元）")
    task_id = Column(Integer, comment="采集任务ID")
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "ah_spec_id", "ah_dealer_id",
                         name="uk_origin_ah_price_task"),
        Index("ix_origin_ah_price_date_series", "crawl_date", "series_id"),
    )


# ========== Platform Layer: 懂车帝 ==========

class DcdCarSpec(Base):
    """懂车帝 - 平台车型表"""
    __tablename__ = "origin_dcd_spec"

    id = Column(Integer, primary_key=True, autoincrement=True)
    series_id = Column(Integer, nullable=False, comment="关联 car_series.id")
    dcd_car_id = Column(Integer, nullable=False, comment="懂车帝 car_id")
    name = Column(String(200), comment="车型名称")
    guide_price = Column(Float, comment="指导价（万元）")
    is_active = Column(Boolean, default=True, comment="在售状态")
    task_id = Column(Integer, comment="最近采集任务ID")
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "dcd_car_id", name="uk_origin_dcd_spec_task"),
        Index("ix_origin_dcd_spec_series", "series_id"),
    )


class DcdDealer(Base):
    """懂车帝 - 平台经销商表"""
    __tablename__ = "origin_dcd_dealer"

    id = Column(Integer, primary_key=True, autoincrement=True)
    dcd_dealer_id = Column(String(50), nullable=False, comment="懂车帝 dealer_id")
    name = Column(String(200), comment="经销商名称")
    short_name = Column(String(100), comment="核心商号")
    province = Column(String(50), comment="省份")
    city = Column(String(50), comment="城市")
    dealer_type = Column(String(20), comment="类型")
    address = Column(String(500), comment="经销商地址")
    task_id = Column(Integer, comment="最近采集任务ID")
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "dcd_dealer_id", name="uk_origin_dcd_dealer_task"),
        Index("ix_origin_dcd_dealer_city", "city"),
    )


class DcdPrice(Base):
    """懂车帝 - 平台报价表"""
    __tablename__ = "origin_dcd_price"

    id = Column(Integer, primary_key=True, autoincrement=True)
    crawl_date = Column(Date, nullable=False, comment="采集日期")
    series_id = Column(Integer, nullable=False, comment="车系ID")
    dcd_car_id = Column(Integer, nullable=False, comment="懂车帝 car_id")
    dcd_dealer_id = Column(String(50), nullable=False, comment="懂车帝 dealer_id")
    city_name = Column(String(50), nullable=False, comment="城市名")
    price = Column(Float, comment="经销商报价（万元）")
    discount = Column(Float, comment="优惠金额（万元）")
    task_id = Column(Integer, comment="采集任务ID")
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "dcd_car_id", "dcd_dealer_id", "city_name",
                         name="uk_origin_dcd_price_task"),
        Index("ix_origin_dcd_price_date_series", "crawl_date", "series_id"),
    )


# ========== Platform Layer: 易车网 ==========

class YcCarSpec(Base):
    """易车网 - 平台车型表"""
    __tablename__ = "origin_yc_spec"

    id = Column(Integer, primary_key=True, autoincrement=True)
    series_id = Column(Integer, nullable=False, comment="关联 car_series.id")
    yc_car_id = Column(Integer, nullable=False, comment="易车网 carId")
    name = Column(String(200), comment="车型名称")
    guide_price = Column(Float, comment="指导价（万元）")
    is_active = Column(Boolean, default=True, comment="在售状态")
    task_id = Column(Integer, comment="最近采集任务ID")
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "yc_car_id", name="uk_origin_yc_spec_task"),
        Index("ix_origin_yc_spec_series", "series_id"),
    )


class YcDealer(Base):
    """易车网 - 平台经销商表"""
    __tablename__ = "origin_yc_dealer"

    id = Column(Integer, primary_key=True, autoincrement=True)
    yc_dealer_id = Column(String(50), nullable=False, comment="易车网 dealer_id")
    name = Column(String(200), comment="经销商名称")
    short_name = Column(String(100), comment="核心商号")
    province = Column(String(50), comment="省份")
    city = Column(String(50), comment="城市")
    dealer_type = Column(String(20), comment="类型")
    task_id = Column(Integer, comment="最近采集任务ID")
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "yc_dealer_id", name="uk_origin_yc_dealer_task"),
        Index("ix_origin_yc_dealer_city", "city"),
    )


class YcPrice(Base):
    """易车网 - 平台报价表"""
    __tablename__ = "origin_yc_price"

    id = Column(Integer, primary_key=True, autoincrement=True)
    crawl_date = Column(Date, nullable=False, comment="采集日期")
    series_id = Column(Integer, nullable=False, comment="车系ID")
    yc_car_id = Column(Integer, nullable=False, comment="易车网 carId")
    yc_dealer_id = Column(String(50), nullable=False, comment="易车网 dealer_id")
    yc_city_id = Column(Integer, nullable=False, comment="易车网城市ID")
    price = Column(Float, comment="经销商报价（万元）")
    task_id = Column(Integer, comment="采集任务ID")
    updated_at = Column(DateTime, default=_cn_now, onupdate=_cn_now)

    __table_args__ = (
        UniqueConstraint("task_id", "yc_car_id", "yc_dealer_id", "yc_city_id",
                         name="uk_origin_yc_price_task"),
        Index("ix_origin_yc_price_date_series", "crawl_date", "series_id"),
    )


# ========== 监控表 ==========

class ApiCallLog(Base):
    """API 调用日志 - 记录全部采集请求（成功+失败）"""
    __tablename__ = "api_call_log"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False, comment="采集任务ID")
    platform = Column(String(20), nullable=False, comment="autohome/dongchedi/yiche")
    series_id = Column(Integer, comment="车系ID")
    api_name = Column(String(50), nullable=False, comment="接口名称：specs/prices/search")
    request_url = Column(String(2000), comment="完整请求 URL（原始，可能含URL编码）")
    request_url_readable = Column(String(2000), comment="URL解码后的可读版本（中文参数可直接阅读）")
    request_params = Column(String(1000), comment="关键请求参数（JSON）")
    http_status = Column(Integer, comment="HTTP 响应状态码")
    biz_status = Column(String(50), comment="业务状态码")
    response_body = Column(MEDIUMTEXT, comment="完整响应体（所有请求均保存，用于问题排查）")
    success = Column(Boolean, nullable=False, comment="是否成功")
    error_type = Column(String(50), comment="错误分类：timeout/anti_crawl/auth_expired/server_error/parse_error/empty_data")
    error_msg = Column(String(500), comment="错误描述")
    duration_ms = Column(Integer, comment="请求耗时（毫秒）")
    created_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        Index("ix_acl_task_platform", "task_id", "platform"),
        Index("ix_acl_task_success", "task_id", "success"),
        Index("ix_acl_created_at", "created_at"),
    )
