# 三层数据架构重整设计

## 背景与目标

当前系统的核心问题：
1. **sync 推翻重建**：每次 sync_specs/sync_dealers 都清空 unified 层所有平台ID 再重新匹配，人工纠错被覆盖
2. **报价无原始快照**：run_prices 直写 dealer_price，DELETE 旧数据再 INSERT，无法溯源
3. **origin 表臃肿**：3平台×2类型=6张表，结构高度重复，未来加 origin_price 要再加3张
4. **匹配逻辑过于复杂**：normalized_name 存在 origin 表中，归一化逻辑分散

目标：
- 每次采集保留完整原始快照，只追加不覆盖
- 主数据（车型/经销商映射）稳定，只增量丰富，人工操作不被自动覆盖
- 合并 origin 表，简化 schema
- 报价各平台独立保留，全链路可溯源

## 数据架构总览

```
┌─────────────────────────────────────────────────┐
│                    快照层（只追加）                │
│  origin_spec  |  origin_dealer  |  origin_price  │
│  (platform 字段区分三平台)                        │
└──────────────┬──────────────────┬────────────────┘
               │ sync_specs       │ sync_prices
               │ sync_dealers     │
┌──────────────▼──────────────┐ ┌─▼────────────────┐
│      主数据层（稳定）         │ │   业务层（报价）    │
│  car_spec  |  dealer        │ │  dealer_price     │
│  (增量更新，人工可纠正)       │ │  (task_id 可溯源)  │
└─────────────────────────────┘ └──────────────────┘
```

## 表结构设计

### 配置层（不变）

- `city` — 340城，三平台城市ID映射
- `car_series` — 13车系，三平台车系ID映射

### 快照层（3张表，替代原来的6张）

#### origin_spec — 平台车型快照

| 字段 | 类型 | 说明 |
|------|------|------|
| id | INT PK AUTO | |
| task_id | INT NOT NULL | 关联 crawl_task.id |
| crawl_date | DATE NOT NULL | 采集日期 |
| platform | VARCHAR(20) NOT NULL | autohome / dongchedi / yiche |
| series_id | INT NOT NULL | 关联 car_series.id |
| platform_spec_id | VARCHAR(50) NOT NULL | 平台车型ID（AH specId / DCD car_id / YC carId） |
| name | VARCHAR(200) | 平台原始车型名称 |
| guide_price | FLOAT | 指导价（万元） |
| is_active | BOOLEAN DEFAULT TRUE | 平台上是否在售 |
| created_at | DATETIME | |

索引：`(task_id, platform, platform_spec_id)`, `(crawl_date, platform)`, `(series_id)`

无唯一约束 — 每次采集纯追加，不 upsert。

#### origin_dealer — 平台经销商快照

| 字段 | 类型 | 说明 |
|------|------|------|
| id | INT PK AUTO | |
| task_id | INT NOT NULL | 关联 crawl_task.id |
| crawl_date | DATE NOT NULL | 采集日期 |
| platform | VARCHAR(20) NOT NULL | autohome / dongchedi / yiche |
| platform_dealer_id | VARCHAR(50) NOT NULL | 平台经销商ID |
| name | VARCHAR(200) | 平台原始经销商名称 |
| short_name | VARCHAR(100) | 核心商号（extract_short_name 结果） |
| province | VARCHAR(50) | 省份 |
| city | VARCHAR(50) | 城市 |
| dealer_type | VARCHAR(20) | 类型（4S店等） |
| address | VARCHAR(500) | 地址 |
| created_at | DATETIME | |

索引：`(task_id, platform, platform_dealer_id)`, `(crawl_date, platform)`, `(city)`

#### origin_price — 平台报价快照（新增）

| 字段 | 类型 | 说明 |
|------|------|------|
| id | BIGINT PK AUTO | |
| task_id | INT NOT NULL | 关联 crawl_task.id |
| crawl_date | DATE NOT NULL | 采集日期 |
| platform | VARCHAR(20) NOT NULL | autohome / dongchedi / yiche |
| series_id | INT NOT NULL | 关联 car_series.id |
| platform_dealer_id | VARCHAR(50) NOT NULL | 平台经销商ID |
| platform_spec_id | VARCHAR(50) | 平台车型ID（可能为空） |
| spec_name | VARCHAR(200) | 平台原始车型名称（冗余，方便排查） |
| dealer_price | FLOAT | 经销商报价（万元） |
| guide_price | FLOAT | 指导价（万元） |
| discount | FLOAT | 优惠金额（万元） |
| raw_data | TEXT | 原始 JSON |
| created_at | DATETIME | |

