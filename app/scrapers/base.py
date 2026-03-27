"""
采集公共工具层
- CircuitBreaker: 平台级熔断器
- AdaptiveRateLimiter: 自适应限速
- safe_request: 带重试/反爬检测的请求封装
- 全局注册表: get_breaker / get_limiter / reset_all
- 平台认证常量和请求头
"""
import os
import httpx
import asyncio
import random
import logging
import time as _time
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

AUTOHOME_AUTH = os.getenv("AUTOHOME_AUTH", "Basic Y2FyLXBjLW5leHRqc3lJNndab292Om5HM2RsNU5uUHZZRA==")
YICHE_PC_ENCRYPT_KEY = os.getenv("YICHE_SIGN_KEY", "19DDD1FBDFF065D3A4DA777D2D7A81EC")
YICHE_PC_CID = os.getenv("YICHE_CID", "508")
YICHE_AES_KEY = os.getenv("YICHE_AES_KEY", "20mk22w01y12ss1q")
DONGCHEDI_AID = os.getenv("DONGCHEDI_AID", "1839")

# 代理配置
# PROXY_URL: 直接代理地址（http://ip:port 或 http://user:pass@host:port）
# PROXY_API: 私密代理IP池API地址，返回 text 格式的 ip:port 列表
PROXY_URL = os.getenv("PROXY_URL", "")
PROXY_API = os.getenv("PROXY_API", "")

# 私密代理IP池（池内轮换 + 整批过期刷新）
_proxy_pool: list[str] = []
_proxy_index = 0
_proxy_lock = asyncio.Lock()
_proxy_last_fetch = 0.0  # 上次拉取时间戳（也是池内IP的起始时间）
_PROXY_POOL_TTL = 55  # 整批IP的存活时间（秒），超过后拉新批次（应 < IP有效期）
_PROXY_FETCH_INTERVAL = 5  # 拉取API最小间隔（防刷）


def _is_tunnel_mode() -> bool:
    """隧道模式：有 PROXY_URL 但没有 PROXY_API（固定代理地址，每请求自动换IP）"""
    return bool(PROXY_URL) and not bool(PROXY_API)


def create_shared_client(timeout: int = 15) -> httpx.AsyncClient:
    """创建共享 httpx client（隧道模式带代理，否则不带）"""
    proxy = PROXY_URL if _is_tunnel_mode() else None
    return httpx.AsyncClient(proxy=proxy, timeout=timeout)


def _parse_proxy_line(line: str) -> str:
    """解析代理行：支持 ip:port 和 ip:port:user:pass 两种格式"""
    parts = line.split(":")
    if len(parts) == 4:
        ip, port, user, pwd = parts
        return f"http://{user}:{pwd}@{ip}:{port}"
    return f"http://{line}"


async def _fetch_proxy_pool():
    """从代理API拉取IP列表，填充池"""
    global _proxy_pool, _proxy_index, _proxy_last_fetch
    if not PROXY_API:
        return
    now = _time.time()
    if now - _proxy_last_fetch < _PROXY_FETCH_INTERVAL and _proxy_pool:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            resp = await c.get(PROXY_API)
            lines = [l.strip() for l in resp.text.strip().split("\n") if l.strip()]
            if lines and ":" in lines[0]:
                pool = [_parse_proxy_line(l) for l in lines]
                random.shuffle(pool)  # 打散，避免多实例取到相同顺序
                _proxy_pool = pool
                _proxy_index = 0
                _proxy_last_fetch = now
                logger.info(f"[代理池] 拉取 {len(_proxy_pool)} 个IP")
    except Exception as e:
        logger.warning(f"[代理池] 拉取失败: {e}")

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


# ========== 异常类 ==========

class AntiCrawlError(Exception):
    def __init__(self, status_code: int, url: str):
        self.status_code = status_code
        self.url = url
        super().__init__(f"反爬拦截: HTTP {status_code} @ {url}")


class AuthExpiredError(Exception):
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

async def _get_proxy() -> str | None:
    """获取代理地址：池内20个IP轮流用(round-robin)，整批过期后拉新批次"""
    global _proxy_index, _proxy_last_fetch
    if PROXY_API:
        async with _proxy_lock:
            now = _time.time()
            # 整批IP过期（超过TTL）或池空 → 拉新批次
            pool_expired = _proxy_pool and (now - _proxy_last_fetch > _PROXY_POOL_TTL)
            if not _proxy_pool or pool_expired:
                _proxy_last_fetch = 0
                await _fetch_proxy_pool()
            if _proxy_pool:
                # round-robin：在池内循环取，不消耗新IP
                proxy = _proxy_pool[_proxy_index % len(_proxy_pool)]
                _proxy_index = (_proxy_index + 1) % len(_proxy_pool)
                return proxy
    return PROXY_URL or None


