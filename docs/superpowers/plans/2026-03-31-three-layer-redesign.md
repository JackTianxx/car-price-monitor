# 三层数据架构重整 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将采集系统从"推翻重建"改为"快照+增量"三层架构，合并 origin 表，保留原始数据，主数据稳定可人工纠正。

**Architecture:** 快照层（origin_spec/dealer/price，只追加）→ 主数据层（car_spec/dealer，增量 sync）→ 业务层（dealer_price，task_id 溯源）。Sync 从全量重建改为增量补充，人工标记的记录受保护。

**Tech Stack:** Python 3 / FastAPI / SQLAlchemy / MySQL / Vue3 + ElementPlus (CDN)

**Spec:** `docs/superpowers/specs/2026-03-31-three-layer-redesign.md`

---

## 文件结构

| 文件 | 职责 | 操作 |
|------|------|------|
| `app/models.py` | ORM 模型定义 | 删6个旧Model，加3个新Model，改 CarSpec/DealerPrice |
| `app/main.py` | 启动+迁移 | 加迁移 DDL |
| `app/scrapers/db_ops.py` | DB 写入层 | 删旧 upsert，加 insert_origin_*，改 cleanup |
| `app/scrapers/sync.py` | Sync 聚合层 | 重写 sync_specs/dealers（增量），新增 sync_prices |
| `app/scrapers/autohome.py` | 汽车之家采集器 | 改写入调用 |
| `app/scrapers/dongchedi.py` | 懂车帝采集器 | 改写入调用 |
| `app/scrapers/yiche.py` | 易车网采集器 | 改写入调用 |
| `app/orchestrator.py` | 任务入口 | 适配新流程 |
| `app/routers/api.py` | API 路由 | 加新接口，改原始数据查询 |
| `app/static/index.html` | 前端 SPA | 车型合并UI、原始数据Tab、Tab 重组 |

---

### Task 1: ORM 模型重写

**Files:**
- Modify: `app/models.py`

- [ ] **Step 1: 删除6个旧 origin Model**

删除以下 class 及其 `__table_args__`：
- `AhCarSpec` (origin_ah_spec)
- `AhDealer` (origin_ah_dealer)
- `DcdCarSpec` (origin_dcd_spec)
- `DcdDealer` (origin_dcd_dealer)
- `YcCarSpec` (origin_yc_spec)
- `YcDealer` (origin_yc_dealer)

同时删除对应的注释分隔符（`# ========== Platform Layer: 汽车之家 ==========` 等）。

- [ ] **Step 2: 新增3个 origin Model**

在 `# ========== 配置表 ==========` 之后、`# ========== Unified Layer ==========` 之前，添加：

