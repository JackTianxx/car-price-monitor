# 前端页面重新设计 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将现有5个Tab重新设计为新5个Tab（概览/采集/原始数据/经销商·车型/报价），核心是信息自给自足。

**Architecture:** 后端先行——先改 DB 模型和采集器日志，再新增 API 端点，最后重写前端。数据库可全量清空，不考虑历史兼容。前端保持单 HTML 文件架构，新引入 ECharts 5.x 离线文件做图表。

**Tech Stack:** FastAPI + SQLAlchemy + MySQL / Vue3 + ElementPlus (CDN) + ECharts 5.x (本地) / 单 HTML 文件

**Spec:** `docs/superpowers/specs/2026-03-27-frontend-redesign-design.md`

**重要前提:** 用户已确认可删除所有数据表数据，表结构可直接破坏性变更。

---

## 文件结构

| 文件 | 操作 | 职责 |
|------|------|------|
| `app/models.py` | 修改 | ApiCallLog 新增5字段 |
| `app/main.py` | 修改 | 增量迁移添加新字段 |
| `app/scrapers/base.py` | 修改 | safe_request 改为每次 attempt 独立记录日志 |
| `app/scrapers/db_ops.py` | 修改 | log_api_call 支持新字段 |
| `app/scrapers/autohome.py` | 修改 | _fetch_one 传入 city/proxy_ip 到 log_api_call |
| `app/scrapers/dongchedi.py` | 修改 | _fetch_one 传入 city/proxy_ip 到 log_api_call |
| `app/scrapers/yiche.py` | 修改 | _fetch_one 传入 city/proxy_ip 到 log_api_call |
| `app/routers/api.py` | 修改 | 新增 ~10 个 API 端点，扩展 3 个现有端点 |
| `app/static/index.html` | 重写 | 全新5个Tab前端 |
| `app/static/echarts.min.js` | 新增 | ECharts 5.x 离线文件 |

---

### Task 1: DB 模型 + 迁移（ApiCallLog 新增字段）

**Files:**
- Modify: `app/models.py:355-415` (ApiCallLog 类)
- Modify: `app/main.py:30-71` (_migrate_add_columns)

- [ ] **Step 1: 修改 ApiCallLog 模型，新增5个字段**

`app/models.py` — 在 ApiCallLog 类中 `duration_ms` 和 `created_at` 之间新增：

```python
    city            = Column(String(32), comment="请求城市名")
    attempt_num     = Column(Integer, default=1, comment="第几次尝试(1/2/3)")
    parent_log_id   = Column(BigInteger, comment="重试关联的首次日志ID")
    proxy_ip        = Column(String(64), comment="代理IP(脱敏)")
```

注意：`error_type` 字段已存在（String(50)），其枚举值需在采集器端统一为 `timeout` / `http_403` / `http_429` / `http_error` / `success`。

- [ ] **Step 2: 在 _migrate_add_columns 中添加新字段迁移**

`app/main.py` — 在 migrations 列表末尾追加：

```python
    "ALTER TABLE api_call_log ADD COLUMN city VARCHAR(32) DEFAULT NULL",
    "ALTER TABLE api_call_log ADD COLUMN attempt_num TINYINT DEFAULT 1",
    "ALTER TABLE api_call_log ADD COLUMN parent_log_id BIGINT DEFAULT NULL",
    "ALTER TABLE api_call_log ADD COLUMN proxy_ip VARCHAR(64) DEFAULT NULL",
    "CREATE INDEX ix_acl_city ON api_call_log(task_id, city)",
```

- [ ] **Step 3: 启动应用验证迁移成功**

```bash
cd F:/tjj/car-price-monitor
python -c "from app.main import init_db; init_db()"
```

预期：无报错，新字段已添加。

- [ ] **Step 4: 提交**

```bash
git add app/models.py app/main.py
git commit -m "feat: api_call_log 新增 city/attempt_num/parent_log_id/proxy_ip 字段"
```

---

### Task 2: 采集器日志增强（每次 attempt 独立记录）

**Files:**
- Modify: `app/scrapers/db_ops.py:299-357` (log_api_call)
- Modify: `app/scrapers/base.py:250-355` (safe_request)

- [ ] **Step 1: 扩展 log_api_call 函数签名**

`app/scrapers/db_ops.py` — log_api_call 新增参数：

```python
def log_api_call(
    db_factory,
    task_id: int,
    platform: str,
    series_id: int,
    api_name: str,
    url: str = "",
    request_params: str = "",
    http_status: int = None,
    biz_status: str = "",
    response_body: str = None,
    success: bool = True,
    error_type: str = None,
    error_msg: str = None,
    duration_ms: int = 0,
    # ---- 新增 ----
    city: str = None,
    attempt_num: int = 1,
    parent_log_id: int = None,
    proxy_ip: str = None,
):
```

在构造 entry 字典时加入新字段：

```python
    entry = {
        # ...现有字段...
        "city": (city or "")[:32] or None,
        "attempt_num": attempt_num,
        "parent_log_id": parent_log_id,
        "proxy_ip": (proxy_ip or "")[:64] or None,
    }
```

- [ ] **Step 2: 新增 log_api_call_sync 函数（返回 log ID，用于重试关联）**

在 `db_ops.py` 中新增函数——需要同步写入单条日志并返回 ID（用作 parent_log_id）：

```python
def log_api_call_get_id(db_factory, **kwargs) -> int | None:
    """写入单条API日志并返回其ID（用于重试链的parent_log_id）"""
    entry = _build_log_entry(**kwargs)
    try:
        db = db_factory()
        obj = ApiCallLog(**entry)
        db.add(obj)
        db.commit()
        log_id = obj.id
        db.close()
        return log_id
    except Exception:
        return None
```

同时将 entry 构造逻辑抽取为 `_build_log_entry(**kwargs) -> dict` 复用。

- [ ] **Step 3: 修改 safe_request 记录每次 attempt**

`app/scrapers/base.py` 的 safe_request 函数：

