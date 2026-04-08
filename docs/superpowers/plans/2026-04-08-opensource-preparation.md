# 开源准备 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 清理硬编码的三方平台凭证，补充开源标准文档，使项目可安全发布到 GitHub。

**Architecture:** 分两个 commit 执行：Commit 1 安全清理（代码改动 + .gitignore + .env.example），Commit 2 文档补充（README 更新 + 新建贡献者/架构/模板文档）。无代码逻辑变更，仅涉及文件内容编辑与新建。

**Tech Stack:** Python 3.11 / FastAPI / Markdown / GitHub Actions 模板语法

---

## ⚠️ 执行前核查（人工完成，不可跳过）

- [ ] 在汽车之家后台确认 AUTOHOME_AUTH 对应的凭证已失效或完成轮换
- [ ] 在易车后台确认 YICHE_SIGN_KEY / YICHE_AES_KEY 已失效或完成轮换
- [ ] 执行以下命令确认 `docs/superpowers/` 从未被 git 追踪：

```bash
git log --all -- docs/superpowers/
```

期望输出：空（无任何 commit 记录）

---

## 文件变更总览

| 操作 | 文件 |
|------|------|
| 修改 | `app/scrapers/base.py`（第 45、46、48 行） |
| 修改 | `.gitignore`（追加一行） |
| 新建 | `.env.example` |
| 修改 | `README.md` |
| 新建 | `CONTRIBUTING.md` |
| 新建 | `.github/ISSUE_TEMPLATE/bug_report.md` |
| 新建 | `.github/ISSUE_TEMPLATE/feature_request.md` |
| 新建 | `.github/pull_request_template.md` |
| 新建 | `docs/architecture.md` |
| 新建 | `docs/platform-ids.md` |

---

## Task 1：安全清理

**Files:**
- Modify: `app/scrapers/base.py:45-48`
- Modify: `.gitignore`
- Create: `.env.example`

### 1.1 清空 base.py 中的密钥 fallback

- [ ] 打开 `app/scrapers/base.py`，定位第 43-55 行"平台认证配置"区块
- [ ] 将以下三行的默认值改为空字符串：

**修改前：**
```python
AUTOHOME_AUTH = os.getenv("AUTOHOME_AUTH", "Basic Y2FyLXBjLW5leHRqc3lJNndab292Om5HM2RsNU5uUHZZRA==")
YICHE_PC_ENCRYPT_KEY = os.getenv("YICHE_SIGN_KEY", "19DDD1FBDFF065D3A4DA777D2D7A81EC")
YICHE_PC_CID = os.getenv("YICHE_CID", "508")
YICHE_AES_KEY = os.getenv("YICHE_AES_KEY", "20mk22w01y12ss1q")
```

**修改后：**
```python
AUTOHOME_AUTH = os.getenv("AUTOHOME_AUTH", "")
YICHE_PC_ENCRYPT_KEY = os.getenv("YICHE_SIGN_KEY", "")
YICHE_PC_CID = os.getenv("YICHE_CID", "508")   # 公开参数，保留
YICHE_AES_KEY = os.getenv("YICHE_AES_KEY", "")
```

- [ ] 验证：`grep -n "Y2FyLXBj\|19DDD1FB\|20mk22w0" app/scrapers/base.py` 输出为空

### 1.2 更新 .gitignore

- [ ] 在 `.gitignore` 末尾追加：

```
# 内部开发文档（不对外开放）
docs/superpowers/
```

- [ ] 验证：`git check-ignore -v docs/superpowers/specs/` 输出包含 `.gitignore`

### 1.3 新建 .env.example

- [ ] 在项目根目录新建 `.env.example`，内容如下：

```env
# ===== 数据库 =====
DB_HOST=127.0.0.1
DB_PORT=3306
DB_NAME=car_monitor
DB_USER=root
DB_PASS=your_password

# ===== 汽车之家 =====
# Basic Auth，格式：Basic <base64(username:password)>
# 获取方式：参考 docs/platform-ids.md
AUTOHOME_AUTH=

# ===== 易车 =====
# MD5 签名密钥（32位十六进制）
YICHE_SIGN_KEY=
# AES 解密密钥（16位字符串）
YICHE_AES_KEY=

# ===== 代理（可选）=====
# 直连代理地址，格式：http://ip:port 或 http://user:pass@host:port
PROXY_URL=
# 私密代理 IP 池 API 地址（返回 text 格式 ip:port 列表）
PROXY_API=
```

