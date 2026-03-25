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
DONGCHEDI_AID = os.getenv("DONGCHEDI_AID", "1839")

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

# 省份ID列表（用于汽车之家整省查询）
PROVINCES = [
    (110000, "北京"), (120000, "天津"), (130000, "河北"), (140000, "山西"),
    (150000, "内蒙古"), (210000, "辽宁"), (220000, "吉林"), (230000, "黑龙江"),
    (310000, "上海"), (320000, "江苏"), (330000, "浙江"), (340000, "安徽"),
    (350000, "福建"), (360000, "江西"), (370000, "山东"), (410000, "河南"),
    (420000, "湖北"), (430000, "湖南"), (440000, "广东"), (450000, "广西"),
    (460000, "海南"), (500000, "重庆"), (510000, "四川"), (520000, "贵州"),
    (530000, "云南"), (610000, "陕西"), (620000, "甘肃"), (640000, "宁夏"),
    (650000, "新疆"),
]

CITY_PROVINCE_MAP = {
    "北京": "北京", "上海": "上海", "天津": "天津", "重庆": "重庆",
    "广州": "广东", "深圳": "广东", "东莞": "广东", "佛山": "广东",
    "成都": "四川", "杭州": "浙江", "武汉": "湖北", "南京": "江苏",
    "苏州": "江苏", "西安": "陕西", "长沙": "湖南", "沈阳": "辽宁",
    "大连": "辽宁", "青岛": "山东", "济南": "山东", "郑州": "河南",
    "宁波": "浙江", "福州": "福建", "合肥": "安徽", "昆明": "云南",
    "哈尔滨": "黑龙江", "长春": "吉林", "南宁": "广西", "太原": "山西",
    "兰州": "甘肃", "石家庄": "河北",
}


# ========== 熔断器 ==========

class CircuitBreaker:
    def __init__(self, name: str, fail_threshold: int = 10, recover_after: float = 300):
        self.name = name
        self.fail_threshold = fail_threshold
        self.recover_after = recover_after
        self.consecutive_failures = 0
        self.total_failures = 0
        self.total_success = 0
        self.total_skipped = 0
        self._tripped_at: float | None = None

    @property
    def is_open(self) -> bool:
        if self.consecutive_failures < self.fail_threshold:
            return False
        if self._tripped_at is None:
            return False
        if _time.monotonic() - self._tripped_at > self.recover_after:
            return False
        return True

    def record_success(self):
        self.consecutive_failures = 0
        self.total_success += 1
        self._tripped_at = None

    def record_failure(self):
        self.consecutive_failures += 1
        self.total_failures += 1
        if self.consecutive_failures >= self.fail_threshold and self._tripped_at is None:
            self._tripped_at = _time.monotonic()
            logger.warning(f"[熔断] {self.name} 连续失败 {self.consecutive_failures} 次，熔断 {self.recover_after}s")

    def record_skip(self):
        self.total_skipped += 1

    def stats(self) -> dict:
        return {
            "name": self.name,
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
        _breakers[platform] = CircuitBreaker(platform, fail_threshold=10, recover_after=300)
    return _breakers[platform]


def get_limiter(platform: str) -> AdaptiveRateLimiter:
    if platform not in _limiters:
        _limiters[platform] = AdaptiveRateLimiter(platform, base_interval=0.15, max_interval=15.0)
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

async def safe_request(
    client: httpx.AsyncClient, url: str, headers: dict,
    timeout: int = 15, max_retries: int = 3, follow_redirects: bool = False,
    platform: str = "",
) -> httpx.Response | None:
    """带重试、反爬检测、熔断器和自适应限速的请求封装"""
    breaker = get_breaker(platform) if platform else None
    limiter = get_limiter(platform) if platform else None

    if breaker and breaker.is_open:
        breaker.record_skip()
        return None

    if limiter:
        await limiter.wait()

    headers = {**headers, "User-Agent": random.choice(USER_AGENTS)}
    for attempt in range(max_retries):
        try:
            resp = await client.get(url, headers=headers, timeout=timeout,
                                    follow_redirects=follow_redirects)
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
        except (httpx.TimeoutException, httpx.ConnectError) as e:
            wait = (2 ** attempt) + random.uniform(0.5, 1.5)
            logger.warning(f"[网络错误] {type(e).__name__} @ {url}，{wait:.1f}s 后重试")
            await asyncio.sleep(wait)
        except Exception as e:
            logger.error(f"[请求异常] {type(e).__name__}: {e} @ {url}")
            if breaker:
                breaker.record_failure()
            return None

    logger.error(f"[放弃] 重试 {max_retries} 次后仍失败: {url}")
    if breaker:
        breaker.record_failure()
    return None