核心改动：在重试循环中，第1次尝试用 `log_api_call_get_id` 记录并获取 `parent_id`；后续重试传入 `parent_log_id=parent_id` 和 `attempt_num=attempt+1`。

关键代码段（在重试循环内，每次请求结束后）：

```python
    # 代理IP脱敏
    masked_ip = None
    if current_proxy:
        parts = current_proxy.split(":")
        if parts:
            ip_parts = parts[0].split(".")
            masked_ip = f"{ip_parts[0]}.{ip_parts[1]}.x.x" if len(ip_parts) >= 3 else parts[0]

    # 解析城市参数（从URL或request_params）
    city_name = _extract_city_from_url(url, platform)

    log_kwargs = dict(
        db_factory=SessionLocal,
        task_id=task_id, platform=platform, series_id=series_id,
        api_name=api_name, url=url, request_params=request_params,
        http_status=resp.status_code if resp else None,
        success=is_success,
        error_type=err_type,  # timeout/http_403/http_429/http_error/success
        error_msg=err_msg,
        duration_ms=int(elapsed * 1000),
        response_body=resp_text,
        city=city_name,
        attempt_num=attempt + 1,
        parent_log_id=parent_id if attempt > 0 else None,
        proxy_ip=masked_ip,
    )

    if attempt == 0:
        parent_id = log_api_call_get_id(**log_kwargs)
    else:
        log_api_call(**log_kwargs)
```

**方案（明确）**：不改 safe_request 签名。各 scraper 的 `_fetch_one` 方法在调用 `log_api_call` 时直接传入 `city=city_name`（上下文已有）、`proxy_ip=masked_ip`、`attempt_num`、`parent_log_id`。safe_request 本身只负责返回 response，日志由上层写入。

- [ ] **Step 4: 修改三平台 scraper 的日志调用**

**Files:**
- Modify: `app/scrapers/autohome.py` — `_fetch_one` 方法中调用 `log_api_call` 处，新增传参 `city=city_name`（从采集上下文获取）
- Modify: `app/scrapers/dongchedi.py` — 同上
- Modify: `app/scrapers/yiche.py` — 同上

各平台采集时城市名的来源：
- autohome: `city.name`（循环中已有）
- dongchedi: `city.dcd_city_name`
- yiche: `city.name`

每个 scraper 的 _fetch_one 内，在现有 `log_api_call(...)` 调用中加入 `city=city_name`。代理IP脱敏在 base.py 中新增辅助函数 `mask_proxy_ip(proxy_str)`：

```python
def mask_proxy_ip(proxy: str) -> str | None:
    if not proxy:
        return None
    parts = proxy.split(":")
    ip_parts = parts[0].split(".")
    return f"{ip_parts[0]}.{ip_parts[1]}.x.x" if len(ip_parts) >= 3 else parts[0]
```

- [ ] **Step 5: 验证采集器改动不破坏现有流程**

启动应用，执行单车系小范围采集测试：

```bash
curl -X POST "http://localhost:8000/api/crawl/start" -H "Content-Type: application/json" -d '{"series_id": 1}'
```

检查 `api_call_log` 表新字段是否有值：

```sql
SELECT id, city, attempt_num, parent_log_id, proxy_ip, error_type FROM api_call_log ORDER BY id DESC LIMIT 10;
```

- [ ] **Step 6: 提交**

```bash
git add app/scrapers/base.py app/scrapers/db_ops.py
git commit -m "feat: 采集器日志增强，每次重试独立记录，支持city/proxy_ip/重试链"
```

---

### Task 3: 后端 — 采集监控 API（4个新端点）

**Files:**
- Modify: `app/routers/api.py` (在采集任务区块后新增)

- [ ] **Step 1: 实现 GET /api/crawl/monitor/summary**

```python
@router.get("/crawl/monitor/summary")
def crawl_monitor_summary(task_id: int = None, db: Session = Depends(get_db)):
    """最近一次（或指定）任务的监控指标卡"""
    if not task_id:
        task = db.query(CrawlTask).filter(CrawlTask.status == "done", CrawlTask.task_type == "full") \
            .order_by(CrawlTask.id.desc()).first()
        if not task:
            return {"error": "无已完成任务"}
        task_id = task.id
    else:
        task = db.query(CrawlTask).get(task_id)

    # 各平台报价数
    platform_counts = {}
    for model, pname in [(AhPrice, "autohome"), (DcdPrice, "dongchedi"), (YcPrice, "yiche")]:
        platform_counts[pname] = db.query(func.count(model.id)).filter(model.task_id == task_id).scalar() or 0

    total_prices = sum(platform_counts.values())

    # 耗时
    duration_sec = None
    if task and task.finished_at and task.created_at:
        duration_sec = int((task.finished_at - task.created_at).total_seconds())

    # 各平台成功率（从 api_call_log）
    platform_stats = {}
    for pname in ["autohome", "dongchedi", "yiche"]:
        total_req = db.query(func.count(ApiCallLog.id)) \
            .filter(ApiCallLog.task_id == task_id, ApiCallLog.platform == pname, ApiCallLog.attempt_num == 1).scalar() or 0
        failed_req = db.query(func.count(ApiCallLog.id)) \
            .filter(ApiCallLog.task_id == task_id, ApiCallLog.platform == pname,
                    ApiCallLog.attempt_num == 1, ApiCallLog.success == False).scalar() or 0
        platform_stats[pname] = {"total": total_req, "failed": failed_req, "success": total_req - failed_req}

    total_requests = sum(s["total"] for s in platform_stats.values())
    total_failed = sum(s["failed"] for s in platform_stats.values())
    success_rate = round((1 - total_failed / total_requests) * 100, 2) if total_requests > 0 else 100

    # 经销商数
    dealer_count = 0
    for model in [AhDealer, DcdDealer, YcDealer]:
        dealer_count += db.query(func.count(model.id)).filter(model.task_id == task_id).scalar() or 0

    # 较上次变化
    prev_task = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full", CrawlTask.id < task_id
    ).order_by(CrawlTask.id.desc()).first()
    prev_total = 0
    if prev_task:
        for model in [AhPrice, DcdPrice, YcPrice]:
            prev_total += db.query(func.count(model.id)).filter(model.task_id == prev_task.id).scalar() or 0

    return {
        "task_id": task_id,
        "total_prices": total_prices,
        "price_delta": total_prices - prev_total if prev_task else None,
        "duration_sec": duration_sec,
        "success_rate": success_rate,
        "dealer_count": dealer_count,
        "platform_stats": platform_stats,
        "platform_counts": platform_counts,
    }
```