### 1.4 Commit 安全清理

- [ ] 执行：

```bash
git add app/scrapers/base.py .gitignore .env.example
git commit -m "chore: remove hardcoded api credentials and shield internal docs"
```

---

## Task 2：更新 README.md

**Files:**
- Modify: `README.md`

### 2.0 前置核查

- [ ] 确认 `docs/architecture-refactor.md` 不含平台凭证（已确认：该文件仅含架构设计内容，无 token/key 等敏感信息，无需加入 .gitignore，保留原状）
- [ ] 检查 README 截图引用是否有效：

```bash
# README 中引用了以下三张图片
grep "\.png" README.md
# 检查图片文件是否存在
ls overview.png crawl-tab.png prices-tab.png 2>/dev/null || echo "截图缺失，需删除 README 中对应引用行"
```

如截图不存在，删除 README 中对应的 `![...]` 引用行，后续有图再补。

### 2.1 修复项目结构树

- [ ] 找到 README 中"## 项目结构"小节，将结构树替换为：

```
car-price-monitor/
├── app/
│   ├── main.py              # FastAPI 入口，数据库初始化 & 路由注册
│   ├── database.py          # 数据库连接配置
│   ├── models.py            # ORM 模型（三层表结构）
│   ├── orchestrator.py      # 任务主入口（run_specs / run_dealers / run_prices）
│   ├── scheduler.py         # 定时任务
│   ├── routers/
│   │   └── api.py           # REST API 路由
│   ├── scrapers/
│   │   ├── base.py          # 公共工具（熔断/限速/请求封装/代理池）
│   │   ├── autohome.py      # 汽车之家采集器
│   │   ├── dongchedi.py     # 懂车帝采集器
│   │   ├── yiche.py         # 易车采集器
│   │   ├── db_ops.py        # 快照层写入操作
│   │   ├── sync.py          # 三阶段同步聚合（specs/dealers/prices）
│   │   └── search.py        # 三平台车系搜索发现
│   └── static/
│       └── index.html       # 内置前端（Vue3 + ElementPlus）
├── docs/
│   ├── architecture.md      # 系统架构说明
│   ├── platform-ids.md      # 三平台 ID 获取指引
│   └── init_data.sql        # 城市 & 车系初始化数据
├── .env.example             # 环境变量模板
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

### 2.2 新增 .env 配置说明小节

- [ ] 在"## 快速开始"小节的"一键部署"步骤之前，插入：

```markdown
### 环境变量配置

复制模板并填写必要的配置项：

```bash
cp .env.example .env
```

| 变量 | 必填 | 说明 |
|------|------|------|
| `DB_HOST` | ✅ | MySQL 主机地址 |
| `DB_PASS` | ✅ | MySQL 密码 |
| `AUTOHOME_AUTH` | ✅ | 汽车之家 Basic Auth（详见 [platform-ids.md](docs/platform-ids.md)） |
| `YICHE_SIGN_KEY` | ✅ | 易车 MD5 签名密钥 |
| `YICHE_AES_KEY` | ✅ | 易车 AES 解密密钥 |
| `PROXY_URL` / `PROXY_API` | ❌ | 代理配置（可选，不配置则直连） |
```

### 2.3 新增架构简介段落

- [ ] 在"## 功能特性"之后、"## 技术栈"之前，插入：

```markdown
## 系统架构

采集流程分三个独立阶段，可按需单独触发：

```
[三平台并行采集] → [快照层（origin_*）] → [Sync聚合] → [统一层（car_spec / dealer / dealer_price）]
     specs              origin_spec          sync_specs         car_spec
     dealers            origin_dealer        sync_dealers       dealer
     prices             origin_price         sync_prices        dealer_price
```

详细架构说明见 [docs/architecture.md](docs/architecture.md)。
```

### 2.4 新增安全声明

- [ ] 在"## 免责声明"之后追加：

```markdown
## 安全说明

> ⚠️ 仓库早期提交的代码中包含三方平台认证凭证，上述凭证均已在对应平台侧完成失效处理（AUTOHOME_AUTH 于 [轮换日期] 轮换，易车密钥于 [轮换日期] 轮换）。
> 请勿直接使用历史 commit 中的任何认证信息，所有凭证须通过 `.env` 文件自行配置。
```

> ⚠️ 发布前手动操作：将上方两处 `[轮换日期]` 替换为实际的密钥轮换日期（格式：2026-04-XX）。

---

## Task 3：新建 CONTRIBUTING.md

**Files:**
- Create: `CONTRIBUTING.md`

- [ ] 在项目根目录新建 `CONTRIBUTING.md`，内容如下：

```markdown
# 贡献指南

