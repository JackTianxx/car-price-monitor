# 开源准备设计文档

**日期**: 2026-04-08
**状态**: 已批准
**目标**: 在不泄露三方平台敏感认证信息的前提下，完善项目 GitHub 开源质量

---

## 背景

项目当前已有基础 README 和 .gitignore，但存在以下问题：
1. `app/scrapers/base.py` 中三方平台认证密钥以 `os.getenv()` 默认值形式硬编码，会随代码开源泄露
2. `docs/superpowers/` 目录含内部开发设计文档，不适合对外开放（当前为未追踪状态 `??`，从未被 commit）
3. README 中的项目结构描述已过时（仍引用已删除的 `scraper.py`）
4. 缺少贡献者指南、Issue/PR 模板、架构文档等开源标准文件

---

## 前提条件（执行前确认）

- [ ] 已在汽车之家后台完成 AUTOHOME_AUTH 密钥轮换或确认该 Token 已失效
- [ ] 已在易车后台确认 YICHE_SIGN_KEY / YICHE_AES_KEY 已失效或完成轮换
- [ ] 执行 `git log --all -- docs/superpowers/` 确认该目录从未被 commit（预期：无输出）

---

## 方案：分两阶段执行

1. **安全清理**：移除密钥默认值、屏蔽内部文档
2. **文档补充**：更新 README、新建贡献者文档、架构文档、GitHub 模板

---

## 第一部分：安全清理

### 1.1 `base.py` 密钥处理（混合策略）

| Python 常量名 | 对应 env var | 处理方式 | 理由 |
|--------------|-------------|----------|------|
| `AUTOHOME_AUTH` | `AUTOHOME_AUTH` | fallback 改为 `""` | 真实 Basic Auth Token，不可泄露 |
| `YICHE_PC_ENCRYPT_KEY` | `YICHE_SIGN_KEY` | fallback 改为 `""` | 真实 MD5 签名密钥 |
| `YICHE_AES_KEY` | `YICHE_AES_KEY` | fallback 改为 `""` | 真实 AES 解密密钥 |
| `YICHE_PC_CID` | 保留 `"508"` | 易车网公开的平台类型标识（PC端固定值，非项目专属） |
| `DONGCHEDI_AID` | 保留 `"1839"` | 懂车帝公开的 web_pc app_id（固定值，非账号绑定） |
| `PROXY_URL` / `PROXY_API` | 保留 `""` | 本身已为空 |

**密钥清空后的行为**：三个密钥为空时，对应平台的采集请求会返回认证失败错误，不会静默出错。用户可通过 `.env` 文件注入正确值。

### 1.2 `.gitignore` 追加

```
# 内部开发文档（不对外开放）
docs/superpowers/
```

**前置核查**：执行 `git log --all -- docs/superpowers/` 确认无历史追踪记录后再依赖此方案。

### 1.3 `.env.example` 新建

扫描全项目 `os.getenv` 调用后的完整变量列表：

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

### 1.4 历史提交处理

不执行 git 历史清洗（会重写提交历史，破坏已有 fork 或协作者本地仓库）。

**前提**：密钥在三方平台侧已失效或完成轮换（见前提条件），由项目维护者完成并记录轮换时间。

**README 安全说明**：
> ⚠️ 安全声明：仓库早期提交的代码中包含三方平台认证凭证，上述凭证均已在对应平台侧完成失效处理（AUTOHOME_AUTH 于 [日期] 轮换，易车密钥于 [日期] 轮换）。请勿直接 checkout 历史提交中的认证信息用于生产环境，所有凭证需通过 `.env` 文件自行配置。

---

## 第二部分：文档补充

### 2.1 README.md 更新

1. 修复项目结构树（对齐当前三层架构）
2. 新增 `.env 配置` 小节（列出必填 / 可选变量，引导至 `.env.example`）
3. 新增`架构简介`段落（三阶段流程文字描述）
4. 确认截图引用路径有效（`overview.png` / `crawl-tab.png` / `prices-tab.png`）

### 2.2 新建文件

| 文件路径 | 目标读者 | 核心内容 |
|----------|----------|----------|
| `CONTRIBUTING.md` | 贡献者 | 见 2.3 |
| `.github/ISSUE_TEMPLATE/bug_report.md` | 用户 | 复现步骤、期望行为、环境信息 |
| `.github/ISSUE_TEMPLATE/feature_request.md` | 用户 | 问题描述、期望功能、替代方案 |
| `.github/pull_request_template.md` | 贡献者 | 改动说明、测试步骤、相关 Issue |
| `docs/architecture.md` | 贡献者 | 见 2.4 |
| `docs/platform-ids.md` | 部署者 | 见 2.5 |