```python
# ========== 快照层（只追加，platform 字段区分三平台） ==========

class OriginSpec(Base):
    """平台车型快照 — 每次采集纯追加，保留完整历史"""
    __tablename__ = "origin_spec"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False, comment="关联 crawl_task.id")
    crawl_date = Column(Date, nullable=False, comment="采集日期")
    platform = Column(String(20), nullable=False, comment="autohome/dongchedi/yiche")
    series_id = Column(Integer, nullable=False, comment="关联 car_series.id")
    platform_spec_id = Column(String(50), nullable=False, comment="平台车型ID")
    name = Column(String(200), comment="平台原始车型名称")
    guide_price = Column(Float, comment="指导价（万元）")
    is_active = Column(Boolean, default=True, comment="平台上是否在售")
    created_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        Index("ix_os_task_platform_specid", "task_id", "platform", "platform_spec_id"),
        Index("ix_os_crawl_platform", "crawl_date", "platform"),
        Index("ix_os_series", "series_id"),
    )


class OriginDealer(Base):
    """平台经销商快照 — 每次采集纯追加"""
    __tablename__ = "origin_dealer"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False, comment="关联 crawl_task.id")
    crawl_date = Column(Date, nullable=False, comment="采集日期")
    platform = Column(String(20), nullable=False, comment="autohome/dongchedi/yiche")
    platform_dealer_id = Column(String(50), nullable=False, comment="平台经销商ID")
    name = Column(String(200), comment="平台原始经销商名称")
    short_name = Column(String(100), comment="核心商号")
    province = Column(String(50), comment="省份")
    city = Column(String(50), comment="城市")
    dealer_type = Column(String(20), comment="类型")
    address = Column(String(500), comment="地址")
    created_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        Index("ix_od_task_platform_dealerid", "task_id", "platform", "platform_dealer_id"),
        Index("ix_od_crawl_platform", "crawl_date", "platform"),
        Index("ix_od_city", "city"),
    )


class OriginPrice(Base):
    """平台报价快照 — 每次采集纯追加"""
    __tablename__ = "origin_price"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False, comment="关联 crawl_task.id")
    crawl_date = Column(Date, nullable=False, comment="采集日期")
    platform = Column(String(20), nullable=False, comment="autohome/dongchedi/yiche")
    series_id = Column(Integer, nullable=False, comment="关联 car_series.id")
    platform_dealer_id = Column(String(50), nullable=False, comment="平台经销商ID")
    platform_spec_id = Column(String(50), comment="平台车型ID")
    spec_name = Column(String(200), comment="平台原始车型名称")
    dealer_price = Column(Float, comment="经销商报价（万元）")
    guide_price = Column(Float, comment="指导价（万元）")
    discount = Column(Float, comment="优惠金额（万元）")
    raw_data = Column(Text, comment="原始 JSON")
    created_at = Column(DateTime, default=_cn_now)

    __table_args__ = (
        Index("ix_op_task_platform", "task_id", "platform"),
        Index("ix_op_crawl_platform", "crawl_date", "platform"),
        Index("ix_op_platform_dealer", "platform_dealer_id"),
        Index("ix_op_series", "series_id"),
    )
```

- [ ] **Step 3: 修改 CarSpec — 删 normalized_name，加 match_status**

在 `CarSpec` 中：
- 删除 `normalized_name = Column(String(200), ...)` 行
- 在 `yiche_car_id` 之后添加：
```python
    match_status = Column(String(20), default="auto",
                          comment="匹配状态：auto/manual（人工合并后标记manual）")
```
- 在 `__table_args__` 中删除 `Index("ix_car_spec_normalized", "normalized_name")` 如果存在的话

- [ ] **Step 4: 修改 DealerPrice — 加 task_id，改唯一约束，删 raw_data**

在 `DealerPrice` 中：
- `id` 改为 `Column(BigInteger, ...)`
- 在 `id` 之后添加 `task_id = Column(Integer, nullable=False, default=0, comment="关联 crawl_task.id")`
- 删除 `raw_data = Column(Text, ...)` 行
- 修改 `__table_args__` 中唯一约束：
```python
        UniqueConstraint("task_id", "dealer_id", "series_id", "spec_id", "source",
                         name="uk_task_dealer_series_spec_source"),
```

- [ ] **Step 5: 验证 models.py 语法**

Run: `cd /f/tjj/car-price-monitor && python -c "from app.models import *; print('OK')"`
Expected: `OK`（不报 import 错误）

- [ ] **Step 6: Commit**

```bash
git add app/models.py
git commit -m "refactor: ORM 模型重写 — 3个新origin表、改CarSpec/DealerPrice、删6个旧Model"
```

---

### Task 2: 数据库迁移脚本

**Files:**
- Modify: `app/main.py`

- [ ] **Step 1: 在 _migrate_add_columns 的 migrations 列表末尾追加新迁移**

在 `"DROP TABLE IF EXISTS origin_yc_price",` 之后添加：

```python
        # --- 2026-03-31: 三层架构重整 ---
        # 新建 origin 快照表（由 create_all 自动处理，这里只做已有表的改动）
        # CarSpec: 删 normalized_name，加 match_status
        "ALTER TABLE car_spec ADD COLUMN match_status VARCHAR(20) DEFAULT 'auto' COMMENT '匹配状态：auto/manual'",
        "ALTER TABLE car_spec DROP COLUMN normalized_name",
        # DealerPrice: 加 task_id，改 id 为 BIGINT，删 raw_data，改唯一约束
        "ALTER TABLE dealer_price ADD COLUMN task_id INT NOT NULL DEFAULT 0 COMMENT '关联 crawl_task.id' AFTER id",
        "ALTER TABLE dealer_price MODIFY COLUMN id BIGINT AUTO_INCREMENT",
        "ALTER TABLE dealer_price DROP COLUMN raw_data",
        # 清理旧数据避免唯一约束冲突：历史数据 task_id 全为0，保留每个 (dealer_id, series_id, spec_id, source) 的最新一条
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
```

