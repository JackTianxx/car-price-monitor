"""
采集公共工具层
- CircuitBreaker: 平台级熔断器
- AdaptiveRateLimiter: 自适应限速
- safe_request: 带重试/反爬检测的请求封装
- AsyncProxyPoolTransport: 代理IP池 Transport（每IP一个连接池）
- 全局注册表: get_breaker / get_limiter / reset_all
- 平台认证常量和请求头
"""
import os
import re
import httpx
import asyncio
import random
import logging
import time as _time
import contextvars
from dataclasses import dataclass
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)

_CN_TZ = timezone(timedelta(hours=8))


def _cn_now():
    return datetime.now(_CN_TZ).replace(tzinfo=None)


def _cn_today():
    return datetime.now(_CN_TZ).date()


USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:138.0) Gecko/20100101 Firefox/138.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3 Safari/605.1.15",
]

# ========== 平台认证配置 ==========

AUTOHOME_AUTH = os.getenv("AUTOHOME_AUTH", "")
YICHE_PC_ENCRYPT_KEY = os.getenv("YICHE_SIGN_KEY", "")
YICHE_PC_CID = os.getenv("YICHE_CID", "508")   # 公开参数，保留
YICHE_AES_KEY = os.getenv("YICHE_AES_KEY", "")
DONGCHEDI_AID = os.getenv("DONGCHEDI_AID", "1839")

# 代理配置
# PROXY_URL: 直接代理地址（http://ip:port 或 http://user:pass@host:port）
# PROXY_API: 私密代理IP池API地址，返回 text 格式的 ip:port 列表
PROXY_URL = os.getenv("PROXY_URL", "")
PROXY_API = os.getenv("PROXY_API", "")

_current_proxy_ip: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_current_proxy_ip", default=None
)

_IP_PORT_RE = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d+")


def _parse_proxy_line(line: str) -> dict | None:
    """解析代理行。支持格式:
    - ip:port,user:pass,ttl_seconds  (f_auth=1 & f_et=1)
    - ip:port:user:pass               (f_auth=1, 无f_et)
    - ip:port                          (无认证)
    返回 {"url": "http://...", "expire_at": timestamp} 或 None
    """
    now = _time.time()
    parts = line.split(",")

    if len(parts) >= 3 and _IP_PORT_RE.match(parts[0].strip()):
        # 格式: ip:port,user:pass,ttl_seconds
        addr = parts[0].strip()
        auth = parts[1].strip()
        try:
            ttl = int(parts[2].strip())
        except ValueError:
            ttl = 60
        ip, port = addr.split(":", 1)
        if ":" in auth:
            user, pwd = auth.split(":", 1)
            url = f"http://{user}:{pwd}@{ip}:{port}"
        else:
            url = f"http://{ip}:{port}"
        return {"url": url, "expire_at": now + ttl - 5}  # 提前5秒过期，安全余量

    if len(parts) == 1:
        # 无逗号，尝试旧格式 ip:port:user:pass
        colons = line.split(":")
        if len(colons) == 4:
            ip, port, user, pwd = colons
            url = f"http://{user}:{pwd}@{ip}:{port}"
            return {"url": url, "expire_at": now + 55}
        elif len(colons) == 2:
            url = f"http://{line}"
            return {"url": url, "expire_at": now + 55}

    return None


@dataclass
class ProxySlot:
    """单个代理IP槽位"""
    url: str
    transport: httpx.AsyncHTTPTransport
    expire_at: float
    success_count: int = 0
    fail_count: int = 0
    consecutive_fails: int = 0
    active_requests: int = 0
    is_dead: bool = False


# ========== 代理IP池 Transport ==========

_POOL_NUM = 1  # 单IP粘性模式：一次只取1个
_POOL_FETCH_INTERVAL = 2  # 拉取间隔（秒）


