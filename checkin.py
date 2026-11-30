import requests
import json
import os
import logging
import re
from enum import Enum
from typing import Dict, List, Optional, Tuple, Union
from dataclasses import dataclass, asdict
from pypushdeer import PushDeer
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from logging_config import init_logger


class CheckinStatus(Enum):
    """签到状态"""

    SUCCESS = 0
    REPEAT = 1
    FAILURE = -2


class ExchangePlan(Enum):
    """兑换计划"""

    PLAN100 = "plan100"
    PLAN200 = "plan200"
    PLAN500 = "plan500"


class APIEndpoint(Enum):
    """API端点"""

    CHECKIN = "/api/user/checkin"
    STATUS = "/api/user/status"
    POINTS = "/api/user/points"
    EXCHANGE = "/api/user/exchange"


class LogEmoji:
    """日志 Emoji 常量"""

    SUCCESS = "✅"
    FAIL = "❌"
    REPEAT = "🔄"
    PENDING = "⏳"
    CHECKIN = "🎫"
    STATUS = "📊"
    POINTS = "💰"
    EXCHANGE = "🎁"
    START = "🚀"
    END = "🏁"
    COOKIE = "🍪"
    DOMAIN = "🌐"
    WARNING = "⚠️ "
    ERROR = "🔴"
    INFO = "ℹ️ "


def log_method(func):
    """日志装饰器"""

    def wrapper(self, *args, **kwargs):
        method_name = func.__name__
        emoji_map = {
            "checkin": LogEmoji.CHECKIN,
            "get_status": LogEmoji.STATUS,
            "get_points": LogEmoji.POINTS,
            "exchange": LogEmoji.EXCHANGE,
        }
        emoji = emoji_map.get(method_name, LogEmoji.INFO)
        try:
            result = func(self, *args, **kwargs)
            return result
        except Exception as e:
            logger.error(f"{LogEmoji.COOKIE}[{self.cookie_index}] {LogEmoji.DOMAIN}[{self.domain}] {LogEmoji.ERROR} {method_name} 执行失败: {e}")

            DEFAULT_ERRORS = {
                "checkin": {"status": "签到失败", "points": "0", "message": ""},
                "get_status": ("None 天", None),
                "get_points": ("None 积分", 0),
                "exchange": "",
            }

            if method_name in DEFAULT_ERRORS:
                error_template = DEFAULT_ERRORS[method_name]
                if isinstance(error_template, dict):
                    error_result = error_template.copy()
                    error_result["message"] = f"执行失败: {e}"
                    return error_result
                return error_template
            raise

    return wrapper


def normalize_cookie(raw: str) -> str:
    """接受单行 Cookie 或单账号 Cookie-Editor 数组，不在异常中包含原值。"""
    text = raw.strip()
    if text.startswith("["):
        try:
            entries = json.loads(text)
            if not isinstance(entries, list) or not entries:
                raise ValueError
            parts = []
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError
                name, value = entry.get("name"), entry.get("value")
                if not isinstance(name, str) or not isinstance(value, str):
                    raise ValueError
                if ";" in value:
                    raise ValueError
                parts.append(f"{name}={value}")
            text = "; ".join(parts)
        except (ValueError, TypeError):
            raise ValueError("Cookie JSON 格式无效，请复制成功请求的完整 Cookie 值。") from None
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if any(ord(char) < 32 or ord(char) > 126 for char in text):
        raise ValueError("Cookie 必须为单行 ASCII 请求头值。")
    parts = [part.strip() for part in text.split(";") if part.strip()]
    names = set()
    for part in parts:
        name, separator, value = part.partition("=")
        if not separator or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z:-]+", name) or name in names:
            raise ValueError("Cookie 格式无效或字段重复，请复制单个登录域名的完整请求头值。")
        names.add(name)
    if not parts:
        raise ValueError("Cookie 为空。")
    return "; ".join(parts)