- [ ] **Step 2: 验证 main.py 加载无报错**

Run: `cd /f/tjj/car-price-monitor && python -c "from app.main import app; print('OK')"`
Expected: `OK`

- [ ] **Step 3: Commit**

```bash
git add app/main.py
git commit -m "migrate: 三层架构迁移DDL — 新origin表/CarSpec改字段/DealerPrice加task_id/删旧表"
```

---

### Task 3: db_ops.py — 新写入函数

**Files:**
- Modify: `app/scrapers/db_ops.py`

- [ ] **Step 1: 更新 import**

将旧 Model import：
```python
from app.models import (
    AhCarSpec, AhDealer,
    DcdCarSpec, DcdDealer,
    YcCarSpec, YcDealer,
    ApiCallLog, DealerPrice,
)
```
改为：
```python
from app.models import (
    OriginSpec, OriginDealer, OriginPrice,
    ApiCallLog, DealerPrice,
)
```

- [ ] **Step 2: 删除所有旧平台 upsert 和 deactivate 函数**

删除以下函数（连同函数体）：
- `upsert_ah_spec`
- `deactivate_ah_missing`
- `upsert_ah_dealer`
- `upsert_dcd_spec`
- `deactivate_dcd_missing`
- `upsert_dcd_dealer`
- `upsert_yc_spec`
- `deactivate_yc_missing`
- `upsert_yc_dealer`
- `upsert_dealer_price` — sync_prices 改用 bulk_save_objects，不再需要此函数

删除对应的分隔注释（`# ========== 汽车之家平台表 upsert ==========` 等）。
同时删除 `from sqlalchemy.dialects.mysql import insert as mysql_insert`（不再有 upsert 操作）。

- [ ] **Step 3: 添加3个通用 insert_origin_* 函数**

在 `normalize_spec_name` 函数之后，`extract_short_name` 之前添加：

```python
# ========== 快照层写入（纯 INSERT，不 upsert） ==========

def insert_origin_spec(db: Session, task_id: int, crawl_date, platform: str,
                       series_id: int, platform_spec_id, name: str,
                       guide_price: float = None, is_active: bool = True):
    db.add(OriginSpec(
        task_id=task_id, crawl_date=crawl_date, platform=platform,
        series_id=series_id, platform_spec_id=str(platform_spec_id),
        name=name, guide_price=guide_price, is_active=is_active,
    ))


def insert_origin_dealer(db: Session, task_id: int, crawl_date, platform: str,
                         platform_dealer_id, name: str, short_name: str,
                         province: str, city: str, dealer_type: str = "4S店",
                         address: str = ""):
    db.add(OriginDealer(
        task_id=task_id, crawl_date=crawl_date, platform=platform,
        platform_dealer_id=str(platform_dealer_id),
        name=name, short_name=short_name,
        province=province or "", city=city or "",
        dealer_type=dealer_type, address=address or "",
    ))


def insert_origin_price(db: Session, task_id: int, crawl_date, platform: str,
                        series_id: int, platform_dealer_id, platform_spec_id,
                        spec_name: str, dealer_price_val: float,
                        guide_price: float = None, discount: float = None,
                        raw_data: str = None):
    db.add(OriginPrice(
        task_id=task_id, crawl_date=crawl_date, platform=platform,
        series_id=series_id,
        platform_dealer_id=str(platform_dealer_id),
        platform_spec_id=str(platform_spec_id) if platform_spec_id else None,
        spec_name=spec_name, dealer_price=dealer_price_val,
        guide_price=guide_price, discount=discount,
        raw_data=raw_data,
    ))
```

- [ ] **Step 4: 修改 cleanup_origin_tables**

替换整个 cleanup 区域：