class AsyncProxyPoolTransport(httpx.AsyncBaseTransport):
    """单IP粘性代理：取一个IP用到死，报错就换下一个"""

    def __init__(self, api_url: str, num: int = _POOL_NUM):
        self._api_url = api_url.replace("num=20", f"num={num}")
        self._slot: ProxySlot | None = None
        self._lock = asyncio.Lock()
        self._last_fetch = 0.0
        self._total_fetched = 0
        self._total_success = 0
        self._total_fail = 0
        self._closed = False

    async def aclose(self):
        pass

    async def shutdown(self):
        self._closed = True
        if self._slot:
            try:
                await self._slot.transport.aclose()
            except Exception:
                pass
            self._slot = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # 内部重试1次：IP死后自动拿新IP重试，不浪费上层的重试机会
        for _retry in range(2):
            slot = await self._get_or_fetch_slot()
            if slot is None:
                raise ProxyUnavailableError("代理池无可用IP")
            # 请求前就设置 proxy IP，这样失败日志也能显示正确的 IP
            _current_proxy_ip.set(mask_proxy_ip(slot.url))
            try:
                response = await slot.transport.handle_async_request(request)
                if response.status_code in (403, 429, 407):
                    slot.fail_count += 1
                    self._total_fail += 1
                    self._mark_dead(slot, "HTTP " + str(response.status_code))
                    raise httpx.ProxyError(f"Proxy blocked: HTTP {response.status_code}")
                slot.success_count += 1
                slot.consecutive_fails = 0
                self._total_success += 1
                return response
            except Exception as exc:
                # 捕获所有传输层异常（httpx.TransportError + anyio.ClosedResourceError 等）
                if isinstance(exc, httpx.HTTPStatusError):
                    raise  # HTTP 业务错误不在这里处理
                slot.consecutive_fails += 1
                slot.fail_count += 1
                self._total_fail += 1
                is_conn_broken = not isinstance(exc, httpx.TimeoutException)
                if slot.consecutive_fails >= 2 or is_conn_broken:
                    self._mark_dead(slot, type(exc).__name__)
                if _retry == 0 and slot.is_dead:
                    continue  # IP 死了，立刻用新 IP 重试一次
                raise

    async def _get_or_fetch_slot(self) -> ProxySlot | None:
        """获取当前IP，过期或死亡则拉新的"""
        now = _time.time()
        if self._slot and not self._slot.is_dead and self._slot.expire_at > now + 5:
            return self._slot
        # 需要换IP
        async with self._lock:
            # double-check
            now = _time.time()
            if self._slot and not self._slot.is_dead and self._slot.expire_at > now + 5:
                return self._slot
            await self._fetch_one()
            return self._slot

    def _mark_dead(self, slot: ProxySlot, reason: str):
        """标记IP死亡（同步，不关闭 transport——等 _fetch_one 时再关闭，避免并发请求崩溃）"""
        if not slot.is_dead:
            slot.is_dead = True
            ip = mask_proxy_ip(slot.url)
            logger.info(f"[代理] IP {ip} 失效({reason})，下次请求自动换新")

    async def _fetch_one(self):
        """从API拉取1个新IP"""
        now = _time.time()
        if now - self._last_fetch < _POOL_FETCH_INTERVAL:
            await asyncio.sleep(_POOL_FETCH_INTERVAL - (now - self._last_fetch))
        self._last_fetch = _time.time()
        # 清理旧的
        if self._slot:
            try:
                await self._slot.transport.aclose()
            except Exception:
                pass
            self._slot = None
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                resp = await c.get(self._api_url)
                text = resp.text.strip()
            first_line = text.split("\n")[0].strip()
            if not _IP_PORT_RE.match(first_line):
                logger.error(f"[代理] API返回异常: {text[:120]}")
                return
            parsed = _parse_proxy_line(first_line)
            if not parsed:
                return
            transport = httpx.AsyncHTTPTransport(proxy=parsed["url"])
            self._slot = ProxySlot(
                url=parsed["url"],
                transport=transport,
                expire_at=parsed["expire_at"],
            )
            self._total_fetched += 1
            ip = mask_proxy_ip(parsed["url"])
            ttl = int(parsed["expire_at"] - _time.time())
            logger.info(f"[代理] 新IP {ip}，TTL={ttl}s，累计拉取{self._total_fetched}")
        except Exception as e:
            logger.warning(f"[代理] 拉取失败: {e}")

    def stats(self) -> dict:
        now = _time.time()
        alive = 1 if self._slot and not self._slot.is_dead and self._slot.expire_at > now else 0
        total_s = self._total_success
        total_f = self._total_fail
        total = total_s + total_f
        current_ip = mask_proxy_ip(self._slot.url) if self._slot and not self._slot.is_dead else None
        ttl = int(self._slot.expire_at - now) if self._slot and self._slot.expire_at > now else 0
        return {
            "mode": "sticky_proxy",
            "alive": alive,
            "current_ip": current_ip,
            "ttl": ttl,
            "total_fetched": self._total_fetched,
            "total_success": total_s,
            "total_fail": total_f,
            "fail_rate": f"{total_f / total * 100:.2f}%" if total > 0 else "0%",
        }


