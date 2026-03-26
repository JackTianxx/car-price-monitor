# 采集流程分离 + 经销商匹配工作台

> 日期: 2026-03-26
> 状态: 设计中

## 1. 背景与问题

### 当前流程
每次采集任务 (`run_crawl`) 执行完整链路：specs采集 → prices采集 → sync_specs → sync_dealers → sync_prices。日常采集报价时会重复采集车型和经销商，浪费请求量。

### 经销商匹配问题
- 同一家实体店在不同平台命名差异极大（公司全称 vs 门店简称 vs 品牌+区域）
- fuzzy_match 0.85 阈值下自动匹配率低
- 但经销商变化频率低（4S店开关店不频繁），人工标注一次可长期复用

### 目标
1. 将"数据准备"与"日常采集"分离，减少重复请求
2. 提供高效的人工经销商匹配工作台，替代逐条审核

## 2. 设计概览

### 架构不变
保留现有全部表结构和 sync 链路：
- `car_spec` / `dealer` / `dealer_price` 统一表继续使用
- `sync_specs` / `sync_dealers` / `sync_prices` 继续使用
- 9张 origin 表不变

### 两条独立流程

```
流程A: 数据准备 (Prepare)
  触发: 添加车系(自动) / 手动刷新(单车系/全量)
  Step1: 匹配三平台车系ID (discover_all_platform_ids)
  Step2: 采集三平台 specs → sync_specs
  Step3: 采集三平台 dealers → sync_dealers
  产出: origin 表数据就绪, 未匹配经销商等待人工处理

流程B: 报价采集 (Collect)
  触发: 手动 / 每日定时
  Step1: 三平台并行采集 prices (写 origin_*_price)
  Step2: sync_prices (映射到 dealer_price)
  产出: 报价数据更新
  不做: 不采集 specs, 不采集 dealers, 不跑 sync_specs/sync_dealers
```

### 新增: 经销商匹配工作台
人工为主 + 智能辅助的经销商跨平台配对界面。

## 3. 流程A: 数据准备 (Prepare)

### 3.1 触发时机

| 场景 | 触发方式 | 范围 |
|------|---------|------|
| 添加新车系 | 自动触发 | 单车系 |
| 车系详情页"重新采集" | 手动按钮 | 单车系 |
| 采集管理页"批量刷新" | 手动按钮 | 所有活跃车系 |

### 3.2 执行步骤

#### Step 1: 匹配三平台车系ID
- 复用现有 `discover_all_platform_ids` (app/scrapers/search.py)
- 已有功能，无需改造

#### Step 2: 采集 specs
- 复用现有各 Scraper 的 `fetch_specs` 方法
- 采集完成后执行 `sync_specs`
- 结果: car_spec 统一表更新，未匹配的 spec 可在"车系车型"Tab 查看

#### Step 3: 采集 dealers
- **汽车之家**: 新增 `fetch_dealers` 方法，调用 `GetDealerListSeriesNew` 接口
  - 参数: `seriesId` + `provinceId`，按省分页查询
  - 请求量: ~30省 × 2页 ≈ 60请求/车系
  - 数据写入 `origin_ah_dealer`
- **懂车帝**: 新增 `fetch_dealers` 方法，调用 `car_dealer_price` 接口
  - 参数: 批量 `car_ids` + `city_name`
  - 请求量: ~239城 ≈ 239请求/车系
  - 数据写入 `origin_dcd_dealer`
- **易车**: 复用现有 `car_dealers` 接口
  - 参数: `carId`(取一个) + `serialId` + `x-city-id`
  - 请求量: ~239城 ≈ 239请求/车系
  - 数据写入 `origin_yc_dealer`
- 采集完成后执行 `sync_dealers`（自动匹配能匹配的，剩下的等人工处理）

### 3.3 任务类型区分

`crawl_task` 表新增 `task_type` 字段:
- `prepare`: 数据准备任务
- `collect`: 报价采集任务（默认，兼容现有数据）

### 3.4 进度展示

添加车系时自动触发 prepare 流程，前端实时展示:
```
[1/3] 匹配平台ID... ✓ 汽车之家=634, 懂车帝=1147, 易车=xintianlai
[2/3] 采集车型... ✓ AH=5款, DCD=5款, YC=5款 → sync: 5匹配+0新建
[3/3] 采集经销商... ✓ AH=120家, DCD=95家, YC=88家 → sync: 80匹配+30待人工
```

## 4. 流程B: 报价采集 (Collect)

### 4.1 改造点

