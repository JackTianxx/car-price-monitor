# 系统架构说明

本文面向**代码贡献者**，描述系统的整体设计、数据流和关键算法。

---

## 整体架构

系统采用三层架构：

```
┌─────────────────────────────────────────────────────┐
│                   配置层 (Config Layer)               │
│              city（340城）/ car_series（车系）          │
└─────────────────────────────────────────────────────┘
                          ↓ 采集输入
┌─────────────────────────────────────────────────────┐
│                   快照层 (Origin Layer)               │
│    origin_spec / origin_dealer / origin_price        │
│         三平台原始数据，platform 字段区分来源             │
└─────────────────────────────────────────────────────┘
                          ↓ Sync 聚合
┌─────────────────────────────────────────────────────┐
│                   统一层 (Unified Layer)              │
│          car_spec / dealer / dealer_price            │
│              跨平台去重后的业务数据                      │
└─────────────────────────────────────────────────────┘
```

---

## 三阶段采集流程

采集分三个独立阶段，前端有三个独立按钮触发，定时任务串行执行：

### Phase 1: specs（车型）

```
orchestrator.run_specs()
  ├── autohome.fetch_specs()  ─┐
  ├── dongchedi.fetch_specs() ─┼── asyncio.gather（三平台并行）
  └── yiche.fetch_specs()    ─┘
            ↓
    insert_origin_spec()  →  origin_spec 表
            ↓
    sync.sync_specs()     →  car_spec 表（跨平台合并）
```

### Phase 2: dealers（经销商）

```
orchestrator.run_dealers()
  ├── autohome.fetch_dealers()   按省份（32省）查询
  ├── dongchedi.fetch_dealers()  按城市（80城）查询
  └── yiche.fetch_dealers()      按城市（80城）查询
            ↓
    insert_origin_dealer()  →  origin_dealer 表
            ↓
    sync.sync_dealers()     →  dealer 表（跨平台去重）
```

### Phase 3: prices（报价）

```
orchestrator.run_prices()
  ├── autohome.fetch_prices()   dealer × series 维度
  ├── dongchedi.fetch_prices()  dealer × series 维度
  └── yiche.fetch_prices()      dealer 全量 HTML 页
            ↓
    insert_origin_price()  →  origin_price 表
            ↓
    sync.sync_prices()     →  dealer_price 表（映射到统一 dealer）
```

---

## Sync 匹配算法

### spec 匹配（sync_specs）

```
for each origin_spec:
  1. platform_id 精确匹配 → 找到则更新
  2. 模糊匹配：guide_price 偏差 ≤5% AND 名称相似度 >0.85 → 找到则填空槽
  3. 以上都未匹配 → 新建 car_spec
```

名称规范化（`normalize_spec_name`）：去年款 → 去空格 → "版"替换为"款"

### dealer 匹配（sync_dealers）

```
for each origin_dealer:
  1. platform_id 精确匹配 → 找到则更新
  2. fuzzy_match_dealer：同城市 AND short_name 相似度 >0.85 → 找到则填空槽
  3. 以上都未匹配 → 新建 dealer
```

short_name 提取（`extract_short_name`）：去"4S"前缀 → 去品牌名 → 去城市名 → 去通用后缀

---

## 关键文件索引

| 文件 | 职责 |
|------|------|
| `app/scrapers/base.py` | 公共工具：熔断器、限速器、safe_request、代理池 Transport |
| `app/scrapers/autohome.py` | 汽车之家采集器（Semaphore=15） |
| `app/scrapers/dongchedi.py` | 懂车帝采集器（Semaphore=10） |
| `app/scrapers/yiche.py` | 易车采集器（Semaphore=8，prices 用 HTML 全量页） |
| `app/scrapers/db_ops.py` | 快照层写入（insert_origin_*）+ fuzzy_match_dealer |
| `app/scrapers/sync.py` | 三阶段 Sync 聚合逻辑 |
| `app/orchestrator.py` | 任务编排入口（run_specs/run_dealers/run_prices） |
| `app/models.py` | 全部 ORM 模型定义 |
| `app/routers/api.py` | REST API 路由实现 |

---

## 并发参数

| 平台 | Semaphore | timeout | retry |
|------|-----------|---------|-------|
| autohome | 15 | 15s | 3 |
| dongchedi | 10 | 15s | 3 |
| yiche | 8 | 5s | 1 |

---

## 新增平台爬虫接口约定

新平台 scraper 需实现以下三个异步方法：

```python
async def fetch_specs(
    series_list: list[dict],   # [{"id": int, "ah_id": str, ...}]
    session: AsyncSession
) -> list[dict]:               # origin_spec 格式的记录列表

async def fetch_dealers(
    series_list: list[dict],
    session: AsyncSession
) -> list[dict]:               # origin_dealer 格式的记录列表

async def fetch_prices(
    dealer_specs: list[dict],  # dealer × series 组合
    session: AsyncSession
) -> list[dict]:               # origin_price 格式的记录列表
```

写入快照表统一使用 `db_ops.insert_origin_*` 函数，不直接操作统一层表。