- [ ] **Step 2: 实现 GET /api/crawl/monitor/city-failures**

```python
@router.get("/crawl/monitor/city-failures")
def crawl_city_failures(task_id: int, db: Session = Depends(get_db)):
    """按城市聚合失败详情"""
    rows = db.query(
        ApiCallLog.city,
        ApiCallLog.platform,
        func.count(ApiCallLog.id).label("total"),
        func.sum(case((ApiCallLog.success == False, 1), else_=0)).label("failed"),
    ).filter(
        ApiCallLog.task_id == task_id,
        ApiCallLog.city.isnot(None),
        ApiCallLog.attempt_num == 1,  # 只统计首次尝试
    ).group_by(ApiCallLog.city, ApiCallLog.platform).all()

    # 错误类型统计
    error_rows = db.query(
        ApiCallLog.city,
        ApiCallLog.platform,
        ApiCallLog.error_type,
        func.count(ApiCallLog.id).label("cnt"),
    ).filter(
        ApiCallLog.task_id == task_id,
        ApiCallLog.city.isnot(None),
        ApiCallLog.success == False,
    ).group_by(ApiCallLog.city, ApiCallLog.platform, ApiCallLog.error_type).all()

    # 组装
    city_map = {}
    for r in rows:
        if r.city not in city_map:
            city_map[r.city] = {"city": r.city, "platforms": {}, "total_failed": 0, "total_requests": 0}
        city_map[r.city]["platforms"][r.platform] = {"total": r.total, "failed": r.failed}
        city_map[r.city]["total_failed"] += r.failed
        city_map[r.city]["total_requests"] += r.total

    for r in error_rows:
        if r.city in city_map:
            plat = city_map[r.city]["platforms"].get(r.platform, {})
            errors = plat.setdefault("errors", {})
            errors[r.error_type] = r.cnt

    # 只返回有失败的城市，按失败数降序
    failed_cities = [v for v in city_map.values() if v["total_failed"] > 0]
    failed_cities.sort(key=lambda x: x["total_failed"], reverse=True)

    total_all = sum(v["total_requests"] for v in city_map.values())
    failed_all = sum(v["total_failed"] for v in city_map.values())

    return {
        "total_cities": len(city_map),
        "failed_cities_count": len(failed_cities),
        "total_requests": total_all,
        "total_failed": failed_all,
        "success_rate": round((1 - failed_all / total_all) * 100, 2) if total_all else 100,
        "cities": failed_cities,
    }
```

- [ ] **Step 3: 实现 GET /api/crawl/monitor/request-log**

```python
@router.get("/crawl/monitor/request-log")
def crawl_request_log(
    task_id: int, city: str = "", platform: str = "",
    status: str = "fail", page: int = 1, size: int = 20,
    db: Session = Depends(get_db),
):
    """请求级日志（含重试链）"""
    q = db.query(ApiCallLog).filter(ApiCallLog.task_id == task_id)
    if city:
        q = q.filter(ApiCallLog.city == city)
    if platform:
        q = q.filter(ApiCallLog.platform == platform)
    if status == "fail":
        q = q.filter(ApiCallLog.success == False)

    # 只统计首次尝试
    q = q.filter(ApiCallLog.attempt_num == 1)
    total = q.count()
    main_logs = q \
        .order_by(ApiCallLog.id.desc()).offset((page - 1) * size).limit(size).all()

    result = []
    for log in main_logs:
        # 查重试链
        retries = []
        if log.id:
            retry_rows = db.query(ApiCallLog).filter(
                ApiCallLog.parent_log_id == log.id
            ).order_by(ApiCallLog.attempt_num).all()
            retries = [{
                "attempt_num": r.attempt_num,
                "proxy_ip": r.proxy_ip,
                "error_type": r.error_type,
                "http_status": r.http_status,
                "success": r.success,
                "duration_ms": r.duration_ms,
            } for r in retry_rows]

        result.append({
            "id": log.id,
            "platform": log.platform,
            "city": log.city,
            "api_name": log.api_name,
            "request_url_readable": log.request_url_readable,
            "request_params": log.request_params,
            "http_status": log.http_status,
            "success": log.success,
            "error_type": log.error_type,
            "error_msg": log.error_msg,
            "duration_ms": log.duration_ms,
            "proxy_ip": log.proxy_ip,
            "response_body": (log.response_body or "")[:500],
            "created_at": str(log.created_at) if log.created_at else None,
            "retry_chain": [
                {"attempt_num": 1, "proxy_ip": log.proxy_ip, "error_type": log.error_type,
                 "http_status": log.http_status, "success": log.success, "duration_ms": log.duration_ms}
            ] + retries,
        })

    return {"total": total, "page": page, "size": size, "items": result}
```

- [ ] **Step 4: 实现 GET /api/crawl/monitor/trend**

```python
@router.get("/crawl/monitor/trend")
def crawl_monitor_trend(db: Session = Depends(get_db)):
    """近10次full任务各平台报价量"""
    tasks = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full"
    ).order_by(CrawlTask.id.desc()).limit(10).all()

    result = []
    for t in reversed(tasks):
        item = {"task_id": t.id, "crawl_date": str(t.created_at.date()) if t.created_at else ""}
        for model, pname in [(AhPrice, "ah_count"), (DcdPrice, "dcd_count"), (YcPrice, "yc_count")]:
            item[pname] = db.query(func.count(model.id)).filter(model.task_id == t.id).scalar() or 0
        result.append(item)

    return result
```