_pool_transport: AsyncProxyPoolTransport | None = None


def get_proxy_status() -> dict:
    """获取代理池当前状态，供 API 层展示"""
    if not PROXY_API and not PROXY_URL:
        return {"mode": "direct", "status": "ok", "detail": "未配置代理，直连模式"}
    if PROXY_API and _pool_transport:
        s = _pool_transport.stats()
        s["detail"] = (
            f"粘性代理，当前IP={s.get('current_ip','无')}，TTL={s.get('ttl',0)}s，"
            f"累计拉取{s['total_fetched']}个"
        )
        s["status"] = "ok" if s["alive"] else "warning"
        return s
    if PROXY_API:
        return {"mode": "sticky_proxy", "status": "idle", "detail": "代理未初始化（等待首次采集）"}
    return {"mode": "tunnel", "status": "ok", "detail": "隧道代理模式"}


def get_pool_transport_stats() -> dict | None:
    """获取代理池 Transport 详细统计（供监控API）"""
    if _pool_transport:
        return _pool_transport.stats()
    return None


async def shutdown_pool_transport():
    """关闭代理池 Transport（应用退出时调用）"""
    global _pool_transport
    if _pool_transport:
        await _pool_transport.shutdown()
        _pool_transport = None


def create_shared_client(timeout: int = 15) -> httpx.AsyncClient:
    """创建共享 httpx client（IP池模式使用全局 Transport，隧道模式带代理，否则直连）"""
    global _pool_transport
    if PROXY_API:
        if not _pool_transport:
            _pool_transport = AsyncProxyPoolTransport(api_url=PROXY_API, num=_POOL_NUM)
        return httpx.AsyncClient(transport=_pool_transport, timeout=timeout)
    elif PROXY_URL:
        return httpx.AsyncClient(proxy=PROXY_URL, timeout=timeout)
    return httpx.AsyncClient(timeout=timeout)


AUTOHOME_HEADERS = {
    "Accept": "application/json",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Authorization": AUTOHOME_AUTH,
    "Origin": "https://www.autohome.com.cn",
    "Referer": "https://www.autohome.com.cn/",
}

DONGCHEDI_HEADERS = {
    "Referer": "https://www.dongchedi.com/",
}

YICHE_HEADERS = {
    "Referer": "https://car.yiche.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Content-Type": "application/json;charset=UTF-8",
    "x-platform": "pc",
}


# ========== 熔断器 ==========

class CircuitBreaker:
    """三态熔断器: closed → open → half_open → closed/open"""

    def __init__(self, name: str, fail_threshold: int = 10, recover_after: float = 300):
        self.name = name
        self.fail_threshold = fail_threshold
        self.recover_after = recover_after
        self.consecutive_failures = 0
        self.total_failures = 0
        self.total_success = 0
        self.total_skipped = 0
        self._tripped_at: float | None = None
        self._half_open = False

    @property
    def state(self) -> str:
        if self._half_open:
            return "half_open"
        if self.consecutive_failures >= self.fail_threshold and self._tripped_at is not None:
            if _time.monotonic() - self._tripped_at <= self.recover_after:
                return "open"
        return "closed"

    @property
    def is_open(self) -> bool:
        return self.state == "open"

    def allow_request(self) -> bool:
        """判断是否允许请求通过。half_open 时只放行一个探测请求"""
        s = self.state
        if s == "closed":
            return True
        if s == "open":
            if _time.monotonic() - self._tripped_at > self.recover_after:
                self._half_open = True
                logger.info(f"[熔断] {self.name} 进入 half-open，放行探测请求")
                return True
            return False
        # half_open: 已有探测请求在飞，后续请求仍拒绝
        return False

    def record_success(self):
        if self._half_open:
            logger.info(f"[熔断] {self.name} half-open 探测成功，恢复 closed")
        self.consecutive_failures = 0
        self.total_success += 1
        self._tripped_at = None
        self._half_open = False

    def record_failure(self):
        self.consecutive_failures += 1
        self.total_failures += 1
        if self._half_open:
            self._half_open = False
            self._tripped_at = _time.monotonic()
            logger.warning(f"[熔断] {self.name} half-open 探测失败，重新熔断 {self.recover_after}s")
        elif self.consecutive_failures >= self.fail_threshold:
            self._tripped_at = _time.monotonic()
            logger.warning(f"[熔断] {self.name} 连续失败 {self.consecutive_failures} 次，熔断 {self.recover_after}s")

    def record_skip(self):
        self.total_skipped += 1

    def stats(self) -> dict:
        return {
            "name": self.name,
            "state": self.state,
            "success": self.total_success,
            "failures": self.total_failures,
            "skipped": self.total_skipped,
            "is_open": self.is_open,
            "consecutive_failures": self.consecutive_failures,
        }


