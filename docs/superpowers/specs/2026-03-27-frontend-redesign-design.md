# 前端页面重新设计

**日期**: 2026-03-27
**状态**: 待实现
**目标**: 将现有5个Tab重新组织为新的5个Tab，核心原则是信息自给自足——所有关键数据直接在界面展示，减少用户去数据库手动核对的成本。

---

## 一、背景与目标

现有页面：数据概览 | 采集管理 | 车系车型 | 经销商管理 | 数据核对

问题：
- 概览里混入了原始数据层统计，信息杂乱
- 采集页缺乏监控图表，无法直观看到采集质量
- 没有城市维度的失败率可视化，排查问题要去查数据库
- 原始数据无法直接在前端全量浏览，缺字段、缺关联信息
- 各 Tab 信息割裂，需要跳 Tab 交叉核对

新页面结构：**概览 | 采集 | 原始数据 | 经销商/车型 | 报价**

---

## 二、设计原则

1. **信息自给自足**：每个 Tab 所需的上下文信息在本 Tab 内完整展示，不依赖跳 Tab
2. **点击即展开**：任何列表行点击后，右侧抽屉展示该条数据的完整上下文（原始字段、关联信息、历史趋势）
3. **异常优先**：有问题的数据优先显示，正常数据折叠或淡化
4. **减少数据库查询**：原始 JSON、匹配状态、关联 ID、历史变化，全部在界面直接可读

---

## 三、导航结构

```
概览 | 采集 | 原始数据 | 经销商/车型 | 报价
```

顶部 header 保持现有风格（深色渐变背景 + 系统名称 + 最新数据日期）。

---

## 四、Tab 详细设计

### 4.1 概览 Tab

**移除**：原始数据层统计区块（迁移至「原始数据」Tab）

**保留并优化**：
- 数据量异常告警（与上次采集相比，显示下降百分比）

**新增/重组**：

**顶部6个指标卡**（彩色渐变）：
| 卡片 | 内容 |
|------|------|
| 统一报价总量 | 最新采集日期的 dealer_price 总条数 |
| 覆盖城市数 | 有报价数据的城市数量 |
| 活跃经销商数 | unified dealer 总数 |
| 活跃车型数 | car_spec 总数 |
| 最新采集日期 | 最近一次成功采集的 crawl_date |
| 三平台匹配率 | platform_count=3 的 dealer 占比 |

**报价分布矩阵**（迁自现有「数据核对」Tab）：
- 行：车系，列：三平台
- 每格显示报价条数 + 均价，点击可下钻

**近7天采集趋势**：
- 折线图展示近7次采集的三平台报价量变化

---

### 4.2 采集 Tab

#### 控制区（保持现有）
- 定时采集开关 + 下次执行时间
- 数据源勾选（汽车之家/懂车帝/易车网）
- 开始采集按钮
- 实时进度面板（任务进行中时显示）

#### 监控区（新增）

**指标卡行**（4个，最近一次采集数据）：
- 总报价条数（含较上次变化 ±N）
- 采集耗时
- 总成功率（%）
- 经销商数

**图表区**（两列并排）：
- 左：折线图——近10次采集报价总量趋势（三平台叠加）
- 右：柱状图——最近一次三平台采集量对比

**各平台成功率**（三条横向进度条，含成功数/总请求数）

#### 城市失败卡片区（新增）

**顶部汇总条**：
- 异常城市数（红色徽标）
- 总请求数 / 失败数 / 成功率
- "其余 N 个城市全部成功 ✓"

**异常城市卡片列表**（只显示有失败的城市，按失败数降序）：

每张卡片包含：
- 城市名 + 大区 + 风险等级徽标（高风险=红/中风险=橙，按失败率判断：>10%=高，>3%=中）
- 右上角：失败总数 / 总请求数 + 采集完成时间
- 三平台进度条：`[平台名] [进度条] [成功数/总数 · 失败N]`，0失败显示绿色"✓"
- 错误类型标签（超时×N / 403×N / 429×N）