感谢你对本项目感兴趣！以下是参与贡献的完整指引。

## 本地开发环境搭建

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 配置数据库

需要一个 MySQL 8.0+ 实例，然后导入初始数据：

```bash
mysql -u root -p --default-character-set=utf8mb4 < docs/init_data.sql
```

### 3. 配置环境变量

```bash
cp .env.example .env
# 编辑 .env，填写数据库连接信息和三方平台凭证
# 获取凭证的方式参考 docs/platform-ids.md
```

### 4. 启动开发服务器

```bash
DB_HOST=127.0.0.1 DB_PASS=your_password uvicorn app.main:app --reload --port 8088
```

访问 http://localhost:8088 验证启动成功。

---

## 代码风格

- Python 3.11+，全异步（async/await）
- 遵循现有模块分层：scrapers/ 负责采集，sync.py 负责聚合，orchestrator.py 负责编排
- 不在 scraper 中直接写统一业务表，只写 origin_* 快照表

---

## 新增平台爬虫

如需接入新平台，参考 `docs/architecture.md` 中的接口约定，步骤：

1. 在 `app/scrapers/` 下新建 `<platform>.py`
2. 实现 `fetch_specs(series_list, session)` / `fetch_dealers(series_list, session)` / `fetch_prices(dealer_specs, session)` 三个方法
3. 在 `app/scrapers/db_ops.py` 添加对应的 `insert_origin_*` 写入函数
4. 在 `app/orchestrator.py` 的三个 `run_*` 函数中注册新平台

---

## 提交规范