```python
# ========== Origin 表过期数据清理 ==========

ORIGIN_RETENTION_DAYS = int(os.getenv("ORIGIN_RETENTION_DAYS", "60"))


def cleanup_origin_tables(db_factory, retention_days: int = None) -> dict:
    """清理超过 retention_days 天的 origin 快照数据（按 crawl_date），返回各表删除行数"""
    days = retention_days if retention_days is not None else ORIGIN_RETENTION_DAYS
    cutoff_date = (_cn_now() - timedelta(days=days)).date()
    stats = {}
    db = db_factory()
    try:
        for model in [OriginSpec, OriginDealer, OriginPrice]:
            table_name = model.__tablename__
            deleted = db.query(model).filter(
                model.crawl_date < cutoff_date
            ).delete(synchronize_session=False)
            stats[table_name] = deleted
        deleted_logs = db.query(ApiCallLog).filter(
            ApiCallLog.created_at < _cn_now() - timedelta(days=days)
        ).delete(synchronize_session=False)
        stats["api_call_log"] = deleted_logs
        db.commit()
        total = sum(stats.values())
        if total > 0:
            logger.info(f"[cleanup] 清理 {days} 天前数据: {stats}")
    except Exception as e:
        db.rollback()
        logger.error(f"[cleanup] 清理失败: {e}")
    finally:
        db.close()
    return stats
```

- [ ] **Step 5: 验证 db_ops.py import**

Run: `cd /f/tjj/car-price-monitor && python -c "from app.scrapers.db_ops import insert_origin_spec, insert_origin_dealer, insert_origin_price; print('OK')"`
Expected: `OK`

- [ ] **Step 6: Commit**

```bash
git add app/scrapers/db_ops.py
git commit -m "refactor: db_ops 改为通用 insert_origin_* + 按 crawl_date 清理"
```

---

### Task 4: sync.py — 增量 Sync + sync_prices

**Files:**
- Modify: `app/scrapers/sync.py`

- [ ] **Step 1: 完全重写 sync.py**

用以下内容替换整个文件：

```python
"""
Sync 聚合模块 — 增量模式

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

            # manual 记录：精确匹配未命中就跳过，不做模糊匹配也不新建
            # （避免为已人工合并的车型创建重复记录）
            existing_manual = db.query(CarSpec).filter(
                CarSpec.series_id == o.series_id,
                CarSpec.match_status == "manual",
            ).all()
            # 检查这个 origin 的平台ID是否属于某个 manual 记录的其他平台
            # 如果是，说明这个 origin 已被人工归到某个 manual spec 下，跳过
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
    return str(getattr(spec, field, "")) == str(platform_spec_id)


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
```

- [ ] **Step 2: 验证 sync.py import**

Run: `cd /f/tjj/car-price-monitor && python -c "from app.scrapers.sync import sync_specs, sync_dealers, sync_prices; print('OK')"`
Expected: `OK`

- [ ] **Step 3: Commit**

```bash
git add app/scrapers/sync.py
git commit -m "refactor: sync.py 增量模式 — sync_specs/dealers 不再推翻重建，新增 sync_prices"
```

---

### Task 5: 三平台 Scraper 适配

**Files:**
- Modify: `app/scrapers/autohome.py`
- Modify: `app/scrapers/dongchedi.py`
- Modify: `app/scrapers/yiche.py`

这三个文件改动模式相同：import 改为新函数，调用处从 `upsert_ah_spec(...)` 改为 `insert_origin_spec(..., platform="autohome")`。

- [ ] **Step 1: 修改 autohome.py**

1. Import 改为：
```python
from app.scrapers.db_ops import (
    insert_origin_spec, insert_origin_dealer, insert_origin_price,
    log_api_call, extract_short_name,
)
```
（删除 `upsert_ah_spec`, `deactivate_ah_missing`, `upsert_ah_dealer`, `upsert_dealer_price` 的 import）

2. 删除 `from app.models import ... AhCarSpec ...` 中的旧 Model import，保留 `CarSeries, City, Dealer, CarSpec`

3. 在 `fetch_specs` 方法中，找到所有 `upsert_ah_spec(db, ...)` 调用，替换为：
```python
insert_origin_spec(db, task_id=self.task_id, crawl_date=_cn_today(),
                   platform="autohome", series_id=series.id,
                   platform_spec_id=spec_id, name=name,
                   guide_price=guide_price, is_active=True)
```
删除 `deactivate_ah_missing(...)` 调用。