**点击卡片 → 右侧详情抽屉**：
- Tab 切换：失败请求(N) / 全部请求 / 重试详情
- 每条请求展示：
  - 车型名称 + 状态徽标（最终失败/重试后成功）
  - 请求 URL（可读）
  - 尝试次数 + 总耗时 + 状态码
  - 重试链：`[IP1] 第1次超时 → [IP2] 第2次成功`（IP部分脱敏）
  - 失败时展示原始响应体（JSON 预览，可滚动）
- 底部"加载更多"分页

**正常城市折叠区**：
- "✓ 其余 N 个城市全部成功，点击展开"（可展开为完整列表）

#### 采集历史（保持现有）
- 历史任务卡片列表，点击展开任务详情（pipeline 各阶段数据量）

---

### 4.3 原始数据 Tab

#### 顶部汇总区（A布局 + B信息密度）

三张平台卡横向并排（汽车之家/懂车帝/易车网），每张卡内三行（spec/dealer/price）：

每行（数据类型行）展示：
- 图标 + 类型标签（型/商/价）
- 数量（大字）
- 城市覆盖数（dealer/price）或车系覆盖数（spec）
- 较上次变化（±N，绿/红）
- 已匹配数 + 未匹配数（红色警示）
- 均价 / 均优惠 / 最低价（price 行）
- mini 趋势条（近5次采集量）
- 采集完成时间
- "查看 →" 链接（点击直接定位到下方过滤器+表格）

#### 主区域（左过滤 + 中表格 + 右抽屉）

**左侧过滤面板**（160px 固定宽，可折叠）：
- 平台（单选 chip，显示各平台总量）
- 数据类型（spec/dealer/price，单选）
- 城市（搜索框 + chip 列表，显示各城市条数）
- 车系（chip 列表，显示各车系条数）
- 采集日期（下拉，默认最新）
- 匹配状态（全部/已匹配/未匹配）

**中间表格**：
- 顶部 Tab：汽车之家 / 懂车帝 / 易车网（带平台色标）
- sub-tab：车型(N) / 经销商(N) / 报价(N)
- 右上角显示"共 N 条"

**报价表字段**：平台原始ID / 车型名称 / 车系 / 城市 / 经销商名称 / 成交价 / 指导价 / 优惠幅度 / matched_dealer / matched_spec / 采集时间

**经销商表字段**：平台原始ID / 经销商名称 / 城市 / 地址 / 电话 / matched_unified_dealer / 采集时间

**车型表字段**：平台原始ID / 车型名称（含年款） / 车系 / 指导价 / matched_unified_spec / 采集时间

**右侧详情抽屉**（点击任意行触发，360px）：

共同信息块：
- 基本信息：来源平台 / 原始ID / 城市 / 任务# / 采集时间
- 匹配状态：unified spec ID / unified dealer ID / 是否进入报价表（绿色✓/红色✗）
- 原始响应 JSON 片段（可滚动，最多120px高）

报价专属块：
- 价格信息：成交价 / 指导价 / 优惠幅度（含百分比）
- 经销商信息：名称 / 地址 / 电话

底部导航：← 上一条 / 下一条 → / 跳转到经销商

---

### 4.4 经销商/车型 Tab

两个 sub-tab 切换：

**经销商 sub-tab**（现有工作台 v7，保持不变）：
- 左侧城市导航（带 pending 红色徽标，待匹配=platform_count<3）
- 右侧 unified dealer 列表（三平台槽位 ah/dcd/yc）
- 过滤：全部/待匹配/已完成 + 搜索
- 勾选多个 → 合并操作栏
- 已完成（3平台全有）半透明显示
- 解绑操作在详情弹窗内

**车型 sub-tab**（现有「车系车型」Tab 迁入）：
- 左侧车系列表（显示各车系 spec 数量）
- 右侧车型表格（spec 名称 / 指导价 / 三平台来源标签 / 匹配状态）
- 支持搜索

---

### 4.5 报价 Tab