# ========== 自适应限速 ==========

class AdaptiveRateLimiter:
    def __init__(self, name: str, base_interval: float = 0.15, max_interval: float = 15.0):
        self.name = name
        self.base_interval = base_interval
        self.max_interval = max_interval
        self.current_interval = base_interval

    async def wait(self):
        jitter = random.uniform(0, self.current_interval * 0.3)
        await asyncio.sleep(self.current_interval + jitter)

    def on_rate_limited(self):
        self.current_interval = min(self.current_interval * 2, self.max_interval)
        logger.info(f"[限速] {self.name} 触发限速，间隔调整为 {self.current_interval:.1f}s")

    def on_success(self):
        if self.current_interval > self.base_interval:
            self.current_interval = max(self.current_interval * 0.9, self.base_interval)


# ========== 全局注册表 ==========

_breakers: dict[str, CircuitBreaker] = {}
_limiters: dict[str, AdaptiveRateLimiter] = {}


def get_breaker(platform: str) -> CircuitBreaker:
    if platform not in _breakers:
        _breakers[platform] = CircuitBreaker(platform, fail_threshold=30, recover_after=300)
    return _breakers[platform]


def get_limiter(platform: str) -> AdaptiveRateLimiter:
    if platform not in _limiters:
        # 有代理时降低基础间隔（每次换IP，单IP限速风险低）
        base = 0.02 if (PROXY_URL or PROXY_API) else 0.15
        _limiters[platform] = AdaptiveRateLimiter(platform, base_interval=base, max_interval=15.0)
    return _limiters[platform]


def reset_all():
    """重置所有熔断器和限速器（新任务开始时调用）"""
    _breakers.clear()
    _limiters.clear()
    if _pool_transport:
        _pool_transport._total_success = 0
        _pool_transport._total_fail = 0


# ========== 异常类 ==========

class AntiCrawlError(Exception):
    def __init__(self, status_code: int, url: str):
        self.status_code = status_code
        self.url = url
        super().__init__(f"反爬拦截: HTTP {status_code} @ {url}")


class AuthExpiredError(Exception):
    pass


class ProxyUnavailableError(Exception):
    """代理不可用异常，阻止直连"""
    pass


def _check_auth_error(platform: str, body: dict, url: str):
    if platform == "autohome":
        rc = body.get("returncode")
        if rc in (-1, 401, 403):
            raise AuthExpiredError(f"[认证失效] 汽车之家 returncode={rc} @ {url}")
    elif platform == "yiche":
        status = body.get("status")
        msg = str(body.get("message", "")).lower()
        if status == "-1" or "sign" in msg or "expired" in msg or "token" in msg:
            raise AuthExpiredError(f"[认证失效] 易车网 status={status} @ {url}")
    elif platform == "dongchedi":
        status_code = body.get("status_code")
        if status_code in (4001, 4003, 401, 403):
            raise AuthExpiredError(f"[认证失效] 懂车帝 status_code={status_code} @ {url}")


# ========== HTTP 请求封装 ==========

