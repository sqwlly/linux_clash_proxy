from __future__ import annotations

import http.client
import json
import os
import ssl
import threading
import time
import weakref
from datetime import datetime
from importlib import import_module
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import (
    BaseHandler,
    HTTPHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)
from urllib.response import addinfourl

from ..config import AppPaths, config_file, read_config
from ..services.nodelist import match_region
from .models import ProxyGroup

_LEGACY_AI_REGION = {
    "AI-US": "US",
    "AI-SG": "SG",
    "🇯🇵 Japan": "JP",
    "🇺🇸 United States": "US",
    "🇸🇬 Singapore": "SG",
}
_BURST_COLLISION_WINDOW_SECONDS = 6.0


def _parse_history_time(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _opt_delay(value: object) -> int | None:
    if value in (None, "-"):
        return None
    if isinstance(value, (int, float, str, bytes, bytearray)):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _latest_history_delay(history: list, *, alive: object = None) -> int | None:
    """从 mihomo `history` 取最新延迟；消除多组同秒并发测速尾项超时覆盖真实延迟的问题。

    当同一节点同时存在于多个 `interval: 300` 的代理组（如 `AI-GEMINI`、`AI-MANUAL`、
    `自动选择`、`故障转移`）时，每轮整点会同秒并发打 4 组 `unified-delay` 探针：前几组
    以 ~600ms 成功返回（`alive=True`），最后一组偶发排队到 5000ms 超时并排在 `history[-1]`
    （因为 5000ms 必然比同秒发出的 600ms 晚 4.4s 结束）。若 `alive` 非 False 且前序记录
    与末项处于同一 6s 并发窗口内并测得有效延迟（`0 < d < 5000`），取该轮真实延迟而非尾项超时哨兵。
    """
    if not isinstance(history, list) or not history:
        return None
    last = history[-1]
    if not isinstance(last, dict):
        return None
    d = _opt_delay(last.get("delay"))
    if d is None or d < 5000 or alive is False or len(history) < 2:
        return d
    last_ts = _parse_history_time(last.get("time"))
    if last_ts is None:
        return d
    for prev in reversed(history[:-1]):
        if not isinstance(prev, dict):
            continue
        prev_ts = _parse_history_time(prev.get("time"))
        if prev_ts is None or abs(last_ts - prev_ts) > _BURST_COLLISION_WINDOW_SECONDS:
            break
        prev_d = _opt_delay(prev.get("delay"))
        if prev_d is not None and 0 < prev_d < 5000:
            return prev_d
    return d


class APIUnavailableError(RuntimeError):
    pass


class APIRequestError(APIUnavailableError):
    """Controller 可达但返回了 HTTP 4xx/5xx 错误响应。"""

    def __init__(self, message: str, *, status: int, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


def normalize_controller_url(addr: str, default_scheme: str = "http") -> str:
    """规范化 Mihomo external-controller 地址。

    将 `:port`、`0.0.0.0:port`、`[::]:port`、`*:port` 映射为 `127.0.0.1:port`，
    并剥离尾随 `/`，避免 Windows `WinError 10049` 或空主机 URL 失败。
    """
    raw = str(addr or "").strip().rstrip("/")
    if not raw:
        raw = "127.0.0.1:9090"
    scheme = default_scheme
    rest = raw
    if rest.startswith(("http://", "https://")):
        scheme, _, rest = rest.partition("://")
        rest = rest.rstrip("/")
    authority, _, path_part = rest.partition("/")
    if authority.startswith(":"):
        authority = f"127.0.0.1{authority}"
    else:
        host, sep, port_str = authority.rpartition(":")
        if sep:
            clean_host = host.strip().strip("[]")
            if clean_host in ("", "0.0.0.0", "::", "*"):
                authority = f"127.0.0.1:{port_str}"
    base = f"{scheme}://{authority}"
    if path_part:
        return f"{base}/{path_part.rstrip('/')}"
    return base


def normalize_controller_endpoint(addr: str) -> str:
    """规范化控制器地址并保留原始是否带 scheme 的形式，供配置文件写入与展示。"""
    raw = str(addr or "").strip().rstrip("/")
    if not raw:
        return raw
    if raw.startswith(("http://", "https://")):
        return normalize_controller_url(raw)
    return normalize_controller_url(raw, default_scheme="http").removeprefix("http://")


def _restore_selector_targets(
    group_name: str,
    wanted: str,
    groups: dict[str, ProxyGroup],
    snapshot: dict[str, str],
) -> tuple[str | None, str | None]:
    """把热重载前的选中项映射到当前候选。

    返回 (父组目标, 子组节点)。子组节点仅在旧叶子已被收进国家 selector 时出现。
    """
    group = groups.get(group_name)
    if group is None:
        return None, None
    if wanted in group.candidates:
        return wanted, None
    inner = snapshot.get(wanted)
    if inner and inner in group.candidates:
        return inner, None
    region = _LEGACY_AI_REGION.get(wanted)
    if region:
        for candidate in group.candidates:
            if match_region(candidate) == region:
                return candidate, None
    for candidate in group.candidates:
        child = groups.get(candidate)
        if child is None or str(child.type).lower() not in {"select", "selector"}:
            continue
        if wanted in child.candidates:
            return candidate, wanted
        if inner and inner in child.candidates:
            return candidate, inner
    return None, None


_POOL_MAX_PER_HOST = 8
_POOL_IDLE_TTL_SECONDS = 30.0
_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    ConnectionResetError,
    BrokenPipeError,
)


class _KeepAliveConnectionPool:
    """线程安全的轻量 HTTP/1.1 Keep-Alive 连接池，避免 urllib 默认 Connection: close 频繁建连。"""

    def __init__(self, *, max_per_host: int = _POOL_MAX_PER_HOST, idle_ttl: float = _POOL_IDLE_TTL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, str, int, int], list[tuple[http.client.HTTPConnection, float]]] = {}
        self._max_per_host = max_per_host
        self._idle_ttl = idle_ttl

    def acquire(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: float | None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> tuple[http.client.HTTPConnection, bool]:
        key = (scheme, host, port, id(ssl_context) if ssl_context is not None else 0)
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                conn, ts = bucket.pop()
                if now - ts > self._idle_ttl or conn.sock is None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    continue
                if timeout is not None:
                    conn.timeout = timeout
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        continue
                return conn, True
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl_context)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        return conn, False

    def release(
        self,
        scheme: str,
        host: str,
        port: int,
        conn: http.client.HTTPConnection,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if conn.sock is None:
            return
        key = (scheme, host, port, id(ssl_context) if ssl_context is not None else 0)
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self._max_per_host:
                try:
                    conn.close()
                except Exception:
                    pass
                return
            bucket.append((conn, now))

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn, _ in bucket:
                try:
                    conn.close()
                except Exception:
                    pass


def _pooled_open(
    pool: _KeepAliveConnectionPool,
    req: Request,
    *,
    scheme: str,
    ssl_context: ssl.SSLContext | None = None,
) -> addinfourl:
    parsed = urlparse(req.full_url)
    host = parsed.hostname or ""
    if not host:
        raise ValueError(f"invalid request URL: {req.full_url}")
    port = parsed.port or (443 if scheme == "https" else 80)
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"

    headers = dict(req.header_items())
    # 确保使用 Keep-Alive，覆盖 urllib 默认添加的 Connection: close
    headers = {k: v for k, v in headers.items() if k.lower() != "connection"}
    headers["Connection"] = "keep-alive"
    body = req.data
    if body is not None and not any(k.lower() == "content-length" for k in headers):
        if isinstance(body, (bytes, bytearray, memoryview)):
            headers["Content-Length"] = str(len(body))
    timeout = getattr(req, "timeout", None)

    for attempt in range(2):
        conn, reused = pool.acquire(scheme, host, port, timeout, ssl_context=ssl_context)
        try:
            conn.request(req.get_method(), target, body=body, headers=headers)
            resp = conn.getresponse()
            raw_body = resp.read()
            status = resp.status
            reason = resp.reason
            msg = resp.msg
            will_close = resp.will_close
        except _STALE_CONN_ERRORS:
            try:
                conn.close()
            except Exception:
                pass
            if reused and attempt == 0:
                continue
            raise
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise

        if not will_close and status < 500:
            pool.release(scheme, host, port, conn, ssl_context=ssl_context)
        else:
            try:
                conn.close()
            except Exception:
                pass

        wrapped = addinfourl(BytesIO(raw_body), msg, req.full_url, code=status)
        wrapped.msg = reason  # type: ignore[attr-defined]
        return wrapped

    raise http.client.RemoteDisconnected("connection pool retry exhausted")


class _PooledHTTPHandler(HTTPHandler):
    def __init__(self, pool: _KeepAliveConnectionPool) -> None:
        super().__init__()
        self._pool = pool

    def http_open(self, req: Request):
        return _pooled_open(self._pool, req, scheme="http")


class _PooledHTTPSHandler(HTTPSHandler):
    def __init__(self, pool: _KeepAliveConnectionPool, *, context: ssl.SSLContext | None = None) -> None:
        super().__init__(context=context)
        self._pool = pool
        self._ssl_context = context

    def https_open(self, req: Request):
        return _pooled_open(self._pool, req, scheme="https", ssl_context=self._ssl_context)


class APIBackend:
    DEFAULT_TIMEOUT = 2

    def __init__(self, paths: AppPaths):
        self.paths = paths
        self._openers: dict[tuple[str, str | None], OpenerDirector] = {}
        self._openers_lock = threading.Lock()
        self._pool = _KeepAliveConnectionPool()
        self._pool_finalizer = weakref.finalize(self, self._pool.close_all)
        self._ctrl_cache_lock = threading.Lock()
        self._ctrl_cache: tuple[tuple[Any, ...], str, str, int] | None = None

    def __enter__(self) -> APIBackend:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """主动释放连接池内所有空闲 TCP 连接。"""
        self._pool.close_all()

    def controller_url(self) -> str:
        return self._controller_url_from_config(read_config(self.paths))

    def _controller_url_from_config(self, config: dict[str, Any]) -> str:
        if config.get("external-controller-unix"):
            raise APIUnavailableError(
                "错误: 当前不支持 external-controller-unix；"
                "Unix socket 控制面不会校验 secret，请改用 loopback HTTP/TLS controller"
            )
        if config.get("external-controller-pipe"):
            raise APIUnavailableError(
                "错误: 当前不支持 external-controller-pipe；"
                "Named pipe 控制面不会校验 secret，请改用 loopback HTTP/TLS controller"
            )

        tls_addr = config.get("external-controller-tls")
        if tls_addr:
            return self._controller_url(str(tls_addr), default_scheme="https")

        addr = config.get("external-controller", "127.0.0.1:9090")
        return self._controller_url(str(addr), default_scheme="http")

    def _controller_url(self, addr: str, default_scheme: str) -> str:
        return normalize_controller_url(str(addr), default_scheme=default_scheme)

    def api_secret(self) -> str:
        return self._secret_from_config(read_config(self.paths))

    def _secret_from_config(self, config: dict[str, Any]) -> str:
        credential_name = str(config.get("secret-systemd-credential", "") or "").strip()
        if credential_name:
            if (
                "/" in credential_name
                or "\\" in credential_name
                or ".." in credential_name
                or credential_name in {".", ".."}
            ):
                raise APIUnavailableError("错误: secret-systemd-credential 包含非法路径字符")
            credentials_dir = os.environ.get("CREDENTIALS_DIRECTORY")
            if credentials_dir:
                cred_root = Path(credentials_dir).resolve()
                cred_path = (cred_root / credential_name).resolve()
                if not cred_path.is_relative_to(cred_root):
                    raise APIUnavailableError("错误: secret-systemd-credential 超出 CREDENTIALS_DIRECTORY 目录")
                secret = self._read_secret_file(cred_path)
                if secret:
                    return secret

        secret_path = str(config.get("secret-file", "") or "").strip()
        if secret_path:
            secret = self._read_secret_file(Path(secret_path).expanduser())
            if secret:
                return secret

        keyring_service = str(config.get("secret-keyring-service", "") or "").strip()
        if keyring_service:
            keyring_user = str(config.get("secret-keyring-username", "controller") or "controller").strip()
            return self._read_keyring_secret(keyring_service, keyring_user)

        return str(config.get("secret", "") or "")

    def _read_secret_file(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def _read_keyring_secret(self, service: str, username: str) -> str:
        try:
            keyring = import_module("keyring")
        except ImportError as exc:
            raise APIUnavailableError("错误: 已配置 secret-keyring-service，但当前 Python 环境未安装 keyring") from exc

        secret = keyring.get_password(service, username)
        if not secret:
            raise APIUnavailableError("错误: keyring 中未找到 controller secret")
        return str(secret)

    def request_timeout(self) -> int:
        return self._timeout_from_config(read_config(self.paths))

    def _timeout_from_config(self, config: dict[str, Any]) -> int:
        value = config.get("api-timeout", self.DEFAULT_TIMEOUT)
        try:
            return int(value)
        except (TypeError, ValueError):
            return self.DEFAULT_TIMEOUT

    def _resolve_request_params(self) -> tuple[str, str, int]:
        """缓存 (controller_url, secret, timeout)，避免高频轮询/测速时反复深拷贝 60KB config.yaml。"""
        cfg_path = config_file(self.paths)
        cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "")
        try:
            st = cfg_path.stat()
            cfg_sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            cfg_sig = None

        if cfg_sig is not None:
            with self._ctrl_cache_lock:
                cached = self._ctrl_cache
                if cached is not None:
                    sig, base_url, secret, timeout = cached
                    cached_cfg_sig, cached_cred_dir, secret_path_str, cached_secret_sig = sig
                    if cached_cfg_sig == cfg_sig and cached_cred_dir == cred_dir:
                        if not secret_path_str:
                            return base_url, secret, timeout
                        try:
                            sst = Path(secret_path_str).stat()
                            if (sst.st_mtime_ns, sst.st_size) == cached_secret_sig:
                                return base_url, secret, timeout
                        except OSError:
                            pass

        config = read_config(self.paths)
        base_url = self._controller_url_from_config(config)
        secret = self._secret_from_config(config)
        timeout = self._timeout_from_config(config)

        if cfg_sig is not None and not str(config.get("secret-keyring-service", "") or "").strip():
            secret_path_str = ""
            secret_sig: tuple[int, int] | None = None
            raw_secret_path = str(config.get("secret-file", "") or "").strip()
            if raw_secret_path:
                expanded = Path(raw_secret_path).expanduser()
                secret_path_str = str(expanded)
                try:
                    sst = expanded.stat()
                    secret_sig = (sst.st_mtime_ns, sst.st_size)
                except OSError:
                    secret_sig = None
            # 若使用了 systemd credential，按文件路径同样校验变更
            cred_name = str(config.get("secret-systemd-credential", "") or "").strip()
            if not cred_name:
                with self._ctrl_cache_lock:
                    self._ctrl_cache = (
                        (cfg_sig, cred_dir, secret_path_str, secret_sig),
                        base_url,
                        secret,
                        timeout,
                    )
        return base_url, secret, timeout

    def request(self, method: str, path: str, payload: dict | None = None, *, request_timeout: float | None = None) -> Any:
        base_url, secret, default_timeout = self._resolve_request_params()
        url = f"{base_url}{path}"
        body = None
        headers: dict[str, str] = {}

        if secret:
            headers["Authorization"] = f"Bearer {secret}"

        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = Request(url, data=body, method=method, headers=headers)
        try:
            effective_timeout = request_timeout if request_timeout is not None else default_timeout
            handle = self._http_opener(url).open(request, timeout=effective_timeout)
            with handle as response:
                response_body = response.read().decode("utf-8", errors="replace")
                if not response_body.strip():
                    return {}
                return json.loads(response_body)
        except json.JSONDecodeError as exc:
            raise APIUnavailableError(f"错误: Mihomo API 返回了非法的 JSON 响应 ({path})") from exc
        except HTTPError as exc:
            body_text = ""
            try:
                raw_err = exc.read()
                if isinstance(raw_err, bytes):
                    body_text = raw_err.decode("utf-8", errors="replace").strip()
                elif isinstance(raw_err, str):
                    body_text = raw_err.strip()
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            detail = f": {body_text}" if body_text else ""
            raise APIRequestError(
                f"错误: Mihomo API 请求失败 (HTTP {exc.code}){detail}",
                status=int(exc.code),
                body=body_text,
            ) from exc
        except Exception as exc:
            raise APIUnavailableError("错误: Mihomo API 不可访问，请检查 external-controller、secret 或服务状态") from exc

    def _http_opener(self, url: str) -> OpenerDirector:
        """同一进程内按 (scheme, hostname) 线程安全复用带 Keep-Alive 连接池的 opener，
        避免每发一个请求就新建 TCP，同时防止 HTTP 与 loopback/remote HTTPS 控制器之间复用错误 SSLContext。

        Controller 流量不能再套一层正在管理的代理，所以固定 `ProxyHandler({})`。
        """
        parsed = urlparse(url)
        key = (parsed.scheme, parsed.hostname)
        with self._openers_lock:
            opener = self._openers.get(key)
            if opener is None:
                context = self._tls_context(url)
                handlers: list[BaseHandler] = [
                    ProxyHandler({}),
                    _PooledHTTPHandler(self._pool),
                    _PooledHTTPSHandler(self._pool, context=context),
                ]
                opener = build_opener(*handlers)
                self._openers[key] = opener
            return opener

    def _tls_context(self, url: str) -> ssl.SSLContext | None:
        from ..security import _is_loopback_host

        parsed = urlparse(url)
        if parsed.scheme != "https" or not _is_loopback_host(parsed.hostname or ""):
            return None
        # Mihomo's loopback TLS controller uses a self-signed certificate by default.
        return ssl._create_unverified_context()

    def _to_proxy_group(self, name: str, payload: dict[str, Any]) -> ProxyGroup:
        history = payload.get("history") or []
        alive = payload.get("alive")
        delay = _latest_history_delay(history, alive=alive)
        raw_fixed = payload.get("fixed")
        fixed = str(raw_fixed).strip() or None if raw_fixed else None
        return ProxyGroup(
            name=name,
            type=str(payload.get("type", "")),
            current=str(payload.get("now", "-")),
            candidates=[str(item) for item in payload.get("all", [])],
            alive=alive,
            delay=delay,
            source="api",
            fixed=fixed,
        )

    def get_delays(self, *, request_timeout: float | None = None) -> dict[str, int]:
        """各代理项的最近一次延迟（毫秒），供选择器/列表在名字旁标注。

        只有被 url-test / fallback 组测过速的项才有 `history`；selector 组自身
        没有，所以这里取到的基本都是叶子节点。没数据的项直接不出现在结果里，
        调用方按「无延迟」处理即可。
        """
        payload = self.request("GET", "/proxies", request_timeout=request_timeout).get("proxies", {})
        delays: dict[str, int] = {}
        for name, item in payload.items():
            if not isinstance(item, dict):
                continue
            history = item.get("history") or []
            delay = _latest_history_delay(history, alive=item.get("alive"))
            if delay is not None:
                delays[str(name)] = delay
        return delays

    def get_groups(self, *, request_timeout: float | None = None) -> dict[str, ProxyGroup]:
        payload = self.request("GET", "/proxies", request_timeout=request_timeout).get("proxies", {})
        return {
            str(name): self._to_proxy_group(str(name), group)
            for name, group in payload.items()
            if isinstance(group, dict)
        }

    def version(self) -> dict[str, Any]:
        return self.request("GET", "/version")

    def get_config(self) -> dict[str, Any]:
        return self.request("GET", "/configs")

    def patch_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        return self.request("PATCH", "/configs", patch)

    @staticmethod
    def _is_restorable_group(name: str, group: ProxyGroup) -> bool:
        gtype = str(group.type).lower()
        if gtype in {"select", "selector"}:
            return True
        return gtype == "fallback" and name in {"AI-MANUAL", "AI-GEMINI", "AI-CLAUDE"}

    def selector_now(self) -> dict[str, str]:
        """当前 Selector 及 AI 出口（AI-MANUAL/AI-GEMINI）的选中项，供热重载后原样写回。

        AI-AUTO / AI-US / AI-SG 等纯自动 fallback 子池不进快照：对 Mihomo 的 fallback
        组调 PUT /proxies 会写入 `fixed` 钉死节点，自动子池若被钉死就失去自动回切能力。
        """
        snapshot: dict[str, str] = {}
        for name, group in self.get_groups().items():
            if not self._is_restorable_group(name, group):
                continue
            current = str(group.current or "").strip()
            if current and current != "-":
                snapshot[name] = current
        return snapshot

    def restore_selectors(self, snapshot: dict[str, str]) -> dict[str, str]:
        """把仍存在于候选列表里的选中项写回。节点已从订阅消失的项跳过。

        热重载后 AI-MANUAL 不再挂 AI-US / 🇯🇵 Japan 这类组：旧值映射到对应地区节点。
        若旧值是主订阅里的叶子节点、现已收进国家 selector，则父组切到该国家、再切节点。
        """
        restored: dict[str, str] = {}
        if not snapshot:
            return restored
        groups = self.get_groups()
        for name, wanted in snapshot.items():
            group = groups.get(name)
            if group is None or not self._is_restorable_group(name, group):
                continue
            parent_target, child_target = _restore_selector_targets(name, wanted, groups, snapshot)
            if parent_target is None:
                continue
            is_fallback = str(group.type).lower() == "fallback"
            if group.current != parent_target or (is_fallback and parent_target != "AI-AUTO"):
                self.switch_group(name, parent_target)
                if group.current != parent_target:
                    restored[name] = parent_target
            if child_target:
                child = groups.get(parent_target)
                if (
                    child is not None
                    and str(child.type).lower() in {"select", "selector"}
                    and child_target in child.candidates
                    and child.current != child_target
                ):
                    self.switch_group(parent_target, child_target)
                    restored[parent_target] = child_target
        if restored:
            self._drop_connections_using_groups(restored)
        return restored

    def _drop_connections_using_groups(self, group_names: set[str] | dict[str, str]) -> int:
        """关闭受组切换影响的旧连接。

        若传入 `dict[group, target]`（例如 `restore_selectors`），仅当连接链包含 `group`
        且**尚未**走 `target` 时才断开——避免热重载把原本就在该节点上的活跃长连接误杀。
        """
        if not group_names:
            return 0
        try:
            payload = self.get_connections()
        except APIUnavailableError:
            return 0
        connections = payload.get("connections") if isinstance(payload, dict) else []
        if not isinstance(connections, list):
            return 0
        from ..services.probe import is_static_iepl_node

        dropped = 0
        for item in connections:
            if not isinstance(item, dict):
                continue
            chains = [str(part) for part in (item.get("chains") or [])]
            chain_set = set(chains)
            leaf_name = chains[0] if chains else ""
            if isinstance(group_names, dict):
                should_drop = any(
                    grp in chain_set and target not in chain_set
                    for grp, target in group_names.items()
                )
            else:
                on_protected_ai_safe = (
                    ("AI-GEMINI" in chain_set or "AI-CLAUDE" in chain_set)
                    and bool(leaf_name)
                    and not is_static_iepl_node(leaf_name, self.paths)
                )
                if on_protected_ai_safe:
                    continue
                should_drop = any(part in group_names for part in chain_set)
            if not should_drop:
                continue
            conn_id = str(item.get("id") or "")
            if not conn_id:
                continue
            try:
                self.close_connection(conn_id)
            except APIUnavailableError:
                continue
            dropped += 1
        return dropped

    def reload_config(self, path: str, *, request_timeout: float | None = None) -> dict[str, Any]:
        # PUT /configs?force=true 会把所有 selector 重置成 YAML 第一项。
        # Gemini/Antigravity 对出口 IP 粘滞，重载后若从美国跳回日本会立刻 400。
        snapshot: dict[str, str] = {}
        try:
            snapshot = self.selector_now()
        except APIUnavailableError:
            snapshot = {}
        eff_timeout = (
            request_timeout
            if request_timeout is not None
            else max(15.0, float(self.request_timeout()))
        )
        result = self.request(
            "PUT",
            "/configs?force=true",
            {"path": path},
            request_timeout=eff_timeout,
        )
        if snapshot:
            try:
                self.restore_selectors(snapshot)
            except APIUnavailableError:
                pass
        return result

    def switch_group(self, group_name: str, target_name: str) -> None:
        from ..ai_registry import AI_EGRESS_GROUPS

        should_sync_prefer = group_name in AI_EGRESS_GROUPS and bool(target_name) and self.paths.state_dir.is_dir()
        prev_synced: str | None = None
        if should_sync_prefer:
            # 必须在 PUT /proxies 之前先登记 cproxy 基线，避免守护进程 5s 轮询在 PUT 与登记窗口期
            # 把自动重排切流误判成用户在 Verge GUI 的手动点击。若 PUT 失败则回滚基线。
            try:
                from ..services.ai_prefer import record_cproxy_fixed_selection

                prev_synced = record_cproxy_fixed_selection(self.paths, group_name, target_name)
            except Exception:
                should_sync_prefer = False
        try:
            self.request("PUT", f"/proxies/{quote(group_name, safe='')}", {"name": target_name})
        except BaseException:
            if should_sync_prefer:
                try:
                    if prev_synced is not None:
                        from ..services.ai_prefer import record_cproxy_fixed_selection

                        record_cproxy_fixed_selection(self.paths, group_name, prev_synced)
                    else:
                        from ..services.ai_prefer import clear_cproxy_fixed_selection

                        clear_cproxy_fixed_selection(self.paths, group_name)
                except Exception:
                    pass
            raise

    def unfix_group(self, group_name: str) -> None:
        self.request("DELETE", f"/proxies/{quote(group_name, safe='')}")

    def delay_test(self, target_name: str, url: str, timeout: int, *, request_timeout: float | None = None) -> dict[str, Any]:
        query = urlencode({"url": url, "timeout": timeout})
        effective_timeout = (
            request_timeout
            if request_timeout is not None
            else max(float(self.request_timeout()), timeout / 1000.0 + 2.0)
        )
        return self.request("GET", f"/proxies/{quote(target_name, safe='')}/delay?{query}", request_timeout=effective_timeout)

    def group_delay_test(
        self,
        group_name: str,
        url: str,
        timeout: int,
        *,
        request_timeout: float | None = None,
    ) -> dict[str, Any]:
        query = urlencode({"url": url, "timeout": timeout})
        effective_timeout = (
            request_timeout
            if request_timeout is not None
            else max(float(self.request_timeout()), timeout / 1000.0 + 2.0)
        )
        return self.request(
            "GET",
            f"/group/{quote(group_name, safe='')}/delay?{query}",
            request_timeout=effective_timeout,
        )

    def get_connections(self) -> dict[str, Any]:
        return self.request("GET", "/connections")

    def close_connection(self, connection_id: str) -> None:
        self.request("DELETE", f"/connections/{quote(connection_id, safe='')}")

    def close_all_connections(self) -> None:
        self.request("DELETE", "/connections")

    def get_proxy_providers(self) -> dict[str, Any]:
        return self.request("GET", "/providers/proxies")

    def update_proxy_provider(self, name: str, *, request_timeout: float | None = None) -> None:
        eff_timeout = request_timeout if request_timeout is not None else max(15.0, float(self.request_timeout()))
        self.request("PUT", f"/providers/proxies/{quote(name, safe='')}", request_timeout=eff_timeout)

    def get_rule_providers(self) -> dict[str, Any]:
        return self.request("GET", "/providers/rules")

    def update_rule_provider(self, name: str, *, request_timeout: float | None = None) -> None:
        eff_timeout = request_timeout if request_timeout is not None else max(15.0, float(self.request_timeout()))
        self.request("PUT", f"/providers/rules/{quote(name, safe='')}", request_timeout=eff_timeout)

    def get_rules(self) -> dict[str, Any]:
        return self.request("GET", "/rules")