async def _rotate_proxy():
    """强制移除当前出问题的IP（被封/超时时调用）"""
    global _proxy_index, _proxy_last_fetch
    async with _proxy_lock:
        if _proxy_pool and len(_proxy_pool) > 1:
            # 移除刚用过的那个IP（index已+1，所以是前一个）
            bad_idx = (_proxy_index - 1) % len(_proxy_pool)
            _proxy_pool.pop(bad_idx)
            if _proxy_index > bad_idx:
                _proxy_index -= 1
            _proxy_index = _proxy_index % len(_proxy_pool) if _proxy_pool else 0
            logger.debug(f"[代理池] 移除失效IP，剩余 {len(_proxy_pool)} 个")
        elif _proxy_pool:
            # 只剩1个IP也坏了，强制拉新
            _proxy_last_fetch = 0
            await _fetch_proxy_pool()


async def safe_request(
    client: httpx.AsyncClient, url: str, headers: dict,
    timeout: int = 15, max_retries: int = 3, follow_redirects: bool = False,
    platform: str = "",
) -> httpx.Response | None:
    """带重试、反爬检测、熔断器和自适应限速的请求封装"""
    breaker = get_breaker(platform) if platform else None
    limiter = get_limiter(platform) if platform else None

    if breaker and not breaker.allow_request():
        breaker.record_skip()
        return None

    # 有代理时不再等待 rate limiter（IP轮换天然防限速）
    if limiter and not (PROXY_URL or PROXY_API):
        await limiter.wait()

    headers = {**headers, "User-Agent": random.choice(USER_AGENTS)}
    _last_was_anticrawl = False  # 追踪最后一次失败是否为反爬
    for attempt in range(max_retries):
        try:
            proxy = await _get_proxy()
            if proxy and not _is_tunnel_mode():
                # IP池模式：每次请求新建 client 以获取不同IP
                async with httpx.AsyncClient(proxy=proxy) as proxy_client:
                    resp = await proxy_client.get(url, headers=headers, timeout=timeout,
                                                   follow_redirects=follow_redirects)
            else:
                # 隧道模式或无代理：复用调用方传入的 client
                resp = await client.get(url, headers=headers, timeout=timeout,
                                        follow_redirects=follow_redirects)
            if resp.status_code == 407:
                # 代理认证失败，强制换IP重试
                logger.warning(f"[代理407] 认证失败，换IP重试 attempt={attempt}")
                await _rotate_proxy()
                continue
            if resp.status_code == 401:
                logger.error(f"[认证失效] HTTP 401 @ {url}")
                if breaker:
                    for _ in range(breaker.fail_threshold):
                        breaker.record_failure()
                return None
            if resp.status_code in (403, 429):
                _last_was_anticrawl = True
                if limiter:
                    limiter.on_rate_limited()
                await _rotate_proxy()  # 被封，强制换IP
                wait = (2 ** attempt) + random.uniform(1, 3)
                logger.warning(f"[反爬] HTTP {resp.status_code} @ {url}，换IP+{wait:.1f}s 后重试")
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
        except (httpx.TimeoutException, httpx.ConnectError) as e:
            await _rotate_proxy()  # 连接失败，可能IP已过期，换一个
            wait = (2 ** attempt) + random.uniform(0.5, 1.5)
            logger.warning(f"[网络错误] {type(e).__name__} @ {url}，换IP+{wait:.1f}s 后重试")
            await asyncio.sleep(wait)
            _last_was_anticrawl = False
            # timeout/连接错误不触发熔断（只是网络抖动，不代表被封）
        except Exception as e:
            logger.error(f"[请求异常] {type(e).__name__}: {e} @ {url}")
            if breaker:
                breaker.record_failure()
            return None

    logger.error(f"[放弃] 重试 {max_retries} 次后仍失败: {url}")
    if breaker and _last_was_anticrawl:
        breaker.record_failure()
    return None


def mask_proxy_ip(proxy: str) -> str | None:
    """代理IP脱敏：只保留前两段"""
    if not proxy:
        return None
    parts = proxy.split(":")
    ip_parts = parts[0].split(".")
    return f"{ip_parts[0]}.{ip_parts[1]}.x.x" if len(ip_parts) >= 3 else parts[0]


# ========== 易车 AES 解密 ==========

def yiche_decrypt(cipher_text: str) -> str:
    """解密易车加密字段（fullName/address/telePhone）
    AES-128-ECB, key=20mk22w01y12ss1q, URL-safe Base64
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