async def safe_request(
    client: httpx.AsyncClient, url: str, headers: dict,
    timeout: int = 15, max_retries: int = 3, follow_redirects: bool = False,
    platform: str = "",
) -> httpx.Response | None:
    """带重试、反爬检测、熔断器和自适应限速的请求封装。
    成功时在 resp 上附加 resp._proxy_ip（脱敏后的代理IP），供日志记录。
    """
    breaker = get_breaker(platform) if platform else None
    limiter = get_limiter(platform) if platform else None

    if breaker and not breaker.allow_request():
        breaker.record_skip()
        return None

    # 有代理时不再等待 rate limiter（IP轮换天然防限速）
    if limiter and not (PROXY_URL or PROXY_API):
        await limiter.wait()

    headers = {**headers, "User-Agent": random.choice(USER_AGENTS)}

    for attempt in range(max_retries):
        try:
            resp = await client.get(
                url, headers=headers, timeout=timeout,
                follow_redirects=follow_redirects,
            )
            resp._proxy_ip = _current_proxy_ip.get()

            if resp.status_code == 401:
                logger.error(f"[认证失效] HTTP 401 @ {url}")
                if breaker:
                    for _ in range(breaker.fail_threshold):
                        breaker.record_failure()
                return None

            if resp.status_code in (403, 429):
                if limiter:
                    limiter.on_rate_limited()
                wait = (2 ** attempt) + random.uniform(1, 3)
                logger.warning(f"[反爬] HTTP {resp.status_code} @ {url}，{wait:.1f}s 后重试")
                await asyncio.sleep(wait)
                continue

            if resp.status_code == 200 and platform:
                try:
                    body = resp.json()
                    _check_auth_error(platform, body, url)
                except AuthExpiredError as e:
                    logger.error(str(e))
                    if breaker:
                        for _ in range(breaker.fail_threshold):
                            breaker.record_failure()
                    return None
                except Exception:
                    pass

            if resp.status_code >= 500:
                wait = (2 ** attempt) + random.uniform(0.5, 1.5)
                await asyncio.sleep(wait)
                continue

            if breaker:
                breaker.record_success()
            if limiter:
                limiter.on_success()
            return resp

        except ProxyUnavailableError as e:
            wait = (2 ** attempt) + random.uniform(1, 3)
            logger.warning(
                f"[代理不可用] {e} @ {url}，{wait:.1f}s 后重试"
            )
            await asyncio.sleep(wait)
        except (httpx.HTTPStatusError, ValueError, KeyError) as e:
            # 业务层错误，不重试
            logger.error(f"[请求异常] {type(e).__name__}: {e} @ {url}")
            if breaker:
                breaker.record_failure()
            return None
        except Exception as e:
            # 所有网络/传输层异常统一重试（httpx.TransportError + anyio + OS 等）
            proxy_ip = _current_proxy_ip.get()
            wait = (2 ** attempt) + random.uniform(0.5, 1.5)
            logger.warning(
                f"[网络错误] {type(e).__name__} @ {url} proxy={proxy_ip}，"
                f"{wait:.1f}s 后重试"
            )
            await asyncio.sleep(wait)

    logger.error(f"[放弃] 重试 {max_retries} 次后仍失败: {url}")
    return None


def mask_proxy_ip(proxy: str) -> str | None:
    """代理IP脱敏：从代理URL提取IP并只保留前两段"""
    if not proxy:
        return None
    # 提取 host 部分：http://user:pass@1.2.3.4:port → 1.2.3.4
    host = proxy.split("@")[-1].split(":")[0].lstrip("/")
    ip_parts = host.split(".")
    return f"{ip_parts[0]}.{ip_parts[1]}.x.x" if len(ip_parts) >= 3 else host


# ========== 易车 AES 解密 ==========

def yiche_decrypt(cipher_text: str) -> str:
    """解密易车加密字段（fullName/address/telePhone）
    AES-128-ECB, key=YICHE_AES_KEY 环境变量, URL-safe Base64
    """
    if not cipher_text:
        return ""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives import padding as sym_padding
        import base64
        # URL-safe Base64 → 标准 Base64
        b64 = cipher_text.replace("-", "+").replace("_", "/")
        missing = len(b64) % 4
        if missing:
            b64 += "=" * (4 - missing)
        data = base64.b64decode(b64)
        key = YICHE_AES_KEY.encode("utf-8")
        cipher = Cipher(algorithms.AES(key), modes.ECB())
        dec = cipher.decryptor()
        padded = dec.update(data) + dec.finalize()
        unpadder = sym_padding.PKCS7(128).unpadder()
        result = unpadder.update(padded) + unpadder.finalize()
        return result.decode("utf-8")
    except Exception:
        return ""