4. 在 `fetch_dealers` 方法中，找到所有 `upsert_ah_dealer(db, ...)` 调用，替换为：
```python
insert_origin_dealer(db, task_id=self.task_id, crawl_date=_cn_today(),
                     platform="autohome", platform_dealer_id=dealer_id,
                     name=name, short_name=extract_short_name(name),
                     province=province, city=city,
                     dealer_type=dealer_type, address=address)
```

5. 在 `fetch_prices` 方法中，找到所有 `upsert_dealer_price(db, ...)` 调用，替换为：
```python
insert_origin_price(db, task_id=self.task_id, crawl_date=_cn_today(),
                    platform="autohome", series_id=series.id,
                    platform_dealer_id=str(dealer.autohome_dealer_id),
                    platform_spec_id=str(spec_id),
                    spec_name=spec_name,
                    dealer_price_val=price, guide_price=guide_price,
                    discount=discount, raw_data=json.dumps(raw_item, ensure_ascii=False))
```

**重要清理**：fetch_prices 的改动范围较大：
- **保留**：从 Dealer 表查询遍历列表（仍按 unified dealer × series 维度请求 API）
- **保留**：HTTP 请求和响应解析逻辑
- **删除**：spec_id 到 unified car_spec.id 的映射逻辑（spec_map 构建和查找），这是 sync_prices 的工作
- **删除**：所有 `upsert_dealer_price(...)` 调用
- **新增**：`insert_origin_price(...)` 调用，platform_dealer_id 取 `dealer.autohome_dealer_id`，platform_spec_id 取 API 返回的原始 specId
- **删除**：`from app.scrapers.db_ops import upsert_dealer_price` 的 import

- [ ] **Step 2: 修改 dongchedi.py**

同样模式。platform="dongchedi"。注意 DCD 的 dealer_id 是字符串类型，platform_dealer_id 直接传入。

- [ ] **Step 3: 修改 yiche.py**

同样模式。platform="yiche"。

- [ ] **Step 4: 验证三个 scraper import**

Run: `cd /f/tjj/car-price-monitor && python -c "from app.scrapers.autohome import AutohomeScraper; from app.scrapers.dongchedi import DongchediScraper; from app.scrapers.yiche import YicheScraper; print('OK')"`
Expected: `OK`

- [ ] **Step 5: Commit**

```bash
git add app/scrapers/autohome.py app/scrapers/dongchedi.py app/scrapers/yiche.py
git commit -m "refactor: 三平台 scraper 改用 insert_origin_* 写入快照表"
```

---

### Task 6: orchestrator.py 适配

**Files:**
- Modify: `app/orchestrator.py`

- [ ] **Step 1: 更新 import**

删除旧 Model import（AhCarSpec, AhDealer, DcdCarSpec 等），改为：
```python
from app.models import (
    CarSeries, CrawlTask,
    OriginSpec, OriginDealer, OriginPrice,
    CarSpec, Dealer, DealerPrice,
)
```

- [ ] **Step 2: 修改 _count_origin_tables**

改为查询新的 origin 表：
```python
def _count_origin_tables(db_factory, task_id: int) -> dict:
    db = db_factory()
    try:
        from sqlalchemy import func
        specs = db.query(func.count(OriginSpec.id)).filter(OriginSpec.task_id == task_id).scalar() or 0
        dealers = db.query(func.count(OriginDealer.id)).filter(OriginDealer.task_id == task_id).scalar() or 0
        prices = db.query(func.count(OriginPrice.id)).filter(OriginPrice.task_id == task_id).scalar() or 0
        return {"specs": specs, "dealers": dealers, "prices": prices}
    finally:
        db.close()
```

- [ ] **Step 3: 修改 run_specs 中的 sync 调用**

将：
```python
spec_stats = sync_specs(db_factory, series_ids)
```
改为：
```python
spec_stats = sync_specs(db_factory, task_id, series_ids)
```
（sync_specs 新签名需要 task_id）

- [ ] **Step 4: 修改 run_dealers 中的 sync 调用**

将：
```python
dealer_stats = sync_dealers(db_factory)
```
改为：
```python
dealer_stats = sync_dealers(db_factory, task_id)
```