索引：`(task_id, platform)`, `(crawl_date, platform)`, `(platform_dealer_id)`, `(series_id)`

### 主数据层（修改）

#### car_spec — 统一车型表

删除 `normalized_name` 字段，新增 `match_status` 字段（NEW）：

| 字段 | 类型 | 说明 |
|------|------|------|
| id | INT PK AUTO | |
| series_id | INT NOT NULL | 关联 car_series.id |
| name | VARCHAR(200) NOT NULL | 车型名称 |
| guide_price | FLOAT | 指导价（万元） |
| autohome_spec_id | INT | 汽车之家 specId |
| dongchedi_car_id | INT | 懂车帝 car_id |
| yiche_car_id | INT | 易车 carId |
| match_status | VARCHAR(20) DEFAULT 'auto' | **NEW** auto / manual（人工合并后标记 manual） |
| is_active | BOOLEAN DEFAULT TRUE | |
| created_at | DATETIME | |
| updated_at | DATETIME | |

唯一约束：`(series_id, name)`
索引：`autohome_spec_id`, `dongchedi_car_id`, `yiche_car_id`

#### dealer — 统一经销商表

结构不变，已有 `match_status` 字段。

### 业务层（修改）

#### dealer_price — 经销商报价表

新增 `task_id` 字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| id | BIGINT PK AUTO | |
| task_id | INT NOT NULL | 关联 crawl_task.id（可溯源） |
| crawl_date | DATE NOT NULL | 采集日期 |
| dealer_id | INT NOT NULL | 关联 dealer.id |
| series_id | INT NOT NULL | 关联 car_series.id |
| spec_id | INT | 关联 car_spec.id（0=未映射到具体车型） |
| source | VARCHAR(20) NOT NULL | autohome / dongchedi / yiche |
| dealer_price | FLOAT | 经销商报价（万元） |
| guide_price | FLOAT | 指导价（万元） |
| discount | FLOAT | 优惠金额（万元） |
| price_level | VARCHAR(10) DEFAULT 'dealer' | dealer / reference |
| created_at | DATETIME | |

`raw_data` 字段删除 — 原始数据已保留在 origin_price.raw_data 中，通过 task_id 可回溯，无需冗余存储。

唯一约束：`(task_id, dealer_id, series_id, spec_id, source)`
索引：`(crawl_date, source)`, `series_id`, `dealer_id`, `(dealer_id, crawl_date)`

### 运维层（不变）

- `crawl_task` — 采集任务记录
- `api_call_log` — API 调用日志

### 删除的表

- `origin_ah_spec`, `origin_dcd_spec`, `origin_yc_spec` → 合并为 `origin_spec`
- `origin_ah_dealer`, `origin_dcd_dealer`, `origin_yc_dealer` → 合并为 `origin_dealer`

### 删除的字段

- `car_spec.normalized_name` — 匹配时运行时计算，不再持久化
- `origin_spec` 不再有 `normalized_name`

### 表总数变化

旧：14张 → 新：10张（city, car_series, car_spec, dealer, dealer_price, crawl_task, api_call_log, origin_spec, origin_dealer, origin_price）

减掉6张旧 origin 表，加3张新 origin 表（含新增的 origin_price），净减4张。

## Sync 逻辑重设计

### sync_specs（增量模式）

输入：task_id（本次采集任务）、series_ids（车系列表）

```python
# 平台 → unified 字段映射
PLATFORM_SPEC_FIELD = {
    "autohome": "autohome_spec_id",
    "dongchedi": "dongchedi_car_id",
    "yiche": "yiche_car_id",
}

for each origin_spec in this task's batch:
    unified_field = PLATFORM_SPEC_FIELD[origin_spec.platform]

    1. 平台ID精确匹配:
       查 car_spec 表 WHERE {unified_field} = origin_spec.platform_spec_id
       → 命中: 更新 is_active=True，跳过

    2. 同车系 + 指导价 + 名称相似度匹配:
       同 series_id，guide_price 差值 ≤ 0.05万
       → 如有多个候选，用 normalize_spec_name() 归一化后 SequenceMatcher 比较，取最高分（阈值 > 0.85）
       → 命中: 补充平台ID（setattr car_spec.{unified_field} = platform_spec_id），跳过

    3. 未匹配:
       创建新 car_spec 记录，填入该平台的 ID

    * match_status='manual' 的记录: 只做步骤1（平台ID精确匹配），不做步骤2的模糊匹配，避免覆盖人工决策
```