class Config:
    """应用配置"""

    ENV_PUSH_KEY = "PUSHDEER_SENDKEY"
    ENV_COOKIES = "GLADOS_COOKIES"
    ENV_EXCHANGE_PLAN = "GLADOS_EXCHANGE_PLAN"
    ENV_VERBOSE = "GLADOS_VERBOSE"
    ENV_DOMAIN = "GLADOS_DOMAIN"
    ENV_USER_AGENT = "GLADOS_USER_AGENT"
    ENV_DIAGNOSE_ONLY = "GLADOS_DIAGNOSE_ONLY"

    """默认兑换计划（none 表示不自动兑换）"""
    DEFAULT_EXCHANGE_PLAN = "none"

    """默认是否输出详细响应"""
    DEFAULT_VERBOSE = False

    """默认域名"""
    DOMAINS = ["glados.network"]
    ALLOWED_DOMAINS = {"glados.network", "glados.cloud", "railgun.info"}

    """兑换计划列表"""
    EXCHANGE_PLANS = {
        ExchangePlan.PLAN100.value: 100,
        ExchangePlan.PLAN200.value: 200,
        ExchangePlan.PLAN500.value: 500,
    }

    def __init__(self):
        self.push_key: str = ""
        self.cookies_list: List[str] = []
        self.exchange_plan: str = self.DEFAULT_EXCHANGE_PLAN
        self.verbose: bool = self.DEFAULT_VERBOSE
        self.user_agent: str = ""
        self.diagnose_only = False
        self._load_config()

    def _load_config(self) -> None:
        """加载配置"""
        domain = os.environ.get(self.ENV_DOMAIN, "").strip().lower() or self.DOMAINS[0]
        if domain not in self.ALLOWED_DOMAINS:
            raise ValueError("GLADOS_DOMAIN 必须是支持的主机名：glados.network / glados.cloud / railgun.info。")
        self.DOMAINS = [domain]
        self.user_agent = os.environ.get(self.ENV_USER_AGENT, "").strip()
        self.diagnose_only = os.environ.get(self.ENV_DIAGNOSE_ONLY, "").strip().lower() in ("true", "1", "yes")
        if any(ord(char) < 32 or ord(char) > 126 for char in self.user_agent):
            raise ValueError("GLADOS_USER_AGENT 必须为单行 ASCII 请求头值。")
        logger.info(f"登录域名: {domain}；浏览器 UA: {'已配置' if self.user_agent else '默认'}")
        push_key_env: Optional[str] = os.environ.get(self.ENV_PUSH_KEY)
        raw_cookies_env: Optional[str] = os.environ.get(self.ENV_COOKIES)
        exchange_plan_env: Optional[str] = os.environ.get(self.ENV_EXCHANGE_PLAN)
        verbose_env: Optional[str] = os.environ.get(self.ENV_VERBOSE)

        if not push_key_env:
            logger.warning(f"{LogEmoji.WARNING} 环境变量 '{self.ENV_PUSH_KEY}' 未设置。")
            self.push_key = ""
        else:
            self.push_key = push_key_env

        if not raw_cookies_env:
            logger.warning(f"{LogEmoji.WARNING} 环境变量 '{self.ENV_COOKIES}' 未设置。")
            self.cookies_list = []
        else:
            # JSON 是单账号数组，值中的 & 不应被当作多账号分隔符。
            cookie_inputs = ([raw_cookies_env] if raw_cookies_env.lstrip().startswith("[")
                             else raw_cookies_env.split("&"))
            self.cookies_list = [normalize_cookie(cookie) for cookie in cookie_inputs if cookie.strip()]
            if not self.cookies_list:
                raise ValueError(f"环境变量 '{self.ENV_COOKIES}' 已设置，但未包含任何有效的 Cookie。")

        if not exchange_plan_env:
            logger.warning(f"{LogEmoji.WARNING} 环境变量 '{self.ENV_EXCHANGE_PLAN}' 未设置，将使用默认设置（不自动兑换）。")
            self.exchange_plan = self.DEFAULT_EXCHANGE_PLAN
        else:
            if exchange_plan_env in self.EXCHANGE_PLANS:
                self.exchange_plan = exchange_plan_env
                logger.info(f"{LogEmoji.SUCCESS} 使用指定的兑换计划: {self.exchange_plan}")
            else:
                logger.warning(f"{LogEmoji.WARNING} 环境变量 '{self.ENV_EXCHANGE_PLAN}' 的值 '{exchange_plan_env}' 无效，将跳过自动兑换。")
                self.exchange_plan = self.DEFAULT_EXCHANGE_PLAN

        logger.info(f"{LogEmoji.INFO} 共加载了 {len(self.cookies_list)} 个 Cookie 用于签到。")
        logger.info(f"{LogEmoji.INFO} 当前 {self.ENV_PUSH_KEY} {'已设置' if push_key_env else '未设置'}。")
        logger.info(f"{LogEmoji.INFO} 当前 {self.ENV_EXCHANGE_PLAN}: {self.exchange_plan}。")

        if verbose_env is not None:
            verbose_env_lower = verbose_env.lower()
            if verbose_env_lower in ["true", "1", "yes", "y"]:
                self.verbose = True
            elif verbose_env_lower in ["false", "0", "no", "n"]:
                self.verbose = False
            else:
                logger.warning(f"{LogEmoji.WARNING} 环境变量 '{self.ENV_VERBOSE}' 的值 '{verbose_env}' 无效，将使用默认值 {self.DEFAULT_VERBOSE}。")

        logger.info(f"{LogEmoji.INFO} 当前 {self.ENV_VERBOSE}: {self.verbose}。")