- [ ] **Step 5: 修改 run_prices — 去掉 DELETE，加 sync_prices**

删除 run_prices 中的 DELETE dealer_price 逻辑：
```python
        # 清除当天旧数据（按 source 过滤）
        today = _cn_today()
        _update_task_progress(db_factory, task_id, "清除当天旧报价...")
        db = db_factory()
        try:
            db.execute(sa_delete(DealerPrice).where(
                DealerPrice.crawl_date == today,
                DealerPrice.source.in_(sources),
            ))
            db.commit()
        finally:
            db.close()
```

替换为在采集完成后调用 sync_prices：
```python
        # 映射聚合到 dealer_price
        from app.scrapers.sync import sync_prices
        _update_task_progress(db_factory, task_id, "同步报价...")
        price_stats = sync_prices(db_factory, task_id)
```

统计部分改为使用 price_stats：
```python
        total_prices = price_stats.get("written", 0)
```

- [ ] **Step 6: 验证 orchestrator.py import**

Run: `cd /f/tjj/car-price-monitor && python -c "from app.orchestrator import run_specs, run_dealers, run_prices; print('OK')"`
Expected: `OK`

- [ ] **Step 7: Commit**

```bash
git add app/orchestrator.py
git commit -m "refactor: orchestrator 适配增量 sync + sync_prices"
```

---

### Task 7: API 路由 — 新接口 + 适配

**Files:**
- Modify: `app/routers/api.py`

- [ ] **Step 1: 更新 import**

删除旧 Model import（AhCarSpec, AhDealer, DcdCarSpec 等），添加新 Model：
```python
from app.models import (
    CrawlTask, CarSeries, CarSpec, Dealer, DealerPrice, City,
    OriginSpec, OriginDealer, OriginPrice, ApiCallLog,
)
```

- [ ] **Step 2: 删除 _count_matched 辅助函数**

删除 `_count_matched` 函数及其内部的 `MATCH_MAP` 字典（引用旧 origin 表）。在 API 中使用该函数的地方改为查询新 origin 表：

```python
def _count_origin(db, task_id: int, platform: str = None) -> dict:
    """统计某任务的 origin 数据量"""
    q_spec = db.query(func.count(OriginSpec.id)).filter(OriginSpec.task_id == task_id)
    q_dealer = db.query(func.count(OriginDealer.id)).filter(OriginDealer.task_id == task_id)
    q_price = db.query(func.count(OriginPrice.id)).filter(OriginPrice.task_id == task_id)
    if platform:
        q_spec = q_spec.filter(OriginSpec.platform == platform)
        q_dealer = q_dealer.filter(OriginDealer.platform == platform)
        q_price = q_price.filter(OriginPrice.platform == platform)
    return {
        "specs": q_spec.scalar() or 0,
        "dealers": q_dealer.scalar() or 0,
        "prices": q_price.scalar() or 0,
    }
```

- [ ] **Step 3: 新增 POST /api/specs/merge**

```python
@router.post("/specs/merge")
def merge_specs(body: dict, db: Session = Depends(get_db)):
    """车型合并：将多个 car_spec 合并为一个，三平台ID归拢"""
    spec_ids = body.get("spec_ids", [])
    keep_name = body.get("keep_name", "")
    if len(spec_ids) < 2:
        return {"ok": False, "msg": "至少选择2个车型"}

    specs = db.query(CarSpec).filter(CarSpec.id.in_(spec_ids)).all()
    if len(specs) < 2:
        return {"ok": False, "msg": "未找到足够的车型记录"}

    # 选择第一个作为保留记录，归拢所有平台ID
    keep = specs[0]
    if keep_name:
        keep.name = keep_name
    keep.match_status = "manual"

    for s in specs[1:]:
        if s.autohome_spec_id and not keep.autohome_spec_id:
            keep.autohome_spec_id = s.autohome_spec_id
        if s.dongchedi_car_id and not keep.dongchedi_car_id:
            keep.dongchedi_car_id = s.dongchedi_car_id
        if s.yiche_car_id and not keep.yiche_car_id:
            keep.yiche_car_id = s.yiche_car_id
        if s.guide_price and not keep.guide_price:
            keep.guide_price = s.guide_price
        # 迁移关联报价
        db.query(DealerPrice).filter(DealerPrice.spec_id == s.id).update(
            {"spec_id": keep.id}, synchronize_session=False
        )
        db.delete(s)

    db.commit()
    return {"ok": True, "msg": f"已合并 {len(specs)} 个车型", "keep_id": keep.id}
```