关键变化：**不再清空已有映射**。已有的平台ID保留不动，只补充新的。

### sync_dealers（增量模式）

输入：task_id

```python
# 平台 → unified 字段映射
PLATFORM_DEALER_FIELD = {
    "autohome": ("autohome_dealer_id", "autohome_name"),
    "dongchedi": ("dongchedi_dealer_id", "dongchedi_name"),
    "yiche": ("yiche_dealer_id", "yiche_name"),
}

for each origin_dealer in this task's batch:
    id_field, name_field = PLATFORM_DEALER_FIELD[origin_dealer.platform]

    1. 平台ID精确匹配:
       查 dealer 表 WHERE {id_field} = origin_dealer.platform_dealer_id
       → 命中: 更新 {name_field}，标记 is_active=True

    2. 模糊名称匹配（仅当 match_status != 'manual_matched'）:
       同城市 + short_name 相似度 > 0.85
       → 命中: 补充 {id_field} 和 {name_field}
       → 更新 match_status: 平台数>=2 时升级为 'auto_matched'

    3. 未匹配:
       创建新 dealer 记录（match_status='unmatched'）

    * match_status='manual_matched' 的记录: 只做步骤1，不做模糊匹配
```

关键变化：同上，**不再推翻重建**。

### sync_prices（新增）

输入：task_id

```python
1. DELETE FROM dealer_price WHERE task_id = X  （幂等：重跑时先清除）

2. for each origin_price in this task's batch:
    a. 查 dealer 表: platform_dealer_id → dealer.id
       (按 platform 查对应字段: autohome_dealer_id / dongchedi_dealer_id / yiche_dealer_id)
    b. 查 car_spec 表: platform_spec_id → car_spec.id
    c. 两者都映射成功 → INSERT INTO dealer_price
    d. dealer 未映射 → 跳过（记日志）
    e. spec 未映射 → 仍写入 dealer_price，spec_id=0（经销商级汇总价格仍有价值）
```

## 采集流程

三阶段保持不变，流程调整：

### run_specs
```
三平台并行采集 → 写 origin_spec（纯追加）→ sync_specs（增量）→ 完成
```

### run_dealers
```
三平台并行采集 → 写 origin_dealer（纯追加）→ sync_dealers（增量）→ 完成
```

### run_prices
```
三平台并行采集 → 写 origin_price（纯追加）→ sync_prices（映射聚合）→ 完成
```

注意：run_prices 不再 DELETE dealer_price WHERE crawl_date=today，改为 sync_prices 按 task_id 精准清除。

**同天多次采集**：允许同一天多次跑 prices 任务，各 task_id 的报价独立保留在 dealer_price 中。前端报价查询默认按 crawl_date 最新的 task_id 展示，也可切换查看历史任务。如需清理冗余，可手动删除旧 task_id 的数据。

## Scraper 层改动

### db_ops.py 重写

删除所有平台专属 upsert 函数（upsert_ah_spec, upsert_dcd_spec, ... 共6个），替换为3个通用函数：

```python
def insert_origin_spec(db, task_id, crawl_date, platform, series_id,
                       platform_spec_id, name, guide_price, is_active=True)

def insert_origin_dealer(db, task_id, crawl_date, platform, platform_dealer_id,
                         name, short_name, province, city, dealer_type, address)

def insert_origin_price(db, task_id, crawl_date, platform, series_id,
                        platform_dealer_id, platform_spec_id, spec_name,
                        dealer_price, guide_price, discount, raw_data)
```

全部是纯 INSERT（不是 upsert），因为快照表只追加。

删除 `deactivate_ah_missing`, `deactivate_dcd_missing`, `deactivate_yc_missing` — 快照表不需要标记下线。

保留 `upsert_dealer_price` 但改由 sync_prices 调用（不再从 scraper 直接调用）。

保留 `normalize_spec_name` — 仍在 sync_specs 匹配时运行时使用。