现有 `orchestrator.run_crawl` 拆分为两个入口:
- `run_prepare(series_ids)` — 流程A
- `run_collect(series_ids)` — 流程B

`run_collect` 执行:
1. 各 Scraper 的 `run(phases=["prices"])` — 只调 prices 接口
2. **轻量级 sync_dealers** — 只处理本次 task_id 的 origin 数据，不重新全量采集。新经销商自动匹配或进 pending。
3. `sync_prices` — 映射到 dealer_price

不再调用 `fetch_specs`、不再执行 `sync_specs`。

### 4.2 新经销商检测与告警

collect 完成后检查 `sync_prices` 的 `skipped_dealer` 计数:
- 如果 > 0，在任务结果中告警提示"有 N 条报价因经销商未关联被跳过，建议去匹配工作台处理"
- 前端任务详情弹窗中高亮显示 skipped 信息

### 4.3 定时任务

现有每日 07:00 定时任务改为调用 `run_collect`（只采报价）。

### 4.4 origin 表照常写入

prices 接口返回的经销商信息照常写入 origin_*_dealer 表（upsert），保持原始数据完整。collect 阶段的轻量级 sync_dealers 会尝试匹配这些新经销商。

## 5. 经销商匹配工作台（新增核心功能）

### 5.1 设计理念

经销商跨平台匹配以人工为主，系统提供智能辅助:
- 按城市分组推进，一个城市一个城市搞定
- 三平台经销商并排展示，直观对比
- 智能推荐排序，减少人工查找时间
- 一次标注，长期复用

### 5.2 界面布局

替换现有"经销商管理"Tab 的内容，分为两个子视图:

#### 子视图1: 匹配工作台
```
┌─────────────────────────────────────────────────────────┐
│ 城市选择: [上海 ▾]   进度: 已完成 15/30 城市             │
├──────────┬──────────┬──────────┬────────────────────────┤
│ 统一经销商 │ 汽车之家  │ 懂车帝    │ 易车网               │
├──────────┼──────────┼──────────┼────────────────────────┤
│ 东风南方  │ ✓ 东风南方│ ✓ 东风南方│ [点击关联]            │
│ 威铭(浦西)│   威铭店  │   日产浦西│                       │
├──────────┼──────────┼──────────┼────────────────────────┤
│ 安吉普陀  │ ✓ 安吉斯巴│ ✓ 东风日产│ [点击关联]            │
│          │   鲁普陀店│   安吉普陀│                       │
├──────────┼──────────┼──────────┼────────────────────────┤
│ [未关联]  │          │          │ 上海隆盛日产           │
└──────────┴──────────┴──────────┴────────────────────────┘
```

#### 子视图2: 经销商总览
- 保留现有经销商列表（统一 dealer 表数据）
- 三平台关联状态列 + 详情弹窗（已实现）

### 5.3 匹配工作台功能

#### 核心操作
1. **关联**: 从 origin 经销商列表中选择一个，关联到统一 dealer 的对应平台字段
2. **新建+关联**: 当三个平台都没有匹配的统一 dealer 时，从 origin 数据创建新 dealer 并关联
3. **跳过**: 标记某个 origin 经销商为"不需要关联"（非授权经销商等）

#### 智能推荐
当用户点击"关联"时，系统推荐候选统一 dealer:
- 优先: 同城 + short_name 相似度 > 0.5（宽松阈值，宁可多推不漏）
- 次选: 同城 + 地址相近（AH/DCD 有地址数据）
- 兜底: 同城全部未关联的统一 dealer

#### 进度追踪
- 按城市统计: 总经销商数 / 已关联数 / 未关联数
- 全局进度: 已完成城市数 / 总城市数

### 5.4 API 设计

```
GET  /api/dealers/workbench?city={city}
  返回: { unified_dealers: [...], origin_ah: [...], origin_dcd: [...], origin_yc: [...] }

POST /api/dealers/link
  body: { dealer_id: int, platform: str, platform_dealer_id: str }
  操作: 将 origin 经销商关联到统一 dealer

POST /api/dealers/create-and-link
  body: { origin_platform: str, origin_dealer_id: str, city: str }
  操作: 从 origin 数据创建统一 dealer 并关联

POST /api/dealers/skip
  body: { platform: str, platform_dealer_id: str }
  操作: 标记为跳过
```

## 6. Scraper 改造

### 6.1 各 Scraper 新增 `fetch_dealers` 方法

在 `run()` 方法的 `phases` 参数中增加 `"dealers"` 选项:

```python
async def run(self, series_list, phases=None):
    phases = phases or ["specs", "prices"]
    if "specs" in phases:
        ...  # 现有逻辑
    if "dealers" in phases:
        for series in series_list:
            await self.fetch_dealers(series, cities)
    if "prices" in phases:
        ...  # 现有逻辑
```

### 6.2 汽车之家 fetch_dealers

```
接口: GetDealerListSeriesNew
参数: seriesId, provinceId, pageIndex, pageSize
认证: 现有 AUTOHOME_HEADERS (Basic Auth)
遍历: 按省份(~34个)遍历，每省分页取完(while pagecount)，热门省可能3-5页
写入: upsert_ah_dealer (复用现有 db_ops)
```

### 6.3 懂车帝 fetch_dealers

```
接口: /motor/pc/car/series/car_dealer_price (注意: 与现有 car_dealer_list 是不同接口)
参数: car_ids(该车系所有car_id逗号分隔), city_name
  - car_dealer_price 支持批量 car_ids（已通过抓包验证）
  - 与现有 car_dealer_list（单个 car_id）的区别: 按车系维度聚合，一次请求返回所有车型的经销商
认证: 现有 aid/app_name 参数
遍历: 按城市(~239个)遍历
写入: upsert_dcd_dealer (复用现有 db_ops)
```

### 6.4 易车 fetch_dealers

```
接口: car_dealers (同现有 prices 接口)
参数: carId(取该车系一个), serialId, x-city-id
签名: 现有 _yiche_sign 逻辑
遍历: 按城市(~239个)遍历
写入: upsert_yc_dealer (复用现有 db_ops)
特殊: 响应字段可能加密，需验证并处理
```

## 7. 前端改造

### 7.1 添加车系流程增强

现有"添加车系"弹窗提交后:
1. 关闭弹窗
2. 自动启动 prepare 任务
3. 显示进度弹窗（三步进度条）
4. 完成后提示未匹配数量，引导到匹配工作台

### 7.2 采集管理页调整

- "开始采集"按钮改为只采报价 (run_collect)
- 新增"刷新基础数据"按钮 (run_prepare，全量/单车系可选)
- 定时任务说明文案更新

### 7.3 经销商管理 Tab 改造

- 新增"匹配工作台"子视图（核心新功能）
- 保留"经销商总览"子视图（现有列表+详情弹窗）

## 8. 数据库变更

### 新增字段
- `crawl_task.task_type`: VARCHAR(20), 默认 'collect'，可选 'prepare'/'collect'
  - 注意: 现有 `scope` 字段表示"全量/单车系"，`task_type` 表示"准备/采集"，语义不同

### 新增表: `dealer_skip`（经销商跳过标记）
```sql
CREATE TABLE dealer_skip (
    id INT AUTO_INCREMENT PRIMARY KEY,
    platform VARCHAR(20) NOT NULL,          -- autohome/dongchedi/yiche
    platform_dealer_id VARCHAR(50) NOT NULL, -- 平台经销商ID
    reason VARCHAR(100),                     -- 跳过原因（可选）
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_platform_dealer (platform, platform_dealer_id)
);
```
- `sync_dealers` 在处理 origin 经销商时跳过此表中已标记的记录
- 匹配工作台的"跳过"操作写入此表

### 现有接口处理
- `GET /api/dealers/pending` + `POST /api/dealers/create-and-bind` + `POST /api/dealers/bind` → **废弃**，由工作台 API 替代
- 工作台 API (`/api/dealers/workbench` 等) 覆盖所有审核功能

### 不删除任何现有表或字段
- `dealer` 表继续使用
- `dealer_price` 表继续使用
- 所有 origin 表继续使用

## 9. 改造范围评估

| 模块 | 改动程度 | 说明 |
|------|---------|------|
| app/scrapers/autohome.py | 中 | 新增 fetch_dealers 方法 |
| app/scrapers/dongchedi.py | 中 | 新增 fetch_dealers 方法 |
| app/scrapers/yiche.py | 小 | 新增 fetch_dealers（复用现有接口） |
| app/orchestrator.py | 中 | 拆分 run_prepare / run_collect |
| app/routers/api.py | 中 | 新增工作台API、prepare触发API |
| app/static/index.html | 大 | 匹配工作台UI、添加车系进度、采集页调整 |
| app/models.py | 小 | crawl_task 新增 task_type 字段 |
| app/scrapers/sync.py | 无 | 不改动 |
| app/scrapers/db_ops.py | 无 | 不改动 |