- [ ] **Step 4: 新增 POST /api/prices/resync**

```python
@router.post("/prices/resync")
async def resync_prices(body: dict):
    """重新同步某个任务的报价（修正映射后使用）"""
    task_id = body.get("task_id")
    if not task_id:
        return {"ok": False, "msg": "缺少 task_id"}
    from app.scrapers.sync import sync_prices
    stats = sync_prices(SessionLocal, task_id)
    return {"ok": True, "stats": stats}
```

- [ ] **Step 5: 新增原始数据查询 API**

```python
@router.get("/origin/specs")
def list_origin_specs(
    task_id: int = None, platform: str = None,
    crawl_date: str = None, series_id: int = None,
    page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    q = db.query(OriginSpec)
    if task_id: q = q.filter(OriginSpec.task_id == task_id)
    if platform: q = q.filter(OriginSpec.platform == platform)
    if crawl_date: q = q.filter(OriginSpec.crawl_date == crawl_date)
    if series_id: q = q.filter(OriginSpec.series_id == series_id)
    total = q.count()
    rows = q.order_by(OriginSpec.id.desc()).offset((page-1)*size).limit(size).all()
    return {"total": total, "items": [
        {"id": r.id, "task_id": r.task_id, "crawl_date": str(r.crawl_date),
         "platform": r.platform, "series_id": r.series_id,
         "platform_spec_id": r.platform_spec_id, "name": r.name,
         "guide_price": r.guide_price, "is_active": r.is_active}
        for r in rows
    ]}


@router.get("/origin/dealers")
def list_origin_dealers(
    task_id: int = None, platform: str = None,
    crawl_date: str = None, city: str = None,
    page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    q = db.query(OriginDealer)
    if task_id: q = q.filter(OriginDealer.task_id == task_id)
    if platform: q = q.filter(OriginDealer.platform == platform)
    if crawl_date: q = q.filter(OriginDealer.crawl_date == crawl_date)
    if city: q = q.filter(OriginDealer.city == city)
    total = q.count()
    rows = q.order_by(OriginDealer.id.desc()).offset((page-1)*size).limit(size).all()
    return {"total": total, "items": [
        {"id": r.id, "task_id": r.task_id, "crawl_date": str(r.crawl_date),
         "platform": r.platform, "platform_dealer_id": r.platform_dealer_id,
         "name": r.name, "city": r.city, "province": r.province}
        for r in rows
    ]}


@router.get("/origin/prices")
def list_origin_prices(
    task_id: int = None, platform: str = None,
    crawl_date: str = None, series_id: int = None,
    page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    q = db.query(OriginPrice)
    if task_id: q = q.filter(OriginPrice.task_id == task_id)
    if platform: q = q.filter(OriginPrice.platform == platform)
    if crawl_date: q = q.filter(OriginPrice.crawl_date == crawl_date)
    if series_id: q = q.filter(OriginPrice.series_id == series_id)
    total = q.count()
    rows = q.order_by(OriginPrice.id.desc()).offset((page-1)*size).limit(size).all()
    return {"total": total, "items": [
        {"id": r.id, "task_id": r.task_id, "crawl_date": str(r.crawl_date),
         "platform": r.platform, "series_id": r.series_id,
         "platform_dealer_id": r.platform_dealer_id,
         "spec_name": r.spec_name, "dealer_price": r.dealer_price,
         "guide_price": r.guide_price, "discount": r.discount}
        for r in rows
    ]}
```

- [ ] **Step 6: 清理 API 中其他引用旧 origin 表的地方**

全局搜索 api.py 中引用 `AhCarSpec`, `AhDealer`, `DcdCarSpec`, `DcdDealer`, `YcCarSpec`, `YcDealer` 的地方，逐一替换为查询新 origin 表。

- [ ] **Step 7: 验证 api.py**

Run: `cd /f/tjj/car-price-monitor && python -c "from app.routers.api import router; print('OK')"`
Expected: `OK`