保留经销商相关工具函数：`extract_short_name`, `fuzzy_match_dealer`, `parse_city_from_address`。

### 三平台 scraper 改动

autohome.py / dongchedi.py / yiche.py 的 `fetch_specs`, `fetch_dealers`, `fetch_prices` 方法：
- 调用方式从 `upsert_ah_spec(...)` 改为 `insert_origin_spec(db, platform="autohome", ...)`
- 其他采集逻辑（HTTP请求、解析、反爬）不变

## 前端改动

### Tab 结构

保持5个Tab（名称微调）：

| 旧名称 | 新名称 | 变化 |
|--------|--------|------|
| 数据概览 | 概览 | 无实质变化 |
| 采集管理 | 采集 | 无实质变化 |
| 车系车型 | 经销商/车型 | 合并经销商管理，含经销商工作台(v7保留) + 车型管理(新增合并) |
| 经销商管理 | 原始数据 | 原Tab位置改为展示 origin 快照 |
| 报价明细 | 报价 | 无实质变化 |

### 车型管理 — 新增合并功能

在现有车型列表页面上增加：
- 每行增加 checkbox
- 选中2条以上时，顶部出现"合并"按钮
- 点击合并：弹窗确认，选择保留哪个名称，三平台ID自动归拢
- 合并后 match_status 标记为 'manual'
- 简单实现，不需要像经销商工作台那样复杂

### 原始数据Tab

已有基础，调整为查询合并后的 origin_spec / origin_dealer / origin_price 三张表：
- 按任务ID / 日期 / 平台筛选
- 展示原始快照数据

### API 新增

```
POST /api/specs/merge     — 车型合并（body: {spec_ids: [1,2,3], keep_name: "xxx"}）
POST /api/prices/resync   — 重新同步某个任务的报价（body: {task_id: 123}）
```

### API 删除/调整

- 原始数据相关的 API 从查询 origin_ah_spec 等改为查询 origin_spec WHERE platform=X
- 删除引用旧 origin 表的辅助函数 `_count_matched`

## 数据清理策略

- origin_spec / origin_dealer：保留60天（可配置 ORIGIN_RETENTION_DAYS），按 `crawl_date < cutoff_date` 清理
- origin_price：保留60天，按 `crawl_date < cutoff_date` 清理（数据量最大）
- api_call_log：保留60天，按 `created_at < cutoff` 清理
- dealer_price：不清理（业务数据永久保留）
- car_spec / dealer：不清理（主数据永久保留）

cleanup_origin_tables 函数需改为按 crawl_date 清理（旧代码按 updated_at）。

## 迁移策略

历史数据不迁移（用户确认）。步骤：
1. 创建3张新 origin 表（origin_spec, origin_dealer, origin_price）
2. 修改 car_spec 表：DROP COLUMN normalized_name，ADD COLUMN match_status VARCHAR(20) DEFAULT 'auto'
3. 修改 dealer_price 表：ADD COLUMN task_id INT NOT NULL DEFAULT 0，ALTER id BIGINT AUTO_INCREMENT，DROP raw_data，DROP 旧唯一约束，ADD 新唯一约束 (task_id, dealer_id, series_id, spec_id, source)
4. 部署新代码
5. 删除6张旧 origin 表（origin_ah_spec, origin_dcd_spec, origin_yc_spec, origin_ah_dealer, origin_dcd_dealer, origin_yc_dealer）

## 代码文件影响范围

| 文件 | 改动 |
|------|------|
| `app/models.py` | 删6个旧Model，加3个新Model，改 CarSpec/DealerPrice |
| `app/scrapers/db_ops.py` | 删6个 upsert + 3个 deactivate，加3个 insert_origin_*，改 cleanup |
| `app/scrapers/sync.py` | 重写 sync_specs/sync_dealers 为增量模式，新增 sync_prices |
| `app/scrapers/autohome.py` | 改写入调用 → insert_origin_* |
| `app/scrapers/dongchedi.py` | 同上 |
| `app/scrapers/yiche.py` | 同上 |
| `app/orchestrator.py` | run_prices 去掉 DELETE 逻辑，加 sync_prices 调用 |
| `app/routers/api.py` | 加 specs/merge、prices/resync，改原始数据查询 |
| `app/static/index.html` | 车型合并UI、原始数据Tab适配 |
| `app/main.py` | 增量迁移脚本（建表/改表） |