### 2.3 CONTRIBUTING.md 内容提纲

侧重"如何贡献代码"，不重复架构文档中的系统设计内容：

1. **本地开发环境搭建**
   - 依赖安装（`pip install -r requirements.txt`）
   - 数据库初始化（`docs/init_data.sql`）
   - `.env` 配置（引用 `.env.example`）
   - 启动命令
2. **代码风格**：Python 3.11+，异步优先，遵循现有模块结构
3. **新增平台爬虫（操作步骤）**：在 `app/scrapers/` 下新建文件，参考 `docs/architecture.md` 了解接口约定，此处仅列步骤清单，不重复接口定义
4. **提交规范**：Conventional Commits 格式
5. **PR 流程**：Fork → feature branch → PR → Review

**与 `docs/architecture.md` 的边界**：CONTRIBUTING.md 回答"怎么做"，architecture.md 回答"是什么"。爬虫接口约定的定义在 architecture.md，CONTRIBUTING.md 引用它而不重复定义。

### 2.4 `docs/architecture.md` 内容定位

**目标读者**：贡献者（理解代码结构，参与修改）

内容：
- 系统整体架构图（文字版 ASCII 或 Mermaid）
- 三层表结构说明（配置层 / 快照层 / 统一层）
- 三阶段采集流程（specs → dealers → prices）
- Sync 匹配算法概述（spec 三步匹配、dealer 三步匹配、short_name 提取规则）
- 关键文件索引

不包含：三方平台 API 参数细节、认证方式、签名算法

### 2.5 `docs/platform-ids.md` 内容

面向部署者，说明如何获取各平台 ID。**重要区分**：
- 车系 ID / 城市 ID 均为**公开信息**，直接从平台 URL 提取，无需申请资质
- 平台认证凭证（AUTOHOME_AUTH、YICHE_SIGN_KEY 等）属于**账号凭证**，需自行申请或逆向，文档不涉及此部分

具体内容：
- 汽车之家：车系 ID（URL `autohome.com.cn/425/` → ID=425）、省份 ID 常用列表
- 懂车帝：车系 ID（可不填，首次采集自动搜索补全）
- 易车：车系 slug（URL `car.yiche.com/xuanyi/` → slug=xuanyi）、城市 ID

说明"平台认证凭证如何获取"超出本文档范围，引导用户自行研究或参考相关技术社区。

### 2.6 已有文档处置

| 文件 | 处置 |
|------|------|
| `docs/scraper-fragile-points.md` | 保留，对贡献者有排障价值 |
| `docs/architecture-refactor.md` | 检查内容，若含内部信息加入 `.gitignore`，否则保留 |

---

## 执行顺序

### Commit 1：安全清理（`chore: remove hardcoded api credentials`）
- `app/scrapers/base.py`：清空三个密钥 fallback
- `.env.example`：新建
- `.gitignore`：追加 `docs/superpowers/`

### Commit 2：文档补充（`docs: improve opensource documentation`）
- `README.md`：更新结构树、.env 说明、架构概述
- `CONTRIBUTING.md`：新建
- `.github/ISSUE_TEMPLATE/bug_report.md`：新建
- `.github/ISSUE_TEMPLATE/feature_request.md`：新建
- `.github/pull_request_template.md`：新建
- `docs/architecture.md`：新建
- `docs/platform-ids.md`：新建

---

## 不在范围内

- 不重构代码
- 不清洗 git 历史
- 不修改 Docker / 部署配置
- 不添加 CI/CD
- 不修改 `docs/scraper-fragile-points.md` 内容

---

## 成功标准

| 标准 | 验证方法 |
|------|----------|
| `base.py` 中无明文密钥 | `grep -n "AUTOHOME_AUTH\|YICHE_AES_KEY\|YICHE_SIGN_KEY" app/scrapers/base.py` 输出行不含真实值 |
| `docs/superpowers/` 不被追踪 | `git status` 输出中 `docs/superpowers/` 不出现（或显示为 ignored） |
| README 结构与实际一致 | 对照 `ls app/` 手工核查结构树 |
| 新用户能独立部署 | 按 README + `.env.example` + `platform-ids.md` 走一遍流程，无需阅读源码 |