- [ ] **Step 5: 验证4个新端点**

```bash
curl "http://localhost:8000/api/crawl/monitor/summary" | python -m json.tool
curl "http://localhost:8000/api/crawl/monitor/trend" | python -m json.tool
```

- [ ] **Step 6: 提交**

```bash
git add app/routers/api.py
git commit -m "feat: 采集监控4个新API (summary/city-failures/request-log/trend)"
```

---

### Task 4: 后端 — 原始数据 API（2个端点）

**Files:**
- Modify: `app/routers/api.py`

- [ ] **Step 1: 实现 GET /api/raw/summary**

```python
@router.get("/raw/summary")
def raw_summary(task_id: int = None, db: Session = Depends(get_db)):
    """原始数据9格汇总（3平台×3类型）"""
    if not task_id:
        task = db.query(CrawlTask).filter(CrawlTask.status == "done", CrawlTask.task_type == "full") \
            .order_by(CrawlTask.id.desc()).first()
        task_id = task.id if task else None
    if not task_id:
        return {"platforms": {}}

    # 上一次任务（用于计算变化量）
    prev_task = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full", CrawlTask.id < task_id
    ).order_by(CrawlTask.id.desc()).first()

    # 近5次任务（用于趋势）
    recent_tasks = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full"
    ).order_by(CrawlTask.id.desc()).limit(5).all()

    PLATFORM_MAP = {
        "autohome": {"spec": AhCarSpec, "dealer": AhDealer, "price": AhPrice},
        "dongchedi": {"spec": DcdCarSpec, "dealer": DcdDealer, "price": DcdPrice},
        "yiche": {"spec": YcCarSpec, "dealer": YcDealer, "price": YcPrice},
    }

    result = {}
    for pname, models in PLATFORM_MAP.items():
        pdata = {}
        for dtype, model in models.items():
            count = db.query(func.count(model.id)).filter(model.task_id == task_id).scalar() or 0

            # 匹配数（通过统一表反查）
            matched_count = _count_matched(db, pname, dtype, task_id)

            # 城市覆盖 / 车系覆盖
            extra = {}
            # dealer 表有 city 字段; price 表各平台城市字段不同(ah_city_id/city_name/yc_city_id)
            # 统一用 dealer 表的 city 字段做城市覆盖统计
            if dtype == "dealer" and hasattr(model, "city"):
                extra["city_count"] = db.query(func.count(distinct(model.city))) \
                    .filter(model.task_id == task_id).scalar() or 0
            if dtype == "spec":
                extra["series_count"] = db.query(func.count(distinct(model.series_id))) \
                    .filter(model.task_id == task_id).scalar() or 0

            # 价格统计（仅 price 类型）
            if dtype == "price" and hasattr(model, "price"):
                price_col = model.price  # origin 表的 price 字段（非 DealerPrice）
                guide_col = model.guide_price if hasattr(model, "guide_price") else None
                stats = db.query(
                    func.avg(price_col), func.min(price_col)
                ).filter(model.task_id == task_id, price_col > 0).first()
                if stats[0]:
                    extra["avg_price"] = round(float(stats[0]), 2)
                    extra["min_price"] = round(float(stats[1]), 2)
                # 均优惠（guide_price - price 的均值）
                if guide_col is not None:
                    avg_discount = db.query(func.avg(guide_col - price_col)) \
                        .filter(model.task_id == task_id, price_col > 0, guide_col > 0).scalar()
                    if avg_discount:
                        extra["avg_discount"] = round(float(avg_discount), 2)

            # 较上次变化
            prev_count = 0
            if prev_task:
                prev_count = db.query(func.count(model.id)).filter(model.task_id == prev_task.id).scalar() or 0

            # 趋势（近5次）
            trend = []
            for rt in reversed(recent_tasks):
                trend.append(db.query(func.count(model.id)).filter(model.task_id == rt.id).scalar() or 0)

            pdata[dtype] = {
                "count": count,
                "matched_count": matched_count,
                "delta": count - prev_count if prev_task else None,
                "trend": trend,
                **extra,
            }
        result[pname] = pdata

    return {"task_id": task_id, "platforms": result}
```

辅助函数 `_count_matched` 实现匹配数统计（在 api.py 文件顶部区域）：

```python
def _count_matched(db, platform, dtype, task_id):
    """统计某平台某类型在指定任务中已匹配到统一表的数量"""
    PLATFORM_MAP_MODELS = {
        "autohome": {"spec": (AhCarSpec, "ah_spec_id", CarSpec, "autohome_spec_id"),
                      "dealer": (AhDealer, "ah_dealer_id", Dealer, "autohome_dealer_id"),
                      "price": None},
        "dongchedi": {"spec": (DcdCarSpec, "dcd_spec_id", CarSpec, "dongchedi_car_id"),
                       "dealer": (DcdDealer, "dcd_dealer_id", Dealer, "dongchedi_dealer_id"),
                       "price": None},
        "yiche": {"spec": (YcCarSpec, "yc_spec_id", CarSpec, "yiche_car_id"),
                   "dealer": (YcDealer, "yc_dealer_id", Dealer, "yiche_dealer_id"),
                   "price": None},
    }
    mapping = PLATFORM_MAP_MODELS.get(platform, {}).get(dtype)
    if not mapping:
        return 0  # price 类型的匹配通过 spec+dealer 间接判断，暂返回0
    origin_model, origin_id_field, unified_model, unified_id_field = mapping
    # 简化：统计 origin 表中 platform_id 在 unified 表中有对应记录的数量
    origin_ids = db.query(getattr(origin_model, origin_id_field)) \
        .filter(origin_model.task_id == task_id).subquery()
    return db.query(func.count()).select_from(unified_model) \
        .filter(getattr(unified_model, unified_id_field).in_(origin_ids)).scalar() or 0
```

- [ ] **Step 2: 扩展 GET /api/origin/list（替代现有 /origin/detail）**

