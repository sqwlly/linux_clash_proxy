from __future__ import annotations

import http.client
import ipaddress
import socket
import time
import zlib
from collections.abc import Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .. import __version__
from ..backend.api import APIBackend
from ..backend.models import (
    AIProbeReport,
    AIProbeResult,
    ConnectivityCheckResult,
    ConnectivityReport,
    DelayCheckResult,
    GroupCheckReport,
)
from ..backend.process import ProcessBackend
from ..backend.runtime import HEALTH_CHECK_TIMEOUT_MS
from ..config import AppPaths, read_config
from ..geodata import check_country_mmdb
from ..names import resolve_group_alias
from ..proxyenv import proxy_http_url

DEFAULT_TEST_URL = "https://cp.cloudflare.com/generate_204"
DEFAULT_TEST_TIMEOUT = 5000
DEFAULT_CONNECTIVITY_URLS = [
    "https://www.google.com",
    "https://github.com",
]
DEFAULT_IP_CHECK_URLS = [
    "https://api.ip.sb/ip",
    "https://ifconfig.me/ip",
    "https://icanhazip.com",
]
DEFAULT_AI_PROBE_TARGETS = [
    ("ChatGPT Web", "https://chatgpt.com"),
    ("OpenAI API", "https://api.openai.com/v1/models"),
    ("Gemini API", "https://generativelanguage.googleapis.com/v1beta/models"),
    ("Claude API", "https://api.anthropic.com/v1/messages"),
]
# 无鉴权识别 Google 核心 GeoIP“送中 (CN)”与 HK 门禁的探测地址（命中 AI-GEMINI 的 google.com 规则）：
# Google GWS 在将出口 IP 判为 CN（送中）或 HK 时，会在 GET 响应头下发 `domain=.google.com.hk` Cookie。
DEFAULT_GOOGLE_GEO_URL = "https://www.google.com/?hl=en"
# Gemini 网页端探测地址：部分机场节点可通 API/gstatic/google.com，但对 gemini.google.com 断开 TLS 握手。
DEFAULT_GEMINI_WEB_URL = "https://gemini.google.com/"
# 探测预算分两档，因为两者的代价完全不对称：
# - 面板（`ai-status` / TUI 的即时探测）只是给人看的快照，宁可快：最坏耗时从
#   `8×(2+1)+退避 ≈ 26s` 降到 `3×(1+1)+退避 ≈ 6.2s`。实测健康目标约 0.75s，慢是
#   因为某个目标此刻真的不通（要把预算烧完才确认「超时」）；保留 1 次重试以免把
#   瞬时抖动报成失败。
# - 看门狗判的是「这个节点该不该被换掉」，一次误判会触发真实切换，代价远高于多等几秒，
#   所以维持原有耐心——提速只落在面板上。
PANEL_AI_PROBE_TIMEOUT = 3
PANEL_AI_PROBE_RETRIES = 1
WATCH_AI_PROBE_TIMEOUT = 5
WATCH_AI_PROBE_RETRIES = 2
# 重试退避（秒），按第几次重试取用；超出长度时取最后一项
AI_PROBE_BACKOFFS = (0.2, 0.5)

# 语义探测判定结果：ok=可达且可用，geo_blocked=可达但被地区门禁（Gemini 常见），dead=不可达
PROBE_OK = "ok"
PROBE_GEO_BLOCKED = "geo_blocked"
PROBE_DEAD = "dead"

# Gemini/Google 与 Anthropic/Claude 地区门禁/风控拦截的错误标记（响应体小写后做子串匹配）
GEO_BLOCK_MARKERS = (
    "location is not supported",
    "location not supported",
    "not supported for the api use",
    "available in your country",
    "not available in your country",
    "country, region, or territory not supported",
    "request_not_allowed",
    "location_not_eligible",
    "your location is not eligible",
    "unsupported_country_code",
    "unsupported_country",
    "region is not supported",
)

ANTHROPIC_API_HOSTS = frozenset({"api.anthropic.com"})

GOOGLE_GEO_BLOCKED_COOKIE_DOMAINS = (
    "domain=.google.com.hk",
    "domain=google.com.hk",
    "domain=.google.cn",
    "domain=google.cn",
)

GOOGLE_GEO_BLOCKED_URL_MARKERS = (
    "available-regions",
    "available_regions",
    "available-locations",
    "location-not-supported",
    "unsupported-country",
)

GOOGLE_GEO_BLOCKED_HOSTS = (
    "google.com.hk",
    "google.cn",
)

_ERROR_BODY_MAX_BYTES = 4096
_MAX_CONNECTIVITY_READ_BYTES = 65536
_MAX_IP_CHECK_READ_BYTES = 256


