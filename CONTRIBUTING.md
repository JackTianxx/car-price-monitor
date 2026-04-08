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

本项目不自动加载 `.env` 文件，需手动导出环境变量后再启动：

**Linux / macOS：**
```bash
export $(grep -v '^#' .env | xargs)
uvicorn app.main:app --reload --port 8088
```

**Windows（PowerShell）：**
```powershell
Get-Content .env | Where-Object { $_ -notmatch '^#' } | ForEach-Object {
  $k, $v = $_ -split '=', 2; [System.Environment]::SetEnvironmentVariable($k, $v)
}
uvicorn app.main:app --reload --port 8088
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
2. 实现 `fetch_specs`、`fetch_dealers`、`fetch_prices` 三个异步方法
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