新建端点（保留旧端点兼容）：

```python
@router.get("/origin/list")
def origin_list(
    platform: str = "autohome", type: str = "price",
    city: str = "", series_id: int = 0, crawl_date: str = "",
    matched: str = "",  # "true"/"false"/""
    page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    """原始数据列表，支持多维过滤，返回匹配状态"""
    MODEL_MAP = {
        ("autohome", "spec"): AhCarSpec, ("autohome", "dealer"): AhDealer, ("autohome", "price"): AhPrice,
        ("dongchedi", "spec"): DcdCarSpec, ("dongchedi", "dealer"): DcdDealer, ("dongchedi", "price"): DcdPrice,
        ("yiche", "spec"): YcCarSpec, ("yiche", "dealer"): YcDealer, ("yiche", "price"): YcPrice,
    }
    model = MODEL_MAP.get((platform, type))
    if not model:
        return {"error": "invalid platform/type"}

    # 默认取最新任务
    if not crawl_date:
        task = db.query(CrawlTask).filter(CrawlTask.status == "done", CrawlTask.task_type == "full") \
            .order_by(CrawlTask.id.desc()).first()
        task_id = task.id if task else 0
    else:
        task = db.query(CrawlTask).filter(
            func.date(CrawlTask.created_at) == crawl_date, CrawlTask.status == "done"
        ).order_by(CrawlTask.id.desc()).first()
        task_id = task.id if task else 0

    q = db.query(model).filter(model.task_id == task_id)

    # 城市过滤
    if city and hasattr(model, "city"):
        q = q.filter(model.city == city)

    # 车系过滤
    if series_id and hasattr(model, "series_id"):
        q = q.filter(model.series_id == series_id)

    total = q.count()
    rows = q.order_by(model.id.desc()).offset((page - 1) * size).limit(size).all()

    # 反查匹配状态
    items = []
    for row in rows:
        d = {c.name: getattr(row, c.name) for c in row.__table__.columns}
        d["matched_spec_id"] = _reverse_match_spec(db, platform, row)
        d["matched_dealer_id"] = _reverse_match_dealer(db, platform, row)
        items.append(d)

    # 匹配状态过滤（后过滤，小数据量可接受）
    if matched == "true":
        items = [i for i in items if i.get("matched_dealer_id") or i.get("matched_spec_id")]
    elif matched == "false":
        items = [i for i in items if not i.get("matched_dealer_id") and not i.get("matched_spec_id")]

    return {"total": total, "page": page, "size": size, "task_id": task_id, "items": items}
```

辅助函数 `_reverse_match_spec` 和 `_reverse_match_dealer`：

```python
def _reverse_match_spec(db, platform, row):
    """反查 origin record 对应的 unified spec ID"""
    field_map = {"autohome": "autohome_spec_id", "dongchedi": "dongchedi_car_id", "yiche": "yiche_car_id"}
    plat_id_fields = {"autohome": "ah_spec_id", "dongchedi": "dcd_spec_id", "yiche": "yc_spec_id"}
    pid_field = plat_id_fields.get(platform)
    if not pid_field or not hasattr(row, pid_field):
        return None
    pid = getattr(row, pid_field, None)
    if not pid:
        return None
    unified_field = field_map.get(platform)
    # 注意：autohome_spec_id 是 Integer，dongchedi_car_id/yiche_car_id 也是 Integer，不需要 str()
    spec = db.query(CarSpec.id).filter(getattr(CarSpec, unified_field) == pid).first()
    return spec[0] if spec else None

def _reverse_match_dealer(db, platform, row):
    """反查 origin record 对应的 unified dealer ID"""
    field_map = {"autohome": "autohome_dealer_id", "dongchedi": "dongchedi_dealer_id", "yiche": "yiche_dealer_id"}
    plat_id_fields = {"autohome": "ah_dealer_id", "dongchedi": "dcd_dealer_id", "yiche": "yc_dealer_id"}
    pid_field = plat_id_fields.get(platform)
    if not pid_field or not hasattr(row, pid_field):
        return None
    pid = getattr(row, pid_field, None)
    if not pid:
        return None
    unified_field = field_map.get(platform)
    dealer = db.query(Dealer.id).filter(getattr(Dealer, unified_field) == str(pid)).first()
    return dealer[0] if dealer else None
```

- [ ] **Step 3: 验证**

```bash
curl "http://localhost:8000/api/raw/summary" | python -m json.tool
curl "http://localhost:8000/api/origin/list?platform=autohome&type=price&page=1&size=5" | python -m json.tool
```

- [ ] **Step 4: 提交**

```bash
git add app/routers/api.py
git commit -m "feat: 原始数据API (raw/summary + origin/list 多维过滤+匹配反查)"
```

---

### Task 5: 后端 — 概览扩展 + 报价 API（4个端点）

**Files:**
- Modify: `app/routers/api.py`

- [ ] **Step 1: 扩展 GET /api/stats/overview 返回字段**

在现有 `stats_overview` 函数中新增：

```python
    # 覆盖城市数（最新日期有报价的城市）
    covered_city_count = 0
    if latest_date:
        covered_city_count = db.query(func.count(distinct(Dealer.city))) \
            .join(DealerPrice, DealerPrice.dealer_id == Dealer.id) \
            .filter(DealerPrice.crawl_date == latest_date).scalar() or 0

    # 三平台匹配率
    total_dealers = db.query(func.count(Dealer.id)).scalar() or 0
    three_plat = db.query(func.count(Dealer.id)).filter(
        Dealer.autohome_dealer_id.isnot(None),
        Dealer.dongchedi_dealer_id.isnot(None),
        Dealer.yiche_dealer_id.isnot(None),
    ).scalar() or 0
    three_platform_match_rate = round(three_plat / total_dealers * 100, 1) if total_dealers else 0
```

在返回字典中加入 `covered_city_count` 和 `three_platform_match_rate`。

- [ ] **Step 2: 扩展 GET /api/prices（新增过滤参数）**