使用 [Conventional Commits](https://www.conventionalcommits.org/zh-hans/) 格式：

```
feat: 新增功能
fix: 修复 bug
refactor: 重构（不影响功能）
docs: 文档变更
chore: 构建/配置变更
```

---

## PR 流程

1. Fork 本仓库
2. 基于 `main` 创建 feature 分支：`git checkout -b feat/your-feature`
3. 提交变更（每个逻辑变更单独 commit）
4. 发起 Pull Request，填写模板中要求的内容
5. 等待 Review

---

## 问题反馈

- Bug 报告：使用 [Bug Report 模板](.github/ISSUE_TEMPLATE/bug_report.md)
- 功能请求：使用 [Feature Request 模板](.github/ISSUE_TEMPLATE/feature_request.md)
```

---

## Task 4：新建 GitHub 模板文件

**Files:**
- Create: `.github/ISSUE_TEMPLATE/bug_report.md`
- Create: `.github/ISSUE_TEMPLATE/feature_request.md`
- Create: `.github/pull_request_template.md`

### 4.1 bug_report.md

- [ ] 新建 `.github/ISSUE_TEMPLATE/bug_report.md`：

```markdown
---
name: Bug 报告
about: 报告一个可重现的 bug
title: '[BUG] '
labels: bug
assignees: ''
---

## 问题描述

<!-- 清晰简洁地描述 bug 是什么 -->

## 复现步骤

1.
2.
3.

## 期望行为

<!-- 你期望发生什么 -->

## 实际行为

<!-- 实际发生了什么，附上错误信息/截图 -->

## 环境信息

- OS：
- Python 版本：
- Docker 版本（如适用）：
- 采集平台（汽车之家 / 懂车帝 / 易车）：

## 附加信息

<!-- 日志、截图或其他相关信息 -->
```

### 4.2 feature_request.md

- [ ] 新建 `.github/ISSUE_TEMPLATE/feature_request.md`：

```markdown
---
name: 功能请求
about: 提出新功能建议
title: '[FEAT] '
labels: enhancement
assignees: ''
---

## 问题背景

<!-- 这个功能解决了什么问题？例如：我在使用时发现... -->

## 期望功能

<!-- 清晰描述你希望实现的功能 -->

## 替代方案

<!-- 你考虑过哪些其他解决方案？ -->

## 附加信息

<!-- 其他相关上下文、截图等 -->
```

### 4.3 pull_request_template.md

- [ ] 新建 `.github/pull_request_template.md`：

```markdown
## 改动说明

<!-- 这个 PR 做了什么？为什么需要这个改动？ -->

## 变更类型

- [ ] Bug 修复
- [ ] 新功能
- [ ] 重构
- [ ] 文档更新
- [ ] 其他：

## 相关 Issue

<!-- 关联的 Issue 编号，如：Closes #123 -->

## 测试步骤

<!-- 如何验证这个改动是正确的？ -->

1.
2.

## 自查清单

- [ ] 代码遵循项目的代码风格
- [ ] 已在本地测试通过
- [ ] 不含硬编码的凭证或密钥
```

---

## Task 5：新建 docs/architecture.md

**Files:**
- Create: `docs/architecture.md`

- [ ] 新建 `docs/architecture.md`，内容如下：

```markdown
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
```

---

## Task 6：新建 docs/platform-ids.md

**Files:**
- Create: `docs/platform-ids.md`

- [ ] 新建 `docs/platform-ids.md`，内容如下：

```markdown
# 三平台 ID 获取指引

本文说明如何获取各平台的**车系 ID** 和**城市 ID**，这些均为可从平台 URL 直接提取的公开信息。

> ⚠️ 平台认证凭证（AUTOHOME_AUTH、YICHE_SIGN_KEY 等）不在本文档范围内，需自行获取。

---

## 汽车之家

### 车系 ID（autohome_id）

打开汽车之家任意车系页面，URL 中的数字即为车系 ID：

```
https://www.autohome.com.cn/425/        →  autohome_id = 425
https://www.autohome.com.cn/3813/       →  autohome_id = 3813
```

### 省份 ID

汽车之家按省份查询经销商，常用省份 ID：

| 省份 | ID | 省份 | ID |
|------|-----|------|-----|
| 北京 | 2 | 广东 | 19 |
| 上海 | 9 | 浙江 | 10 |
| 江苏 | 11 | 四川 | 28 |
| 山东 | 15 | 湖北 | 17 |
| 河南 | 16 | 福建 | 13 |

完整省份 ID 列表可在汽车之家经销商搜索页的 Network 请求中找到。

---

## 懂车帝

### 车系 ID（dcd_series_id）

可以**不填**，系统在首次执行 `run_specs` 时会通过搜索接口自动补全。

如需手动填写，打开懂车帝车系页面：

```
https://www.dongchedi.com/auto/series/2024/     →  dcd_series_id = 2024
```

### 城市名称（dcd_city_name）

懂车帝使用城市中文名查询，如"北京"、"上海"、"广州"。

系统内置 80 个活跃城市，存储在 `city` 表的 `dcd_city_name` 字段，通过 `docs/init_data.sql` 初始化。

---

## 易车

### 车系 Slug（yiche_slug）

打开易车任意车系页面，URL 中的拼音部分即为 slug：

```
https://car.yiche.com/xuanyi/           →  yiche_slug = xuanyi
https://car.yiche.com/tiida/            →  yiche_slug = tiida
```

### 城市 ID（yiche_city_id）

易车城市 ID 为数字，存储在 `city` 表的 `yiche_city_id` 字段，通过 `docs/init_data.sql` 初始化。

常用城市 ID：北京=1, 上海=2, 广州=167, 深圳=168, 杭州=52。

---

## 在系统中配置车系

通过前端「经销商/车型」Tab 的车系管理，或直接调用 API：

```bash
POST /api/series
{
  "name": "轩逸",
  "brand_type": "own",
  "autohome_id": "3813",
  "yiche_slug": "xuanyi"
  # dcd_series_id 可留空
}
```
```

---

## Task 7：最终 Commit

- [ ] 暂存所有文档变更：

```bash
git add README.md CONTRIBUTING.md .github/ docs/architecture.md docs/platform-ids.md
```

- [ ] 提交：

```bash
git commit -m "docs: improve opensource documentation"
```

- [ ] 最终验证：

```bash
# 1. 确认密钥已清除
grep -n "Y2FyLXBj\|19DDD1FB\|20mk22w0" app/scrapers/base.py
# 期望：无输出

# 2. 确认 docs/superpowers/ 被忽略
git status docs/superpowers/
# 期望：显示为 ignored 或不出现

# 3. 确认新文件存在
ls .env.example CONTRIBUTING.md docs/architecture.md docs/platform-ids.md
ls .github/ISSUE_TEMPLATE/bug_report.md .github/ISSUE_TEMPLATE/feature_request.md .github/pull_request_template.md
```