**筛选栏**（横向 filter bar）：
- 城市（下拉搜索）
- 车系（多选）
- 平台来源（多选：汽车之家/懂车帝/易车网）
- 采集日期（日期范围，默认最新）
- 价格区间（滑块或输入框）

**汇总行**（筛选条件下的统计）：
- 共 N 条报价 / 均价 X 万 / 最低价 X 万 / 最高价 X 万

**报价表格**：
| 字段 | 说明 |
|------|------|
| 城市 | |
| 车系 | 彩色标签 |
| 车型名称 | |
| 经销商名称 | |
| 成交价 | 大字，万元 |
| 指导价 | 灰色 |
| 优惠幅度 | 红色，含百分比 |
| 数据来源 | 平台标签 |
| 采集日期 | |

**点击行 → 右侧抽屉**：
- 该经销商该车型历史价格走势（折线图，近N次采集）
- 三平台横向对比（同车型同城市三平台当前价格对比）
- 经销商基本信息（名称/城市/地址）

---

## 五、交互规范

### 右侧详情抽屉（通用模式）
- 宽度：360px，固定在内容区右侧
- 触发：点击任意列表行/卡片
- 关闭：点击 ✕ 或再次点击同一行
- 内部 Tab：按数据类型分组信息
- 底部导航：上一条/下一条，方便连续查看

### 颜色规范（平台色）
- 汽车之家：绿色系 `#48bb78` / `#276749`
- 懂车帝：橙色系 `#ed8936` / `#7b341e`
- 易车网：红色系 `#e53e3e` / `#9b2c2c`

### 风险等级
- 高风险（失败率 >10%）：红色 `#c53030` + `#fee2e2` 背景
- 中风险（失败率 3–10%）：橙色 `#92400e` + `#fef3c7` 背景
- 低风险/正常：绿色 `#276749` + `#f0fff4` 背景

---

## 六、技术约束

- 技术栈不变：Vue3 + ElementPlus（CDN）+ 原生 CSS，单 HTML 文件
- 图表库：mini 趋势条/进度条使用内联 SVG；折线图/柱状图引入 ECharts 5.x，离线文件下载至 `app/static/echarts.min.js`（不依赖公网 CDN）
- 现有 API 端点复用，新增监控、原始数据过滤、报价历史等接口
- 保持现有响应式断点
- 抽屉宽度统一为 **360px**

---

## 七、数据层前置变更（先于前端实现）

### 7.1 `api_call_log` 表新增字段

城市失败监控和重试链展示依赖以下新字段（需迁移 + 采集器改造）：

| 字段 | 类型 | 说明 |
|------|------|------|
| `city` | VARCHAR(32) | 请求城市名（从请求参数解析写入：autohome 取 `cityId` 反查 city 表，dcd 取 `city`，yiche 取 `cityId` 反查） |
| `attempt_num` | TINYINT | 本次是第几次尝试（1/2/3）|
| `parent_log_id` | BIGINT | 重试关联的第1次日志 ID（仅重试记录填写，首次为 NULL）|
| `proxy_ip` | VARCHAR(64) | 本次使用的代理 IP（脱敏后4位存储，如 `112.84.x.x`）|
| `error_type` | VARCHAR(32) | 错误分类：`timeout` / `http_403` / `http_429` / `http_error` / `success`（采集器在 safe_request 中写入）|

迁移方式：`ALTER TABLE api_call_log ADD COLUMN ...`，旧数据新字段为 NULL（不影响历史查询）。

采集器改造：`base.py` 的 `safe_request` 在写 `api_call_log` 时填入上述字段；`_rotate_proxy` 换 IP 时记录 `attempt_num=2/3` 的新行并关联 `parent_log_id`。

### 7.2 匹配状态反查逻辑

原始数据表（`origin_ah/dcd/yc_price` 等）本身无匹配字段，需在 API 层做 join 反查：