修改现有报价查询端点（如不存在则新建），支持 city/price_min/price_max：

```python
@router.get("/prices")
def price_list(
    city: str = "", series_id: int = 0, source: str = "",
    crawl_date: str = "", price_min: float = 0, price_max: float = 0,
    page: int = 1, size: int = 50,
    db: Session = Depends(get_db),
):
    q = db.query(DealerPrice, Dealer.city, Dealer.name.label("dealer_name")) \
        .join(Dealer, DealerPrice.dealer_id == Dealer.id)

    if not crawl_date:
        latest = db.query(func.max(DealerPrice.crawl_date)).scalar()
        crawl_date = str(latest) if latest else ""
    if crawl_date:
        q = q.filter(DealerPrice.crawl_date == crawl_date)
    if city:
        q = q.filter(Dealer.city == city)
    if series_id:
        q = q.filter(DealerPrice.series_id == series_id)
    if source:
        q = q.filter(DealerPrice.source == source)
    if price_min > 0:
        q = q.filter(DealerPrice.dealer_price >= price_min)
    if price_max > 0:
        q = q.filter(DealerPrice.dealer_price <= price_max)

    total = q.count()

    # 汇总统计
    from sqlalchemy import Float
    stats_q = q.with_entities(func.avg(DealerPrice.dealer_price), func.min(DealerPrice.dealer_price), func.max(DealerPrice.dealer_price))
    agg = stats_q.first()
    summary = {
        "total": total,
        "avg_price": round(float(agg[0]), 2) if agg[0] else 0,
        "min_price": round(float(agg[1]), 2) if agg[1] else 0,
        "max_price": round(float(agg[2]), 2) if agg[2] else 0,
    }

    rows = q.order_by(DealerPrice.id.desc()).offset((page - 1) * size).limit(size).all()
    items = []
    for dp, dp_city, dealer_name in rows:
        spec = db.query(CarSpec).get(dp.spec_id) if dp.spec_id else None
        series = db.query(CarSeries).get(dp.series_id) if dp.series_id else None
        items.append({
            "id": dp.id,
            "city": dp_city,
            "series_name": series.name if series else "",
            "spec_name": spec.name if spec else "",
            "dealer_name": dealer_name,
            "price": dp.price,
            "guide_price": spec.guide_price if spec else None,
            "discount": round(dp.price - spec.guide_price, 2) if spec and spec.guide_price and dp.price else None,
            "source": dp.source,
            "crawl_date": str(dp.crawl_date),
        })

    return {"summary": summary, "page": page, "size": size, "items": items}
```

- [ ] **Step 3: 实现 GET /api/prices/history**

```python
@router.get("/prices/history")
def price_history(spec_id: int, dealer_id: int, db: Session = Depends(get_db)):
    """指定spec+dealer的历史报价（近10次full任务）"""
    tasks = db.query(CrawlTask).filter(
        CrawlTask.status == "done", CrawlTask.task_type == "full"
    ).order_by(CrawlTask.id.desc()).limit(10).all()

    result = []
    for t in reversed(tasks):
        prices = db.query(DealerPrice).filter(
            DealerPrice.spec_id == spec_id,
            DealerPrice.dealer_id == dealer_id,
            DealerPrice.crawl_date == func.date(t.created_at),
        ).all()
        for p in prices:
            result.append({
                "crawl_date": str(p.crawl_date),
                "task_id": t.id,
                "source": p.source,
                "price": p.price,
            })

    return result
```

- [ ] **Step 4: 实现 GET /api/prices/cross-platform**

```python
@router.get("/prices/cross-platform")
def price_cross_platform(spec_id: int, city: str, db: Session = Depends(get_db)):
    """同spec同城市三平台当前报价对比"""
    latest = db.query(func.max(DealerPrice.crawl_date)).scalar()
    if not latest:
        return []

    rows = db.query(DealerPrice, Dealer.name.label("dealer_name")) \
        .join(Dealer, DealerPrice.dealer_id == Dealer.id) \
        .filter(DealerPrice.spec_id == spec_id, DealerPrice.crawl_date == latest, Dealer.city == city) \
        .all()

    return [{
        "source": dp.source,
        "dealer_name": dealer_name,
        "price": dp.price,
        "crawl_date": str(dp.crawl_date),
    } for dp, dealer_name in rows]
```

- [ ] **Step 5: 验证**

```bash
curl "http://localhost:8000/api/stats/overview" | python -m json.tool
curl "http://localhost:8000/api/prices?page=1&size=3" | python -m json.tool
```

- [ ] **Step 6: 提交**

```bash
git add app/routers/api.py
git commit -m "feat: 概览扩展(城市覆盖+三平台匹配率) + 报价API(列表/历史/跨平台对比)"
```

---

### Task 6: 下载 ECharts 离线文件

**Files:**
- Create: `app/static/echarts.min.js`

- [ ] **Step 1: 下载 ECharts 5.x 压缩版**

```bash
curl -L "https://cdn.jsdelivr.net/npm/echarts@5.5.1/dist/echarts.min.js" -o "F:/tjj/car-price-monitor/app/static/echarts.min.js"
```

- [ ] **Step 2: 验证文件**

```bash
ls -lh "F:/tjj/car-price-monitor/app/static/echarts.min.js"
head -c 200 "F:/tjj/car-price-monitor/app/static/echarts.min.js"
```

预期：文件约 1MB，开头包含 ECharts 版权注释。

- [ ] **Step 3: 提交**

```bash
git add app/static/echarts.min.js
git commit -m "chore: 添加 ECharts 5.5.1 离线文件"
```

---

### Task 7: 前端 — 基础结构 + 概览 Tab

**Files:**
- Rewrite: `app/static/index.html`

这是最大的任务。前端是单个 HTML 文件（当前 ~2485 行），需要完整重写。以下按子步骤拆分。

- [ ] **Step 1: 写 HTML 骨架（head + CSS 变量 + header + Tab 结构）**

重写 `index.html`，保留现有 CSS 变量和 header 风格，Tab 改为5个新 Tab：