def _is_valid_http_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)


class _SafeRedirectHandler(HTTPRedirectHandler):
    """阻止重定向跳往 file://、ftp:// 等非 http(s) 协议。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_valid_http_url(newurl):
            raise URLError(f"拒绝重定向到非 HTTP(S) 地址: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _config_list(config: dict, key: str, defaults: Iterable[str]) -> list[str]:
    value = config.get(key)
    if isinstance(value, list) and value:
        return [str(item) for item in value]
    return list(defaults)


def _config_int(config: dict, key: str, default: int) -> int:
    value = config.get(key, default)
    if isinstance(value, bool):
        return max(1, default)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return max(1, default)


def _config_str(config: dict, key: str, default: str) -> str:
    value = config.get(key)
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _proxy_opener(paths: AppPaths):
    return build_opener(
        ProxyHandler(
            {
                "http": proxy_http_url(paths),
                "https": proxy_http_url(paths),
            }
        ),
        _SafeRedirectHandler(),
    )


def _probe_failure_detail(exc: Exception) -> str:
    if isinstance(exc, socket.timeout):
        return "超时"

    text = str(exc).strip()
    if "timed out" in text.lower():
        return "超时"
    if text:
        return text
    return "连接失败"


def _safe_attr(obj: object, attr: str, default: object = None) -> object:
    try:
        return getattr(obj, attr, default)
    except Exception:
        return default


def _read_error_body(exc: HTTPError) -> str:
    """有界读取 HTTP 错误响应体；读取失败返回空串（宁可当作可达，也不误报 geo-block）。"""
    try:
        raw = exc.read(_ERROR_BODY_MAX_BYTES)
        hdrs = _safe_attr(exc, "headers", None)
        getter = _safe_attr(hdrs, "get", None)
        enc = str(getter("Content-Encoding", "") if callable(getter) else "").lower()
        if "gzip" in enc and raw:
            try:
                raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw)
            except Exception:
                pass
        return raw.decode("utf-8", errors="replace").lower()
    except Exception:
        return ""


def _is_geo_blocked(body: str) -> bool:
    return any(marker in body for marker in GEO_BLOCK_MARKERS)


def _is_anthropic_api_url(url: str) -> bool:
    try:
        host = (urlparse(str(url or "").strip().lower()).hostname or "").rstrip(".")
    except ValueError:
        return False
    return host in ANTHROPIC_API_HOSTS


def _url_indicates_geo_blocked(url_text: str) -> bool:
    url_lower = str(url_text or "").strip().lower()
    if not url_lower:
        return False
    if any(marker in url_lower for marker in GOOGLE_GEO_BLOCKED_URL_MARKERS):
        return True
    try:
        host = (urlparse(url_lower).hostname or "").rstrip(".")
    except ValueError:
        host = ""
    if host and any(host == blocked or host.endswith(f".{blocked}") for blocked in GOOGLE_GEO_BLOCKED_HOSTS):
        return True
    return False


def _headers_or_url_indicate_geo_blocked(headers: object, final_url: str = "") -> bool:
    """检查响应最终 URL 或 GWS Set-Cookie 是否暴露 Google CN（送中）/ HK 地区限制。"""
    if _url_indicates_geo_blocked(final_url):
        return True
    if headers is None:
        return False
    cookies: list[str] = []
    get_all = getattr(headers, "get_all", None)
    getter = getattr(headers, "get", None)
    if callable(get_all):
        raw_list = get_all("Set-Cookie")
        if raw_list:
            cookies.extend(str(item) for item in raw_list if item)
    elif callable(getter):
        val = getter("Set-Cookie")
        if val:
            cookies.append(str(val))
    if callable(getter):
        loc = getter("Location")
        if loc and _url_indicates_geo_blocked(str(loc)):
            return True
    if cookies:
        joined = " ; ".join(cookies).lower()
        if any(dom in joined for dom in GOOGLE_GEO_BLOCKED_COOKIE_DOMAINS):
            return True
    return False


def _probe_target(opener, url: str, timeout: int, retries: int) -> tuple[str, str]:
    """探测一个 AI 目标，返回 (判定, 详情)。判定 ∈ {ok, geo_blocked, dead}。

    4xx 不再一律算「可达」：读响应体识别 Gemini 的地区门禁（location not
    supported）；2xx/3xx 同时检查 Google GWS 的 `.google.com.hk` 送中/香港 Cookie
    与地区受限重定向 URL；其余 4xx（401 缺 key / 405 等）仍算可达。5xx/超时/连接失败算 dead。

    `retries` 与 `timeout` 由调用方按场景决定：面板用紧预算（快），看门狗用宽预算
    （避免把慢节点误判成坏节点）。最坏耗时 ≈ `timeout × (retries+1) + Σ退避`。
    """
    if not _is_valid_http_url(url):
        return PROBE_DEAD, "无效的 URL（仅支持 http/https）"
    effective_timeout = max(1, int(timeout))
    effective_retries = max(0, int(retries))

    for attempt in range(effective_retries + 1):
        request = Request(
            url,
            headers={
                "User-Agent": f"cproxy/{__version__}",
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with opener.open(request, timeout=effective_timeout) as response:
                status = _safe_attr(response, "status", response.getcode())
                resp_headers = _safe_attr(response, "headers", None)
                resp_url = str(_safe_attr(response, "url", "") or "")
                if _headers_or_url_indicate_geo_blocked(resp_headers, resp_url):
                    return PROBE_GEO_BLOCKED, "位置不支持（Google 判定 CN/HK 地区门禁）"
            return PROBE_OK, f"HTTP {status}" if status else "成功"
        except HTTPError as exc:
            try:
                if 300 <= exc.code < 400:
                    if _headers_or_url_indicate_geo_blocked(
                        _safe_attr(exc, "headers", None), str(_safe_attr(exc, "url", "") or "")
                    ):
                        return PROBE_GEO_BLOCKED, "位置不支持（地区门禁重定向）"
                    return PROBE_OK, f"HTTP {exc.code}"
                if 400 <= exc.code < 500:
                    if exc.code == 403 and _is_anthropic_api_url(url):
                        return PROBE_GEO_BLOCKED, "Anthropic/Cloudflare 403 拦截或地区受限"
                    if _headers_or_url_indicate_geo_blocked(
                        _safe_attr(exc, "headers", None), str(_safe_attr(exc, "url", "") or "")
                    ) or _is_geo_blocked(_read_error_body(exc)):
                        return PROBE_GEO_BLOCKED, "位置不支持（地区门禁）"
                    return PROBE_OK, f"HTTP {exc.code}"
                if attempt == effective_retries:
                    return PROBE_DEAD, f"HTTP {exc.code}"
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            time.sleep(_probe_backoff(attempt))
        except (URLError, OSError, http.client.HTTPException) as exc:
            if attempt == effective_retries:
                return PROBE_DEAD, _probe_failure_detail(exc)
            time.sleep(_probe_backoff(attempt))

    return PROBE_DEAD, "连接失败"


def _probe_backoff(attempt: int) -> float:
    return AI_PROBE_BACKOFFS[min(attempt, len(AI_PROBE_BACKOFFS) - 1)]


def ai_target_verdict(paths: AppPaths, url: str, timeout: int | None = None, retries: int | None = None) -> str:
    """经本机代理探测某 AI 目标，返回语义判定（ok/geo_blocked/dead）。供看门狗复用。

    默认取**看门狗**那档宽预算（判「该不该换节点」要耐心）。两个预算都在调用时读取
    模块常量而非绑成默认参数——默认参数在 import 时求值，测试就无法改写它。
    """
    return _probe_target(
        _proxy_opener(paths),
        url,
        WATCH_AI_PROBE_TIMEOUT if timeout is None else timeout,
        WATCH_AI_PROBE_RETRIES if retries is None else retries,
    )[0]


class DiagnosticsService:
    def __init__(self, paths: AppPaths):
        self.paths = paths
        self.api = APIBackend(paths)
        self.process = ProcessBackend(paths)

    def test_group(
        self,
        group_name: str,
        *,
        on_progress: Callable[[int, int, str, int | None], None] | None = None,
    ) -> GroupCheckReport:
        """测组内每个节点的延迟。

        `on_progress(done, total, node_name, delay_ms)` 每测完一个节点回调一次；
        `delay_ms` 为 `None` 表示该节点测速失败。回调在调用方线程内同步执行，
        默认 `None` 时行为与输出和历史版本完全一致。
        """
        config = read_config(self.paths)
        groups = self.api.get_groups()
        group = groups.get(group_name)
        if not group:
            from .query import QueryService

            match_group = QueryService(self.paths).match_rule_group()
            aliased = resolve_group_alias(group_name, groups.keys(), match_group=match_group)
            if aliased:
                group_name = aliased
                group = groups.get(group_name)
        if not group:
            from .switch_tree import suggest_groups_from_names

            hint = suggest_groups_from_names(group_name, list(groups.keys()))
            raise SystemExit(f"错误: 未找到代理组或节点: {group_name}\n{hint}")

        url = _config_str(config, "test-url", DEFAULT_TEST_URL)
        timeout = _config_int(config, "test-timeout", DEFAULT_TEST_TIMEOUT)
        results: list[DelayCheckResult] = []
        members = group.candidates or [group_name]
        total = len(members)
        for index, member in enumerate(members, start=1):
            try:
                payload = self.api.delay_test(str(member), url, timeout)
                raw_delay = payload.get("delay") if isinstance(payload, dict) else None
                delay = (
                    int(raw_delay)
                    if raw_delay is not None and not isinstance(raw_delay, bool)
                    else None
                )
                ok = delay is not None and 0 < delay < HEALTH_CHECK_TIMEOUT_MS
                results.append(DelayCheckResult(name=str(member), ok=ok, delay=delay))
            except Exception:
                results.append(DelayCheckResult(name=str(member), ok=False, delay=None))
            if on_progress is not None:
                on_progress(index, total, results[-1].name, results[-1].delay if results[-1].ok else None)
        return GroupCheckReport(group_name=group_name, results=results)

    def run_connectivity_test(self) -> ConnectivityReport:
        if not self.process.is_running():
            raise RuntimeError("错误: 代理未运行，无法测试")

        config = read_config(self.paths)
        timeout = _config_int(config, "connectivity-timeout", 5)
        connectivity_urls = _config_list(config, "connectivity-test-urls", DEFAULT_CONNECTIVITY_URLS)
        ip_urls = _config_list(config, "ip-check-urls", DEFAULT_IP_CHECK_URLS)

        opener = _proxy_opener(self.paths)

        results: list[ConnectivityCheckResult] = []
        results.append(check_country_mmdb(self.paths))

        for url in connectivity_urls:
            if not _is_valid_http_url(url):
                results.append(ConnectivityCheckResult(name=url, ok=False, detail="无效的 URL"))
                continue
            try:
                with opener.open(url, timeout=timeout) as response:
                    response.read(_MAX_CONNECTIVITY_READ_BYTES)
                results.append(ConnectivityCheckResult(name=url, ok=True, detail="成功"))
            except Exception:
                results.append(ConnectivityCheckResult(name=url, ok=False, detail="失败"))

        exit_ip: str | None = None
        for url in ip_urls:
            if not _is_valid_http_url(url):
                continue
            try:
                with opener.open(url, timeout=timeout) as response:
                    value = response.read(_MAX_IP_CHECK_READ_BYTES).decode("utf-8", errors="replace").strip()
                if value:
                    try:
                        exit_ip = str(ipaddress.ip_address(value))
                        break
                    except ValueError:
                        continue
            except Exception:
                continue

        results.append(
            ConnectivityCheckResult(
                name="出口 IP",
                ok=exit_ip is not None,
                detail=exit_ip or "获取失败",
            )
        )
        return ConnectivityReport(results=results, exit_ip=exit_ip)

    def run_ai_probe(self, *, on_result: Callable[[AIProbeResult], None] | None = None) -> AIProbeReport:
        """逐个探测 AI 目标。

        `on_result(result)` 每出一个目标结果回调一次（供界面流式上表）；
        回调在调用方线程内同步执行。默认 `None` 时行为与输出和历史版本完全一致。
        """
        config = read_config(self.paths)
        # 面板这一档用紧预算（3s）；用户在 config 里显式写了 ai-probe-timeout 则以其为准，
        # 不再回退到 connectivity-timeout（后者推荐配 5s，会把面板紧预算冲掉）
        timeout = _config_int(config, "ai-probe-timeout", PANEL_AI_PROBE_TIMEOUT)
        targets = [
            ("ChatGPT Web", _config_str(config, "ai-chatgpt-url", DEFAULT_AI_PROBE_TARGETS[0][1])),
            ("OpenAI API", _config_str(config, "ai-openai-api-url", DEFAULT_AI_PROBE_TARGETS[1][1])),
            ("Gemini API", _config_str(config, "ai-gemini-api-url", DEFAULT_AI_PROBE_TARGETS[2][1])),
            ("Claude API", _config_str(config, "ai-claude-api-url", DEFAULT_AI_PROBE_TARGETS[3][1])),
        ]
        opener = _proxy_opener(self.paths)

        results: list[AIProbeResult] = []
        for name, url in targets:
            verdict, detail = _probe_target(opener, url, timeout, PANEL_AI_PROBE_RETRIES)
            result = AIProbeResult(name=name, url=url, ok=(verdict == PROBE_OK), detail=detail)
            results.append(result)
            if on_result is not None:
                on_result(result)
        return AIProbeReport(results=results)