- [ ] **Step 8: Commit**

```bash
git add app/routers/api.py
git commit -m "feat: API 新增 specs/merge、prices/resync、origin 查询接口"
```

---

### Task 8: 前端 — Tab 重组 + 车型合并 + 原始数据

**Files:**
- Modify: `app/static/index.html`

这是单文件 SPA，改动较大，分步进行。

- [ ] **Step 1: Tab 重组**

找到 `el-tabs` 组件定义处，将 Tab 标签改为：
- 概览
- 采集
- 经销商/车型（合并原来的"车系车型"和"经销商管理"）
- 原始数据（新Tab）
- 报价

注意保持 `v-model` 的 tab name 值与内容面板对应。

- [ ] **Step 2: 车型管理 — 添加合并功能**

在车型列表的 el-table 中：
- 添加 selection 列（checkbox）
- 在表格上方添加合并操作栏（选中 ≥ 2 条时显示）
- 合并按钮点击后弹窗确认，调用 `POST /api/specs/merge`
- 合并弹窗中可编辑保留名称

关键 Vue data：
```javascript
specMergeIds: [],      // 选中的 spec id 列表
specMergeDialog: false, // 合并弹窗
specMergeKeepName: '', // 保留名称
```

关键方法：
```javascript
async mergeSpecs() {
    const res = await fetch('/api/specs/merge', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            spec_ids: this.specMergeIds,
            keep_name: this.specMergeKeepName
        })
    }).then(r => r.json());
    if (res.ok) {
        this.$message.success(res.msg);
        this.specMergeDialog = false;
        this.loadSpecs(); // 刷新列表
    } else {
        this.$message.error(res.msg);
    }
}
```

- [ ] **Step 3: 原始数据 Tab**

新增原始数据面板，包含三个子 Tab（车型快照 / 经销商快照 / 报价快照），每个子 Tab 包含：
- 筛选栏：任务ID、日期、平台下拉
- el-table 分页展示
- 调用 `/api/origin/specs`、`/api/origin/dealers`、`/api/origin/prices`

- [ ] **Step 4: 经销商/车型 Tab 合并**

将原来分开的"车系车型"和"经销商管理"内容放到同一个 Tab 下，用子 Tab 切换：
- 子Tab 1: 经销商（保留现有经销商工作台 v7 全部功能）
- 子Tab 2: 车型（保留现有车型管理 + 新增合并功能）

- [ ] **Step 5: 验证前端页面可正常加载**

用浏览器访问 `http://localhost:8088/` 验证：
- 5个 Tab 正常切换
- 车型合并按钮可见
- 原始数据 Tab 可加载

- [ ] **Step 6: Commit**

```bash
git add app/static/index.html
git commit -m "feat: 前端 Tab 重组 + 车型合并UI + 原始数据Tab"
```

---

### Task 9: 端到端验证

- [ ] **Step 1: Docker 构建验证**

Run: `cd /f/tjj/car-price-monitor && docker-compose build`
Expected: 构建成功

- [ ] **Step 2: 启动服务验证迁移**

Run: `docker-compose up -d && docker-compose logs -f --tail=50 app`
Expected: 看到 init_db 和 migration 日志无报错

- [ ] **Step 3: 验证新表已创建**

通过 API 或 MySQL 客户端确认 origin_spec、origin_dealer、origin_price 三张表存在。

- [ ] **Step 4: 手动触发单车系 specs 采集**

在前端采集管理中选择一个车系触发 specs 采集，确认：
- origin_spec 表有数据写入
- car_spec 增量更新（不清空已有映射）

- [ ] **Step 5: 手动触发 dealers 采集**

确认 origin_dealer 有数据、dealer 表增量更新。

- [ ] **Step 6: 手动触发 prices 采集**

确认 origin_price 有数据、dealer_price 通过 sync_prices 生成、task_id 正确。

- [ ] **Step 7: 验证车型合并**

在前端车型管理中选择2个车型合并，确认 match_status 变为 manual，平台ID归拢。

- [ ] **Step 8: Commit 验证通过标记**

```bash
git commit --allow-empty -m "verify: 三层架构重整端到端验证通过"
```