```html
<el-tabs v-model="activeTab" type="border-card" @tab-click="onTabChange">
    <el-tab-pane label="概览" name="overview">...</el-tab-pane>
    <el-tab-pane label="采集" name="crawl">...</el-tab-pane>
    <el-tab-pane label="原始数据" name="raw">...</el-tab-pane>
    <el-tab-pane label="经销商 / 车型" name="dealer-spec">...</el-tab-pane>
    <el-tab-pane label="报价" name="prices">...</el-tab-pane>
</el-tabs>
```

Vue setup 中保留现有的数据结构，新增各 Tab 所需响应式数据。

- [ ] **Step 2: 实现概览 Tab（6指标卡 + 异常告警 + 矩阵 + 趋势图）**

概览 Tab HTML 模板（spec 4.1 所有功能）：
- **数据量异常告警**：迁移现有 anomaly 组件（`v-if="anomaly.has_anomaly"`），保持原有逻辑
- **6个指标卡**：复用 `.stat-cards` 样式，新增 `covered_city_count` 和 `three_platform_match_rate`
- **报价分布矩阵**：迁移现有 matrix-table 代码，点击格子调用 `/api/stats/matrix/drill` 弹出下钻表格
- **近7天趋势图**：ECharts 折线图 `<div id="overview-trend-chart" style="height:200px">`，调用 `/api/crawl/monitor/trend` 取最近7条

Vue 数据：复用现有 `overview` / `anomaly` reactive + 新增 `overviewTrend` ref。

加载逻辑：`loadOverview()` 调用 `/api/stats/overview`（含新字段） + `/api/crawl/monitor/trend`（取前7条） + `/api/stats/matrix`。

- [ ] **Step 3: 验证概览 Tab 渲染正常**

浏览器打开 `http://localhost:8000`，确认：
- 6个指标卡显示数字
- 矩阵表格渲染
- 趋势折线图显示

- [ ] **Step 4: 提交**

```bash
git add app/static/index.html
git commit -m "feat: 前端重写 - 基础结构 + 概览 Tab (指标卡/矩阵/趋势图)"
```

---

### Task 8: 前端 — 采集 Tab

**Files:**
- Modify: `app/static/index.html`

- [ ] **Step 1: 实现控制区（迁移现有：定时开关 + 手动触发 + 实时进度）**

直接迁移现有采集管理 Tab 的：
- `.schedule-panel` 定时采集组件
- `.crawl-control-bar` 控制栏
- `.crawl-live-panel` 实时进度面板

- [ ] **Step 2: 实现监控区（4指标卡 + 双图表 + 成功率进度条）**

HTML：
```html
<!-- 指标卡 -->
<div class="stat-cards" style="grid-template-columns:repeat(4,1fr)">
    <div v-for="card in monitorCards" class="stat-card" :class="card.cls">
        <div class="value">{{ card.value }}</div>
        <div class="label">{{ card.label }}</div>
    </div>
</div>
<!-- 图表行 -->
<div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px">
    <div class="card"><div id="trend-chart" style="height:200px"></div></div>
    <div class="card"><div id="platform-bar-chart" style="height:200px"></div></div>
</div>
<!-- 平台成功率 -->
<div class="card">各平台成功率进度条...</div>
```

Vue：
- `monitorSummary` reactive — 调用 `/api/crawl/monitor/summary`
- `renderTrendChart()` 和 `renderPlatformBarChart()` 使用 ECharts

- [ ] **Step 3: 实现城市失败卡片区（卡片列表 + 详情抽屉）**

HTML：
```html
<!-- 汇总条 -->
<div class="summary-bar" v-if="cityFailures.total_cities">...</div>
<!-- 城市卡片 -->
<div class="city-cards">
    <div v-for="city in cityFailures.cities" class="city-card" @click="openCityDrawer(city)">
        <!-- 城市名+风险徽标+三平台进度条+错误标签 -->
    </div>
</div>
<!-- 详情抽屉 -->
<el-drawer v-model="cityDrawerVisible" :size="360" title="">
    <!-- Tabs: 失败请求/全部请求/重试详情 -->
    <!-- 请求列表 + 重试链 -->
</el-drawer>
```

Vue：
- `cityFailures` reactive — 调用 `/api/crawl/monitor/city-failures`
- `cityRequestLog` reactive — 调用 `/api/crawl/monitor/request-log`
- `openCityDrawer(city)` 方法

- [ ] **Step 4: 迁移采集历史**

迁移现有 `.history-cards` 组件，保持原有点击展开任务详情功能。

- [ ] **Step 5: 验证整个采集 Tab**

浏览器验证：指标卡 → 图表 → 城市失败卡片 → 点击城市 → 抽屉打开 → 重试链展示。

- [ ] **Step 6: 提交**

```bash
git add app/static/index.html
git commit -m "feat: 前端 - 采集 Tab (监控指标/图表/城市失败卡片/请求日志抽屉)"
```

---

### Task 9: 前端 — 原始数据 Tab

**Files:**
- Modify: `app/static/index.html`

- [ ] **Step 1: 实现顶部汇总区（3张平台卡，A布局+B信息密度）**

HTML 结构：3个卡片并排，每个卡片3行（spec/dealer/price），每行显示：
- 数量（大字）+ 较上次变化（±N 绿/红）
- 匹配数/未匹配数 + 城市覆盖 + 均价/最低价
- mini SVG 趋势条

Vue：`rawSummary` reactive — 调用 `/api/raw/summary`

- [ ] **Step 2: 实现左侧过滤面板**

```html
<div class="filter-panel">
    <!-- 平台 chip 组 -->
    <!-- 数据类型 chip 组 -->
    <!-- 城市搜索 + chip 列表 -->
    <!-- 车系 chip 列表 -->
    <!-- 采集日期下拉 -->
    <!-- 匹配状态 -->
</div>
```

Vue：`rawFilters` reactive，`loadRawList()` 方法带所有过滤参数调用 `/api/origin/list`