# 各平台合法 User-Agent（版本号无关，仅平台 token 关键）
PLATFORM_UA = {
    "Windows": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "macOS": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Linux": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "iPhone": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1",
    "Android": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
}


class API:
    """API 调用"""

    CHECKIN_URL = APIEndpoint.CHECKIN.value
    STATUS_URL = APIEndpoint.STATUS.value
    POINTS_URL = APIEndpoint.POINTS.value
    EXCHANGE_URL = APIEndpoint.EXCHANGE.value

    def __init__(self, domain: str, cookie_index: int = 0, verbose: bool = False, user_agent: str = ""):
        self.domain: str = domain
        self.cookie_index: int = cookie_index
        self.verbose: bool = verbose
        self.user_agent = user_agent
        self.auth_rejected = False
        self.headers: Dict[str, str] = self._get_headers()
        self._device_ua_cache: Dict[str, str] = {}
        self.session = requests.Session()
        # 网络抖动时自动重试（指数退避），避免误报失败
        retry_strategy = Retry(
            total=3,
            backoff_factor=1.0,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET", "POST"),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def __del__(self):
        """关闭 session"""
        self.close()

    def close(self) -> None:
        """关闭 session"""
        if hasattr(self, "session"):
            try:
                self.session.close()
            except Exception as e:
                logger.error(f"{LogEmoji.ERROR} 关闭 session 时发生错误: {e}")

    def __enter__(self):
        """进入上下文管理器"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """退出上下文管理器"""
        self.close()
        return False

    def _get_headers(self, user_agent: Optional[str] = None) -> Dict[str, str]:
        """每次按实际 UA 构建请求头，避免设备重试携带上次平台的 Client Hints。"""
        ua = user_agent or self.user_agent or PLATFORM_UA["Windows"]
        headers = {
            "origin": f"https://{self.domain}",
            "referer": f"https://{self.domain}/console/checkin",
            "user-agent": ua,
        }
        chromium = re.search(r"(?:Chrome|Chromium)/(\d+)", ua)
        if chromium:
            for token, platform in (("Android", "Android"), ("Windows", "Windows"),
                                    ("Macintosh", "macOS"), ("Linux", "Linux")):
                if token in ua:
                    headers["sec-ch-ua-platform"] = f'"{platform}"'
                    break
            headers["sec-ch-ua"] = f'"Chromium";v="{chromium.group(1)}"'
            headers["sec-ch-ua-mobile"] = "?1" if "Mobile" in ua else "?0"
        return headers

    def _log(self, level: str, emoji: str, message: str, force: bool = False) -> None:
        """统一日志输出方法"""

        log_message = f"{LogEmoji.COOKIE}[{self.cookie_index}] {LogEmoji.DOMAIN}[{self.domain}] {emoji} {message}"

        if force or self.verbose:
            if level == "info":
                logger.info(log_message)
            elif level == "warning":
                logger.warning(log_message)
            elif level == "error":
                logger.error(log_message)

    def _get_full_url(self, path: str) -> str:
        """获取完整 URL"""
        return f"https://{self.domain}{path}"

    def _make_request(self, url: str, method: str, data: Optional[Dict] = None, cookies: str = "", user_agent: Optional[str] = None) -> Optional[requests.Response]:
        """发送 HTTP 请求"""
        session_headers = self._get_headers(user_agent)
        session_headers["cookie"] = cookies

        try:
            if method.upper() == "POST":
                # 新版签到使用 JSON；兑换接口仍需表单。
                payload = {"json": data} if url == self._get_full_url(self.CHECKIN_URL) else {"data": data}
                response = self.session.post(url, headers=session_headers, timeout=(60, 120),
                                             allow_redirects=False, **payload)
            elif method.upper() == "GET":
                response = self.session.get(url, headers=session_headers, timeout=(60, 120), allow_redirects=False)
            else:
                self._log("error", LogEmoji.ERROR, f"不支持的 HTTP 方法: {method}", force=True)
                return None

            if response.status_code in (401, 403):
                self.auth_rejected = True
            if not 200 <= response.status_code < 300:
                self._log("warning", LogEmoji.WARNING, f"向 {url} 发起的请求失败，状态码 {response.status_code}。", force=True)
                return None
            return response
        except requests.exceptions.RequestException as e:
            self._log("error", LogEmoji.ERROR, f"向 {url} 发起请求时发生网络错误: {type(e).__name__}", force=True)
            return None

    def _get_checkin_data(self) -> Dict[str, str]:
        """获取签到数据"""
        return {"token": self.domain}

    @log_method
    def checkin(self, cookies: str) -> Dict[str, Union[str, CheckinStatus]]:
        """执行签到，含设备平台自适应重试"""
        url = self._get_full_url(self.CHECKIN_URL)
        checkin_data = self._get_checkin_data()

        # 起始 UA 优先复用已学得的设备 UA，否则用会话默认 UA
        start_ua = self._device_ua_cache.get("_last") or self.headers.get("user-agent")

        raw = self._checkin_attempt(url, checkin_data, cookies, start_ua)

        # 设备不匹配(code 4)时按服务端 loginDevice 切换 UA 重试一次
        if raw is not None and raw.get("code") == 4 and raw.get("reason") == "device-mismatch":
            login_device = raw.get("loginDevice")
            recover_ua = self._device_ua_cache.get(login_device) or PLATFORM_UA.get(login_device)
            if not self.user_agent and recover_ua and recover_ua != start_ua:
                self._log("warning", LogEmoji.WARNING, f"设备平台不匹配 (loginDevice={login_device})，切换 UA 重试", force=True)
                raw = self._checkin_attempt(url, checkin_data, cookies, recover_ua)

        return self._parse_checkin(raw)

    def _checkin_attempt(self, url: str, data: Dict, cookies: str, user_agent: str) -> Optional[Dict]:
        """发起一次签到请求并返回解析后的响应体（失败返回 None）"""
        response = self._make_request(url, "POST", data, cookies, user_agent=user_agent)
        if not response:
            return None
        try:
            raw = response.json()
        except ValueError:
            self._log("error", LogEmoji.ERROR, "签到响应解析失败", force=True)
            return None

        if not isinstance(raw, dict):
            self._log("error", LogEmoji.ERROR, "签到响应格式无效", force=True)
            return None

        code = raw.get("code")
        if isinstance(code, str) and code.strip() in ("-2", "0", "1", "4", "5"):
            raw["code"] = int(code.strip())

        # 缓存学得的设备 UA，供本次运行后续请求复用
        if raw.get("code") == 4 and raw.get("reason") == "device-mismatch":
            login_device = raw.get("loginDevice")
            if login_device in PLATFORM_UA:
                self._device_ua_cache[login_device] = PLATFORM_UA[login_device]
        elif raw.get("code") in (CheckinStatus.SUCCESS.value, CheckinStatus.REPEAT.value):
            self._device_ua_cache["_last"] = user_agent

        return raw

    def _parse_checkin(self, raw: Optional[Dict]) -> Dict[str, Union[str, CheckinStatus]]:
        """解析签到响应为结果字典"""
        result: Dict[str, Union[str, CheckinStatus]] = {
            "status": "签到失败",
            "points": "0",
            "message": "",
            "code": CheckinStatus.FAILURE,
        }

        if not raw:
            result["message"] = "网络请求失败"
            return result

        code = raw.get("code")
        message = str(raw.get("message", "无消息字段"))
        message_lower = message.lower()
        points = str(raw.get("points", 0))

        if code == -2 or raw.get("reason") == "device-mismatch":
            self.auth_rejected = True
        failure_reason = None
        if "please checkin via" in message_lower:
            failure_reason = "签到域名不符：请从实际登录域名签到"
        elif code == 5 or "cloudflare verification failed" in message_lower:
            failure_reason = "Cloudflare 验证失败：请在网页完成验证后签到"
        if failure_reason:
            result["status"] = failure_reason
            result["message"] = failure_reason
            self._log("warning", LogEmoji.WARNING, failure_reason, force=True)
            return result

        valid_code = type(code) is int and not self.auth_rejected
        repeated = raw.get("repeated")
        already_checked_in = repeated is True or (repeated is None and raw.get("checkedIn") is True)
        if valid_code and code == CheckinStatus.SUCCESS.value and not already_checked_in:
            self._log("info", LogEmoji.SUCCESS, f"{{ code : {code}, points : {points}, message : {message} }}")
            result["code"] = CheckinStatus.SUCCESS
            result["status"] = "签到成功"
            result["points"] = points
            result["message"] = message
        elif valid_code and (code == CheckinStatus.REPEAT.value
                             or (code == CheckinStatus.SUCCESS.value and already_checked_in)):
            self._log("info", LogEmoji.REPEAT, f"{{ code : {code}, message : {message} }}", force=True)
            result["code"] = CheckinStatus.REPEAT
            result["status"] = "重复签到"
            result["points"] = "0"
            result["message"] = message
        else:
            self._log("info", LogEmoji.FAIL, f"{{ code : {code}, message : {message} }}", force=True)
            result["code"] = CheckinStatus.FAILURE
            result["status"] = "签到失败"
            result["points"] = "0"
            result["message"] = message
            if code == -2:
                self._log("warning", LogEmoji.WARNING,
                          "鉴权被拒绝：核对登录域名、完整会话及签名和同一浏览器的 GLADOS_USER_AGENT；不会重试鉴权失败。",
                          force=True)

        return result

    @log_method
    def get_status(self, cookies: str) -> Tuple[str, Optional[int]]:
        """获取状态"""

        url = self._get_full_url(self.STATUS_URL)
        response = self._make_request(url, "GET", cookies=cookies)

        if response:
            data = response.json()
            if not isinstance(data, dict):
                return "None 天", None
            if data.get("code") == -2:
                self.auth_rejected = True
            code = data.get("code")
            left_days = data.get("data", {}).get("leftDays", None)

            if left_days is not None:
                left_days_int = int(float(left_days))
                self._log("info", LogEmoji.SUCCESS, f"{{ code : {code}, leftDays : {left_days_int} 天}}")
                return f"{left_days_int} 天", code
            else:
                self._log("info", LogEmoji.FAIL, f"{{ code : {code}, leftDays : {left_days} 天}}", force=True)
                return "None 天", code
        else:
            self._log("warning", LogEmoji.WARNING, "获取状态失败", force=True)
            return "None 天", None

    @log_method
    def get_points(self, cookies: str) -> Tuple[str, int]:
        """获取积分"""
        url = self._get_full_url(self.POINTS_URL)
        response = self._make_request(url, "GET", cookies=cookies)

        if response:
            data = response.json()
            if data.get("code") == -2:
                self.auth_rejected = True
            code = data.get("code", -2)
            points = data.get("points", None)

            if points is not None:
                points_int = int(float(points))
                self._log("info", LogEmoji.SUCCESS, f"{{ code : {code}, points : {points_int} 积分}}")
                points_str = f"{points_int} 积分"
                points_num = points_int
                return points_str, points_num
            else:
                self._log("info", LogEmoji.FAIL, f"{{ code : {code}, points : {points} 积分}}", force=True)
                return "None 积分", 0
        else:
            self._log("warning", LogEmoji.WARNING, "获取积分失败", force=True)
            return "None 积分", 0

    @log_method
    def exchange(self, cookies: str, plan: str, required_points: int) -> str:
        """执行兑换"""
        url = self._get_full_url(self.EXCHANGE_URL)
        response = self._make_request(url, "POST", {"planType": plan}, cookies)

        if response:
            data = response.json()
            code = data.get("code", -2)
            message = data.get("message", "未知错误")

            if code == 0:
                self._log("info", LogEmoji.SUCCESS, f"{{ code : {code}, message : {message} }}")
                return f"兑换成功: {plan}"
            else:
                self._log("info", LogEmoji.FAIL, f"{{ code : {code}, message : {message} }}", force=True)
                return f"兑换失败: {message}"
        else:
            self._log("warning", LogEmoji.WARNING, "兑换失败", force=True)
            return "兑换失败"


@dataclass()
class CheckinResult:
    """签到结果"""

    cookie_index: int
    domain: str
    status: str = "签到失败"
    points: str = "0"
    days: str = "None"
    points_total: str = "None"
    exchange: str = "未兑换"
    code: CheckinStatus = CheckinStatus.FAILURE  # 0: 成功, 1: 重复, -2: 失败

    def to_dict(self) -> Dict[str, Union[str, CheckinStatus]]:
        result_dict = asdict(self)
        return result_dict


class PushService:
    """推送服务"""

    def __init__(self, config: Config):
        self.config = config

    def send(self, title: str, content: str) -> bool:
        """发送推送"""
        if not self.config.push_key:
            logger.info(f"{LogEmoji.WARNING} 未设置推送密钥，跳过推送通知。")
            return False

        try:
            pushdeer = PushDeer(pushkey=self.config.push_key)
            pushdeer.send_text(title, desp=content)
            logger.info(f"{LogEmoji.SUCCESS} 推送通知发送成功。")
            return True
        except Exception as e:
            logger.error(f"{LogEmoji.ERROR} 发送推送通知失败: {e}")
            return False


class Checker:
    """签到"""

    def __init__(self, config: Config):
        self.config = config
        self.results = []

    def _log(self, cookie_idx: int, domain: str, emoji: str, message: str, force: bool = False) -> None:
        """统一日志输出方法"""

        if self.config.verbose or force:
            logger.info(f"{LogEmoji.COOKIE}[{cookie_idx}] {LogEmoji.DOMAIN}[{domain}] {emoji} {message}")

    def checkin_all(self):
        """执行所有签到任务"""
        cookie_count = len(self.config.cookies_list)
        domain_count = len(self.config.DOMAINS)
        total_tasks = cookie_count * domain_count
        task_idx = 0

        logger.info(f"{LogEmoji.INFO} 共 {cookie_count} 个 Cookie, {domain_count} 个域名, 共 {total_tasks} 个任务")

        for cookie_idx, cookie in enumerate(self.config.cookies_list, 1):
            logger.info(f"{LogEmoji.START} ========== 开始处理 Cookie {cookie_idx} ==========")

            for domain in self.config.DOMAINS:
                task_idx += 1
                logger.info(f"{LogEmoji.INFO} ----- 任务 {task_idx}/{total_tasks}: {LogEmoji.COOKIE}[{cookie_idx}] on {LogEmoji.DOMAIN}[{domain}] -----")

                result = self._checkin_on_domain(cookie, cookie_idx, domain)
                self.results.append(result)

                result_message = f"结果: {result.status}"
                if result.code == CheckinStatus.SUCCESS:
                    if self.config.verbose:
                        result_message = f"结果: {result.status}, 获得 {result.points} 积分, 剩余 {result.days}, 总 {result.points_total}, {result.exchange}"
                    self._log(cookie_idx, domain, LogEmoji.SUCCESS, result_message, force=True)
                else:
                    self._log(cookie_idx, domain, LogEmoji.WARNING, result_message, force=True)

    def _checkin_on_domain(self, cookie: str, cookie_idx: int, domain: str) -> CheckinResult:
        result = CheckinResult(cookie_idx, domain)

        with API(domain, cookie_idx, verbose=self.config.verbose, user_agent=self.config.user_agent) as api:
            # 1. 获取状态
            self._log(cookie_idx, domain, LogEmoji.STATUS, "查询剩余天数")
            days_str, status_code = api.get_status(cookie)
            result.days = days_str
            if api.auth_rejected:
                result.status = "鉴权失败：更新 GLADOS_COOKIES 并核对登录域名和 GLADOS_USER_AGENT"
                result.exchange = "鉴权失败，跳过后续请求"
                return result

            # 2. 签到
            self._log(cookie_idx, domain, LogEmoji.CHECKIN, "执行签到")
            checkin_result = api.checkin(cookie)
            result.status = checkin_result["status"]
            result.code = checkin_result.get("code", CheckinStatus.FAILURE)
            if api.auth_rejected:
                result.status = "鉴权失败：更新 GLADOS_COOKIES 并核对登录域名和 GLADOS_USER_AGENT"
                result.exchange = "鉴权失败，跳过后续请求"
                return result

            # 3. 获取积分
            self._log(cookie_idx, domain, LogEmoji.POINTS, "查询总积分")
            points_str, points_num = api.get_points(cookie)
            result.points_total = points_str
            if api.auth_rejected:
                result.code = CheckinStatus.FAILURE
                result.status = "签到已完成，但积分查询鉴权失败；请更新登录凭据"
                result.exchange = "鉴权失败，跳过兑换"
                return result

            # 4. 执行兑换（未配置有效兑换计划时跳过）
            if (result.code in (CheckinStatus.SUCCESS, CheckinStatus.REPEAT)
                    and not api.auth_rejected
                    and self.config.exchange_plan in self.config.EXCHANGE_PLANS):
                required_points = self.config.EXCHANGE_PLANS[self.config.exchange_plan]
                self._log(
                    cookie_idx,
                    domain,
                    LogEmoji.EXCHANGE,
                    f"开始兑换 {self.config.exchange_plan} (需要 {required_points} 积分)",
                )
                result.exchange = api.exchange(cookie, self.config.exchange_plan, required_points)
            else:
                result.exchange = "未配置兑换计划或签到/鉴权失败，跳过自动兑换"
                self._log(cookie_idx, domain, LogEmoji.INFO, result.exchange, force=True)

        return result

    def get_results(self) -> List[Dict[str, str]]:
        """获取所有结果"""
        return [result.to_dict() for result in self.results]

    def format_results(self) -> Tuple[str, str, str]:
        """格式化结果"""
        results = self.get_results()

        success_count = sum(1 for r in results if r["code"] == CheckinStatus.SUCCESS)
        repeat_count = sum(1 for r in results if r["code"] == CheckinStatus.REPEAT)
        fail_count = sum(1 for r in results if r["code"] == CheckinStatus.FAILURE)

        title = f"GLaDOS 签到, 成功{success_count}, 失败{fail_count}, 重复{repeat_count}"

        send_content_lines = []
        log_content_lines = []
        for i, res in enumerate(results, 1):
            line = f"#{i} P:{res['points']} 剩余:{res['days']} 总积分:{res['points_total']} | {res['status']} | {res['exchange']}"
            send_content_lines.append(line)

            if self.config.verbose:
                log_line = line
            else:
                log_line = f"#{i} {res['status']}"
            log_content_lines.append(log_line)

        content = "\n".join(send_content_lines)
        log_content = "\n".join(log_content_lines)
        return title, content, log_content


def diagnose_auth(config: Config) -> int:
    """只请求状态接口；不签到、兑换、推送或输出响应内容。"""
    if not config.cookies_list:
        logger.error("只读验证失败：未配置 GLADOS_COOKIES。")
        return 1
    all_valid = True
    for index, cookie in enumerate(config.cookies_list, 1):
        for domain in config.DOMAINS:
            with API(domain, index, user_agent=config.user_agent) as api:
                response = api._make_request(api._get_full_url(api.STATUS_URL), "GET", cookies=cookie)
                payload = None
                if response is not None:
                    try:
                        payload = response.json()
                    except ValueError:
                        pass
                code = payload.get("code") if isinstance(payload, dict) else None
                if type(code) is int and code == 0:
                    logger.info(f"Cookie [{index}] [{domain}] 状态鉴权通过；尚未验证签到设备校验。")
                else:
                    all_valid = False
                    if api.auth_rejected or (type(code) is int and code == -2):
                        reason = "鉴权被拒绝，请更新 GLADOS_COOKIES 并核对登录域名和 GLADOS_USER_AGENT"
                    else:
                        reason = "状态请求或响应异常，不能据此判断 Cookie 已过期"
                    logger.error(f"Cookie [{index}] [{domain}] 只读验证失败：{reason}。")
    return 0 if all_valid else 1


# 初始化日志
logger = init_logger()


def main() -> int:
    """返回业务退出码：全部成功或重复为 0，任一失败或配置错误为 1。"""
    config = None
    exit_code = 1
    try:
        # 1. 加载配置
        logger.info(f"{LogEmoji.START} 步骤 1: 加载配置")
        config = Config()
        if config.diagnose_only:
            return diagnose_auth(config)

        if not config.cookies_list:
            logger.error(f"{LogEmoji.ERROR} 未找到有效的 Cookie, 退出程序。")
            title, content = "# 未找到 cookies!", ""
        else:
            # 2. 执行签到
            logger.info(f"{LogEmoji.START} 步骤 2: 执行签到")
            checker = Checker(config)
            checker.checkin_all()

            # 3. 格式化结果
            logger.info(f"{LogEmoji.START} 步骤 3: 格式化结果")
            title, content, log_content = checker.format_results()
            expected_count = len(config.cookies_list) * len(config.DOMAINS)
            if (expected_count > 0 and len(checker.results) == expected_count
                    and all(result.code in (CheckinStatus.SUCCESS, CheckinStatus.REPEAT)
                            for result in checker.results)):
                exit_code = 0
            logger.info(f"\n{LogEmoji.END}========== 签到总结 ==========\n{title}\n{log_content}")

    except Exception as e:
        exit_code = 1
        logger.error(f"{LogEmoji.ERROR} 主程序执行过程中发生未预期的错误: {e}")
        title, content, log_content = "# 脚本执行出错", str(e), str(e)

    # 4. 发送推送
    logger.info(f"{LogEmoji.START} 步骤 4: 发送推送")
    if config is not None and not config.diagnose_only:
        try:
            PushService(config).send(title, content)
        except Exception:
            logger.error("推送通知失败；保留签到退出码。")
    logger.info(f"{LogEmoji.END} 签到完成，退出码 {exit_code}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