- `origin_ah_price.ah_dealer_id → dealer.autohome_dealer_id → dealer.id`（得到 unified dealer id）
- `origin_ah_price.ah_spec_id → car_spec.autohome_id → car_spec.id`（得到 unified spec id）
- 三平台类推（dcd_dealer_id、yiche_dealer_id / dcd_spec_id、yiche_spec_id）
- 若反查无结果则返回 `null`，前端显示"未匹配"

### 7.3 跨任务"较上次变化"计算逻辑

"较上次变化（±N）"定义：当前任务 vs 最近一次同类型（task_type='full'）已完成任务的同平台同表行数差值。

查询逻辑：
1. 取 `crawl_task` 表 `status='done'` 且 `task_type='full'` 的最近两条记录（按 `id` 降序）
2. 分别统计两个 `task_id` 对应的 `origin_{platform}_{type}` 行数
3. 差值即为"较上次变化"

---

## 八、新增 API 需求

### 概览 Tab

| 端点 | 说明 |
|------|------|
| 复用 `GET /api/stats/overview` | 新增返回字段：`covered_city_count`（dealer_price 中最新日期有数据的城市数，join dealer 表按 city 去重）、`three_platform_match_rate`（dealer 表中 autohome_dealer_id + dongchedi_dealer_id + yiche_dealer_id 均不为 NULL 的比例）|

### 采集 Tab

| 端点 | 说明 |
|------|------|
| `GET /api/crawl/monitor/summary?task_id=` | 最近一次（或指定）任务的指标卡：总报价数、耗时、总成功率、经销商数；各平台成功数/总请求数；较上次变化（按 7.3 逻辑） |
| `GET /api/crawl/monitor/city-failures?task_id=` | 指定任务的城市失败明细，按城市聚合 `api_call_log`（用新增 `city` 字段）；返回：城市名、各平台失败数/总数、错误类型统计（`error_type` 聚合） |
| `GET /api/crawl/monitor/request-log?task_id=&city=&platform=&status=fail&page=&size=` | 请求级日志，支持按城市/平台/状态过滤；返回每条：`request_url_readable`、`attempt_num`、`proxy_ip`、`error_type`、`http_status`、`response_time_ms`、`response_body`（截断前500字符）、重试链（通过 `parent_log_id` 关联同 parent 的所有 attempt） |
| `GET /api/crawl/monitor/trend` | 近10次 full 任务各平台报价量：`[{task_id, crawl_date, ah_count, dcd_count, yc_count}]` |

### 原始数据 Tab

| 端点 | 说明 |
|------|------|
| `GET /api/raw/summary?task_id=` | 9格汇总（platform × type）：`count`、`matched_count`（未匹配=count - matched_count）、`city_count`（dealer/price）或`series_count`（spec）、`avg_price`/`avg_discount`/`min_price`（price行）、`updated_at`；trend 数据（近5次 task 的各格行数数组）；较上次变化（7.3逻辑） |
| 扩展 `GET /api/origin/list?platform=&type=&city=&series_id=&crawl_date=&matched=&page=&size=` | 新增 `city`/`series_id`/`matched`(true/false) 过滤参数；返回时附带 `matched_dealer_id`/`matched_spec_id`（通过 7.2 反查逻辑填充） |

### 报价 Tab

| 端点 | 说明 |
|------|------|
| 扩展 `GET /api/prices?city=&series_id=&source=&crawl_date=&price_min=&price_max=&page=&size=` | 新增 `city`（join dealer.city）、`price_min`/`price_max` 过滤；返回含城市字段（join dealer 表）|
| `GET /api/prices/history?spec_id=&dealer_id=` | 指定 unified spec + dealer 的历史报价，返回近10次 full 任务的数据：`[{crawl_date, task_id, source, price}]`（三平台各自一组折线数据，前端按 source 分组展示）|
| `GET /api/prices/cross-platform?spec_id=&city=` | 同一 unified spec 在同一城市三平台当前报价对比；`spec_id` 为 unified car_spec.id；返回 `[{source, dealer_name, price, crawl_date}]` |