- [ ] **Step 3: 实现中间表格（平台Tab + 数据类型sub-tab + 表格）**

三个平台 Tab 切换 + 三个数据类型 sub-tab，表格列根据数据类型动态切换。

- [ ] **Step 4: 实现右侧详情抽屉**

点击表格行 → 360px 抽屉，展示：基本信息/价格信息/经销商信息/匹配状态/原始JSON。
底部导航：上一条/下一条/跳转到经销商。

```html
<el-drawer v-model="rawDrawerVisible" :size="360">
    <!-- 字段组 -->
    <div class="field-group" v-for="group in rawDrawerGroups">
        <div class="field-group-title">{{ group.title }}</div>
        <div v-for="f in group.fields" class="field-row">
            <span class="field-key">{{ f.key }}</span>
            <span class="field-val">{{ f.value }}</span>
        </div>
    </div>
    <!-- JSON预览 -->
    <pre class="json-block">{{ rawDrawerItem?.response_body }}</pre>
</el-drawer>
```

- [ ] **Step 5: 验证原始数据 Tab 完整流程**

过滤面板切换 → 表格更新 → 点击行 → 抽屉展示 → 上下翻页。

- [ ] **Step 6: 提交**

```bash
git add app/static/index.html
git commit -m "feat: 前端 - 原始数据 Tab (平台汇总卡/多维过滤/表格/详情抽屉)"
```

---

### Task 10: 前端 — 经销商/车型 Tab

**Files:**
- Modify: `app/static/index.html`

- [ ] **Step 1: 实现 sub-tab 切换框架**

```html
<div class="verify-sub-tabs">
    <div class="verify-sub-tab" :class="{active: dealerSpecTab==='dealer'}" @click="dealerSpecTab='dealer'">经销商</div>
    <div class="verify-sub-tab" :class="{active: dealerSpecTab==='spec'}" @click="dealerSpecTab='spec'">车型</div>
</div>
```

- [ ] **Step 2: 迁移经销商工作台（现有代码）**

将现有「经销商管理」Tab 的工作台 v7/v8 代码（`.wb-layout` 等）整体迁入经销商 sub-tab。保持现有 API 调用和交互逻辑。

包括：
- 城市导航（pending 徽标）
- unified dealer 列表（三平台槽位）
- 合并/解绑操作
- 详情弹窗

- [ ] **Step 3: 迁移车型管理（现有代码）**

将现有「车系车型」Tab 的 `.spec-panel` 代码迁入车型 sub-tab。保持现有 API 调用和交互逻辑。

包括：
- 左侧车系列表
- 右侧车型表格
- 车系增删改操作

- [ ] **Step 4: 验证经销商和车型 sub-tab 切换正常**

- [ ] **Step 5: 提交**

```bash
git add app/static/index.html
git commit -m "feat: 前端 - 经销商/车型 Tab (迁移工作台+车型管理)"
```

---

### Task 11: 前端 — 报价 Tab

**Files:**
- Modify: `app/static/index.html`

- [ ] **Step 1: 实现筛选栏**

```html
<div class="filter-bar">
    <el-select v-model="priceFilter.city" filterable clearable placeholder="城市">
        <el-option v-for="c in cityOptions" :value="c" :label="c"/>
    </el-select>
    <el-select v-model="priceFilter.series_id" clearable placeholder="车系">
        <el-option v-for="s in seriesList" :value="s.id" :label="s.name"/>
    </el-select>
    <el-select v-model="priceFilter.source" clearable placeholder="平台">
        <el-option value="autohome" label="汽车之家"/>
        <el-option value="dongchedi" label="懂车帝"/>
        <el-option value="yiche" label="易车网"/>
    </el-select>
    <el-input v-model="priceFilter.price_min" placeholder="最低价" style="width:80px"/>
    <span>-</span>
    <el-input v-model="priceFilter.price_max" placeholder="最高价" style="width:80px"/>
    <el-button type="primary" @click="loadPrices">查询</el-button>
</div>
```

- [ ] **Step 2: 实现汇总行 + 报价表格**

汇总行：共 N 条 / 均价 / 最低价 / 最高价

表格列：城市 / 车系(彩色标签) / 车型 / 经销商 / 成交价(大字) / 指导价(灰) / 优惠幅度(红) / 来源(平台标签) / 采集日期

分页组件。

- [ ] **Step 3: 实现详情抽屉（历史走势 + 跨平台对比）**

点击行 → 360px 抽屉：
- 历史走势折线图：调用 `/api/prices/history?spec_id=&dealer_id=`，用 ECharts 按 source 分组绘制
- 三平台对比表：调用 `/api/prices/cross-platform?spec_id=&city=`
- 经销商基本信息

- [ ] **Step 4: 验证报价 Tab 完整流程**

筛选 → 表格 → 点击行 → 抽屉 → 折线图 → 三平台对比。

- [ ] **Step 5: 提交**

```bash
git add app/static/index.html
git commit -m "feat: 前端 - 报价 Tab (筛选/汇总/表格/历史走势抽屉)"
```

---

### Task 12: 清理 + 最终验证

**Files:**
- Modify: `app/static/index.html` (清理无用 CSS/代码)
- Modify: `app/routers/api.py` (清理旧端点如有必要)

- [ ] **Step 1: 清理 HTML 中不再使用的旧 Tab CSS 和 JS 代码**

删除旧「数据核对」Tab 专用样式和逻辑（如 `.risk-cards` 等只在旧Tab使用的样式）。

- [ ] **Step 2: 全流程端到端验证**

逐个 Tab 检查：
1. 概览：6卡+矩阵+趋势图
2. 采集：控制区+监控图表+城市失败卡片+抽屉+历史
3. 原始数据：汇总卡+过滤+表格+抽屉
4. 经销商/车型：两个sub-tab均正常
5. 报价：筛选+表格+抽屉

- [ ] **Step 3: 提交**

```bash
git add -A
git commit -m "chore: 清理旧代码，前端重新设计全部完成"
```
