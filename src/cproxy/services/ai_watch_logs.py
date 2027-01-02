"""AI 客户端日志（Antigravity glog / Codex）重试断流与地区风控检测器。"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from ..config import AppPaths

_AGY_GLOG_PREFIX = (
    r"^(?:(?:ERROR|WARNING):\s+logging\s+before\s+google\.Init:\s+)?[IWE](\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\.(\d+)\s+"
)
_AGY_WARN_ERR_PREFIX = (
    r"^(?:(?:ERROR|WARNING):\s+logging\s+before\s+google\.Init:\s+)?[WE](\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\.(\d+)\s+"
)
_AGY_RETRY_FAIL_RE = re.compile(
    _AGY_GLOG_PREFIX
    + r"\d+\s+run\.go:\d+\]\s+Run:\s+attempt\s+(\d+)\s+failed\s+\((.+?)\),\s+retrying\s+in\b"
)
_AGY_EXEC_TRANSPORT_FAIL_RE = re.compile(
    _AGY_WARN_ERR_PREFIX
    + r"\d+\s+errorreport\.go:\d+\]\s+agent\s+executor\s+error:\s+(?:generating\s+and\s+executing:\s+)?"
    + r'.*?(request\s+failed:\s+Post\s+"https://[^"]*googleapis\.com/[^"]*":\s+.+)$',
    re.IGNORECASE,
)
_AGY_EXEC_TRANSPORT_MARKERS = (
    "clientconn.close",
    "unexpected eof",
    ": eof",
    "bad record mac",
    "tls handshake",
    "connection reset",
    "forcibly closed",
    "wsarecv",
    "i/o timeout",
    "io timeout",
)
# 仅匹配 [WE] 级别且来自 RPC/执行器/状态轮询/AICode 源码
# （errorreport.go / code_assist_client.go / poll.go / run.go / aicode*.go）的真实地区报错，
# 严格排除 I 级别及 input_loop.go（避免用户在对话框粘贴报错文本被误判为真实门禁触发）。
_AGY_GEO_BLOCK_RE = re.compile(
    _AGY_WARN_ERR_PREFIX
    + r"\d+\s+(errorreport|code_assist_client|poll|run|aicode(?:_[a-z0-9]+)?)\.go:\d+\]\s+(.*(?:"
    + r"User location is not supported for the API use"
    + r"|LOCATION_NOT_ELIGIBLE"
    + r"|Your location is not eligible for this service"
    + r").*)$",
    re.IGNORECASE,
)
_AGY_DETECTED_LOC_RE = re.compile(
    r"(?:\bdetected_location:([A-Z]{2,3})\b|\bDetected\s+location:\s*([A-Z]{2,3})\b)"
)
AGY_LOG_WINDOW_SECONDS = 180.0


def _resolve_user_home_from_paths(paths: AppPaths) -> Path:
    if paths.state_dir.parent.name == "state" and paths.state_dir.parent.parent.name == ".local":
        return paths.state_dir.parent.parent.parent
    if (
        paths.state_dir.parent.name == "state"
        and paths.state_dir.parent.parent.name.lower() == "local"
        and paths.state_dir.parent.parent.parent.name.lower() == "appdata"
    ):
        return paths.state_dir.parent.parent.parent.parent
    return paths.state_dir.parent.parent


def default_agy_log_dir(paths: AppPaths) -> Path:
    return _resolve_user_home_from_paths(paths) / ".gemini" / "antigravity-cli" / "log"


def _discover_agy_log_files(log_dir: Path | None) -> list[Path]:
    if log_dir is None:
        return []
    search_dirs: list[Path] = []
    if log_dir.is_dir():
        search_dirs.append(log_dir)
    if (
        log_dir.name == "log"
        and log_dir.parent.name == "antigravity-cli"
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        home = log_dir.parent.parent.parent
        for extra in (
            home / "AppData" / "Roaming" / "Antigravity" / "logs",
            home / ".config" / "Antigravity" / "logs",
            home / "Library" / "Application Support" / "Antigravity" / "logs",
        ):
            if extra.is_dir() and extra not in search_dirs:
                search_dirs.append(extra)
    found: list[Path] = []
    for d in search_dirs:
        try:
            found.extend(d.glob("cli-*.log"))
            found.extend(d.glob("language_server*.log"))
        except OSError:
            continue
    with_mtime: list[tuple[float, str, Path]] = []
    for p in found:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        with_mtime.append((mtime, p.name, p))
    with_mtime.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in with_mtime]


_AGY_GLOG_TS_RE = re.compile(_AGY_GLOG_PREFIX)


def _parse_glog_timestamp(line: str, local_now: time.struct_time) -> float | None:
    m = _AGY_GLOG_TS_RE.match(line)
    if not m:
        return None
    month, day, hour, minute, sec, usec = m.groups()
    year = local_now.tm_year
    if int(month) == 12 and local_now.tm_mon == 1:
        year -= 1
    elif int(month) == 1 and local_now.tm_mon == 12:
        year += 1
    try:
        struct_t = time.strptime(
            f"{year:04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}:{int(sec):02d}",
            "%Y-%m-%d %H:%M:%S",
        )
        return time.mktime(struct_t) + int(usec[:6].ljust(6, "0")) / 1_000_000.0
    except ValueError:
        return None


def detect_recent_agy_retry_failure(
    log_dir: Path | None,
    *,
    now: float | None = None,
    window_seconds: float = AGY_LOG_WINDOW_SECONDS,
    since_ts: float = 0.0,
) -> tuple[bool, float, str]:
    """扫描所有近期活跃的 agy `cli-*.log` 与 Antigravity IDE `language_server*.log` 尾部，
    检测 `run.go` 是否刚出现流式重试失败。

    当同一台机器同时开启多个 agy 终端会话或桌面端 IDE 时，后台遥测（如 `listExperiments`）
    会不断刷新各日志文件的 mtime；若只看 `logs[-1]` 会漏掉另一会话里正在发生的连续 EOF 重试。
    这里扫描全部近期更新过的日志文件（最多取最近 10 个），返回最新的一次失败事件；
    同时记录任一会话收到 `streamGenerateContent` `ResponseID` 的最新成功时间戳——若在失败事件
    之后已有任一会话建连成功，说明当前出口节点本身存活，不因单会话滞后重试而切走全局节点。
    """
    ts_now = time.time() if now is None else now
    logs = _discover_agy_log_files(log_dir)
    if not logs:
        return False, since_ts, ""

    local_now = time.localtime(ts_now)
    newest_success_ts = 0.0
    candidates: list[tuple[float, int, str]] = []

    for log_path in reversed(logs[-10:]):
        try:
            with log_path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 262144), os.SEEK_SET)
                tail = fh.read().decode("utf-8", errors="replace")
        except OSError:
            continue

        is_shared_ls_log = log_path.name.startswith("language_server")
        seen_fail_in_file = False
        latest_ok_ts_in_file: float | None = None
        stop_retry_scan = False
        file_candidate: tuple[float, int, str] | None = None
        fallback_candidate: tuple[float, int, str] | None = None
        lines = tail.splitlines()
        for idx in range(len(lines) - 1, -1, -1):
            stripped = lines[idx].strip()
            if "streamGenerateContent" in stripped and "ResponseID:" in stripped:
                if not seen_fail_in_file:
                    ok_ts = _parse_glog_timestamp(stripped, local_now)
                    if ok_ts is not None:
                        if ok_ts > newest_success_ts:
                            newest_success_ts = ok_ts
                        if latest_ok_ts_in_file is None or ok_ts > latest_ok_ts_in_file:
                            latest_ok_ts_in_file = ok_ts
                    if not is_shared_ls_log:
                        # 独立 cli-*.log 会话在更晚时间点已成功收到响应头，不因更早前的 attempt 失败切流
                        break
                    stop_retry_scan = True
                continue
            m_exec = _AGY_EXEC_TRANSPORT_FAIL_RE.match(stripped)
            if m_exec:
                month, day, hour, minute, sec, usec, exec_reason = m_exec.groups()
                exec_lower = exec_reason.lower()
                if "context canceled" not in exec_lower and any(
                    mk in exec_lower for mk in _AGY_EXEC_TRANSPORT_MARKERS
                ):
                    seen_fail_in_file = True
                    year = local_now.tm_year
                    if int(month) == 12 and local_now.tm_mon == 1:
                        year -= 1
                    try:
                        struct_t = time.strptime(
                            f"{year:04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}:{int(sec):02d}",
                            "%Y-%m-%d %H:%M:%S",
                        )
                        event_ts = time.mktime(struct_t) + int(usec[:6].ljust(6, "0")) / 1_000_000.0
                    except ValueError:
                        continue
                    if (
                        stop_retry_scan
                        and latest_ok_ts_in_file is not None
                        and (latest_ok_ts_in_file - event_ts) >= 18.0
                    ):
                        break
                    prev_ok_ts_exec: float | None = None
                    for prev_idx in range(idx - 1, max(-1, idx - 80), -1):
                        prev_stripped = lines[prev_idx].strip()
                        if "streamGenerateContent" in prev_stripped and "ResponseID:" in prev_stripped:
                            prev_ok_ts_exec = _parse_glog_timestamp(prev_stripped, local_now)
                            break
                    if prev_ok_ts_exec is not None and 55.0 <= (event_ts - prev_ok_ts_exec) <= 180.0:
                        break
                    if event_ts <= since_ts:
                        break
                    age = ts_now - event_ts
                    if -5.0 <= age <= window_seconds:
                        file_candidate = (event_ts, 4, f"attempt 4: {exec_reason}")
                    break
                continue
            m = _AGY_RETRY_FAIL_RE.match(stripped)
            if not m:
                continue
            seen_fail_in_file = True
            month, day, hour, minute, sec, usec, attempt, reason = m.groups()
            reason_lower = reason.lower()
            attempt_num = int(attempt)
            if stop_retry_scan and attempt_num < 4 and "bad record mac" not in reason_lower:
                break
            # stream reading error: unexpected EOF 在低重试次数（attempt <= 3）说明节点已建连成功，
            # 仅单次长流中途断流，不切走以免打断其它活跃会话；但若连续达到 attempt >= 4 仍反复中途断流，必须自愈切流。
            if "stream reading error" in reason_lower and attempt_num < 4:
                break
            is_high_stream_eof = attempt_num == 6 and "stream reading error" in reason_lower
            if attempt_num not in (3, 4) and "bad record mac" not in reason_lower and not is_high_stream_eof:
                continue
            year = local_now.tm_year
            if int(month) == 12 and local_now.tm_mon == 1:
                year -= 1
            try:
                struct_t = time.strptime(
                    f"{year:04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}:{int(sec):02d}",
                    "%Y-%m-%d %H:%M:%S",
                )
                event_ts = time.mktime(struct_t) + int(usec[:6].ljust(6, "0")) / 1_000_000.0
            except ValueError:
                continue
            if (
                stop_retry_scan
                and latest_ok_ts_in_file is not None
                and (latest_ok_ts_in_file - event_ts) >= 18.0
            ):
                break
            is_post_eof = "streamgeneratecontent" in reason_lower and reason_lower.endswith(": eof")
            if "stream reading error" in reason_lower or is_post_eof:
                prev_ok_ts: float | None = None
                prev_fail_ts: float | None = None
                for prev_idx in range(idx - 1, max(-1, idx - 80), -1):
                    prev_stripped = lines[prev_idx].strip()
                    if _AGY_RETRY_FAIL_RE.match(prev_stripped):
                        prev_fail_ts = _parse_glog_timestamp(prev_stripped, local_now)
                        break
                    if "streamGenerateContent" in prev_stripped and "ResponseID:" in prev_stripped:
                        prev_ok_ts = _parse_glog_timestamp(prev_stripped, local_now)
                        break
                # 若本轮重试在收到 HTTP 200 ResponseID 后已持续流式等待 >= 55s（或 Post EOF 距上一轮失败重试已持续 >= 65s），
                # 说明出口节点链路完全正常且已越过 50s IEPL 闲置阈值，系模型单次生成超大 write_file/edit_file
                # 工具调用参数触发上游 ~80s VLESS connIdle 静默读上限；切节点无法突破该上限且会误伤并发会话与污染 1X 节点池。
                if (prev_ok_ts is not None and 55.0 <= (event_ts - prev_ok_ts) <= 180.0) or (
                    is_post_eof and prev_fail_ts is not None and 65.0 <= (event_ts - prev_fail_ts) <= 180.0
                ):
                    break
            if event_ts <= since_ts:
                break
            age = ts_now - event_ts
            if -5.0 <= age <= window_seconds:
                if is_high_stream_eof and "bad record mac" not in reason_lower:
                    if fallback_candidate is None:
                        fallback_candidate = (event_ts, attempt_num, f"attempt {attempt_num}: {reason}")
                    continue
                file_candidate = (event_ts, attempt_num, f"attempt {attempt_num}: {reason}")
            break
        if file_candidate is not None:
            candidates.append(file_candidate)
        elif fallback_candidate is not None:
            candidates.append(fallback_candidate)

    max_seen_ts = max([since_ts] + [c[0] for c in candidates])
    triggered = [
        c
        for c in candidates
        if c[1] >= 4 or "bad record mac" in c[2].lower() or c[0] > newest_success_ts
    ]
    if triggered:
        best = max(
            triggered,
            key=lambda c: (1 if (c[1] >= 4 or "bad record mac" in c[2].lower()) else 0, c[0]),
        )
        return True, best[0], best[2]
    return False, max_seen_ts, ""


def detect_recent_agy_geo_block(
    log_dir: Path | None,
    *,
    now: float | None = None,
    window_seconds: float = AGY_LOG_WINDOW_SECONDS,
    since_ts: float = 0.0,
) -> tuple[bool, float, str]:
    """扫描近期活跃的 agy `cli-*.log` 与 IDE `language_server*.log` 尾部，检测 Google 地区限制报错。

    覆盖两类真实触发源（严格限定 `[WE]` 级别与 `errorreport.go` / `code_assist_client.go` / `poll.go` / `run.go` / `aicode*.go`，
    绝不匹配 `I` 级别或 `input_loop.go` 用户输入文本）：
    1. 用户请求报错：`FAILED_PRECONDITION (code 400): User location is not supported for the API use.`
    2. 后台每 ~60s 静默轮询：`AICode FetchConfig failed ... LOCATION_NOT_ELIGIBLE ... detected_location:CN`
       （含 Antigravity v2.42+ 拆分出的 `aicode_fallback.go` / `aicode_scope.go`；即便用户尚未发消息，
       也能在 1 分钟内捕获“送中”出口并提前切走）。
    若单会话 `cli-*.log` 在报错之后已有更新的 `streamGenerateContent` `ResponseID`，说明出口已恢复；
    而在共享 `language_server*.log` 中，多对话及非受限后台模型会持续写入 `ResponseID`，30s 窗口内不遮蔽真实地区报错。
    """
    ts_now = time.time() if now is None else now
    logs = _discover_agy_log_files(log_dir)
    if not logs:
        return False, since_ts, ""

    local_now = time.localtime(ts_now)
    newest_success_ts = 0.0
    candidates: list[tuple[float, str, bool]] = []

    for log_path in reversed(logs[-10:]):
        try:
            with log_path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 262144), os.SEEK_SET)
                tail = fh.read().decode("utf-8", errors="replace")
        except OSError:
            continue

        is_shared_ls_log = log_path.name.startswith("language_server")
        seen_geo_in_file = False
        lines = tail.splitlines()
        for idx in range(len(lines) - 1, -1, -1):
            stripped = lines[idx].strip()
            if "streamGenerateContent" in stripped and "ResponseID:" in stripped:
                ok_ts = _parse_glog_timestamp(stripped, local_now)
                if ok_ts is not None and ok_ts > newest_success_ts:
                    newest_success_ts = ok_ts
                if not is_shared_ls_log and not seen_geo_in_file:
                    break
                continue
            m = _AGY_GEO_BLOCK_RE.match(stripped)
            if not m:
                continue
            seen_geo_in_file = True
            month, day, hour, minute, sec, usec, src_file, msg = m.groups()
            year = local_now.tm_year
            if int(month) == 12 and local_now.tm_mon == 1:
                year -= 1
            try:
                struct_t = time.strptime(
                    f"{year:04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}:{int(sec):02d}",
                    "%Y-%m-%d %H:%M:%S",
                )
                event_ts = time.mktime(struct_t) + int(usec[:6].ljust(6, "0")) / 1_000_000.0
            except ValueError:
                continue
            if event_ts <= since_ts:
                break
            age = ts_now - event_ts
            if -5.0 <= age <= window_seconds:
                loc_m = _AGY_DETECTED_LOC_RE.search(msg)
                loc_code = (loc_m.group(1) or loc_m.group(2)) if loc_m else None
                msg_lc = msg.lower()
                if "location_not_eligible" in msg_lc or "not eligible for this service" in msg_lc:
                    reason = (
                        f"LOCATION_NOT_ELIGIBLE (detected_location={loc_code})"
                        if loc_code
                        else "LOCATION_NOT_ELIGIBLE"
                    )
                else:
                    reason = (
                        f"400 User location is not supported (detected_location={loc_code})"
                        if loc_code
                        else "400 User location is not supported"
                    )
                # 共享 language_server*.log 中并发会话与非受限模型（如 flash-lite/标题摘要）共用同一日志；
                # 30s 内的 ResponseID 不得遮蔽刚发生的真实地区封锁报错（errorreport / poll / aicode_fallback 等）。
                bypass_flash_lite_ok = is_shared_ls_log
                candidates.append((event_ts, reason, bypass_flash_lite_ok))
            break

    max_seen_ts = max([since_ts] + [c[0] for c in candidates])
    triggered = [
        c
        for c in candidates
        if c[0] > newest_success_ts or (c[2] and (newest_success_ts - c[0]) < 30.0)
    ]
    if triggered:
        best = max(triggered, key=lambda c: c[0])
        return True, best[0], best[1]
    return False, max_seen_ts, ""


_CODEX_RETRIES_RE = re.compile(r"\bretries=(\d+)\b")
_CODEX_SAMPLING_ERR_RE = re.compile(r"\bsampling_error=(.+)$")
_CODEX_CONN_ERR_RE = re.compile(r"\berror=(.+?)(?:\s+retry_delay=|$)")
_CODEX_RETRY_DELAY_RE = re.compile(r"\bretry_delay=(\d+(?:\.\d+)?)s\b")


def default_codex_log_dir(paths: AppPaths) -> Path:
    return _resolve_user_home_from_paths(paths) / ".codex"


def detect_recent_codex_retry_failure(
    codex_dir: Path | None,
    *,
    now: float | None = None,
    window_seconds: float = AGY_LOG_WINDOW_SECONDS,
    since_ts: float = 0.0,
) -> tuple[bool, float, str]:
    """扫描近期活跃的 `~/.codex/logs_*.sqlite` 尾部，检测 Codex 是否刚出现流式断连或发包重试失败。

    使用只读 URI 模式（`mode=ro`）与主键尾部窗口（`id > max(id) - 500`）做亚毫秒级查询，
    绝不阻塞或争用正在运行的 codex 进程写锁；若在失败事件之后已有新的 `stream_events_utils`
    成功事件，说明当前出口已恢复推流，不误切节点。
    """
    if codex_dir is None or not codex_dir.is_dir():
        return False, since_ts, ""
    import sqlite3

    ts_now = time.time() if now is None else now
    db_entries: list[tuple[float, str, Path]] = []
    try:
        raw_dbs = list(codex_dir.glob("logs_*.sqlite"))
    except OSError:
        return False, since_ts, ""
    for p in raw_dbs:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        db_entries.append((mtime, p.name, p))
    db_entries.sort(key=lambda item: (item[0], item[1]))
    dbs = [item[2] for item in db_entries]
    if not dbs:
        return False, since_ts, ""

    newest_success_ts = 0.0
    candidates: list[tuple[float, int, str]] = []

    for db_path in reversed(dbs[-2:]):
        try:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.5)
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT ts, ts_nanos, target, feedback_log_body FROM logs "
                    "WHERE id > (SELECT coalesce(max(id), 0) - 3000 FROM logs) "
                    "AND target IN ("
                    "'codex_core::responses_retry', "
                    "'codex_core::stream_events_utils', "
                    "'codex_api::endpoint::responses_websocket', "
                    "'codex_code_mode::timing', "
                    "'codex_http_client::client'"
                    ") "
                    "ORDER BY id DESC"
                )
                rows = cur.fetchall()
            finally:
                conn.close()
        except Exception:
            continue

        ws_fail_events: list[tuple[float, str]] = []
        for idx, (raw_ts, raw_nanos, target, body) in enumerate(rows):
            try:
                event_ts = float(raw_ts) + float(raw_nanos or 0) / 1_000_000_000.0
            except (TypeError, ValueError):
                continue
            text = str(body or "")
            if (
                target in ("codex_core::stream_events_utils", "codex_code_mode::timing")
                or (
                    target == "codex_api::endpoint::responses_websocket"
                    and "successfully connected" in text
                )
                or (
                    target == "codex_http_client::client"
                    and "Request completed" in text
                    and "status=200 OK" in text
                    and "/backend-api/codex/responses" in text
                )
            ):
                if event_ts > newest_success_ts:
                    newest_success_ts = event_ts
                continue
            if target == "codex_http_client::client":
                continue
            if (
                target == "codex_api::endpoint::responses_websocket"
                and "failed to connect to websocket:" in text
            ):
                if event_ts <= since_ts:
                    continue
                age = ts_now - event_ts
                if -5.0 <= age <= window_seconds:
                    ws_err = text.split(", url:", 1)[0].strip()
                    ws_fail_events.append((event_ts, ws_err))
                continue
            if target != "codex_core::responses_retry":
                continue
            text_lower = text.lower()
            if (
                "stream disconnected before completion" in text_lower
                and "error sending request" not in text_lower
                and "tls handshake" not in text_lower
            ):
                prev_ws_ok_ts: float | None = None
                prev_retry_ts: float | None = None
                for older_idx in range(idx + 1, min(len(rows), idx + 50)):
                    o_ts, o_nanos, o_target, o_body = rows[older_idx]
                    try:
                        older_event_ts = float(o_ts) + float(o_nanos or 0) / 1_000_000_000.0
                    except (TypeError, ValueError):
                        continue
                    o_text = str(o_body or "")
                    if (
                        o_target == "codex_api::endpoint::responses_websocket"
                        and "successfully connected" in o_text
                    ):
                        prev_ws_ok_ts = older_event_ts
                        break
                    if o_target == "codex_core::responses_retry":
                        prev_retry_ts = older_event_ts
                        break
                # 若 WebSocket 握手 (status=101) 成功后已持续等待 55~180s 才发生断流（如 360k+ 超大上下文非增量上传后
                # 模型长思考 / remote compaction v2 触发上游 72~81s 静默读超时 / 10054），说明代理节点本身连通性完全正常；
                # 盲目切流并 drop_connections 只会误杀所有并发会话与污染 1X 节点池。
                if (prev_ws_ok_ts is not None and 55.0 <= (event_ts - prev_ws_ok_ts) <= 180.0) or (
                    prev_retry_ts is not None and 65.0 <= (event_ts - prev_retry_ts) <= 180.0
                ):
                    break
            if event_ts <= since_ts:
                break
            age = ts_now - event_ts
            if not (-5.0 <= age <= window_seconds):
                continue
            if "stream connection failed" in text:
                m_err = _CODEX_CONN_ERR_RE.search(text)
                err_msg = m_err.group(1).strip() if m_err else "stream connection failed"
                m_delay = _CODEX_RETRY_DELAY_RE.search(text)
                if m_delay:
                    delay_s = float(m_delay.group(1))
                    if delay_s < 8.0:
                        retries_num = 1
                    elif delay_s < 18.0:
                        retries_num = 2
                    elif delay_s < 35.0:
                        retries_num = 3
                    else:
                        retries_num = 4
                else:
                    retries_num = 3
                if retries_num >= 2:
                    candidates.append((event_ts, retries_num, f"retries {retries_num}: {err_msg}"))
                    break
                continue
            m_ret = _CODEX_RETRIES_RE.search(text)
            retries_num = int(m_ret.group(1)) if m_ret else 1
            if retries_num >= 2:
                m_serr = _CODEX_SAMPLING_ERR_RE.search(text) or _CODEX_CONN_ERR_RE.search(text)
                err_msg = m_serr.group(1).strip() if m_serr else "stream disconnected"
                candidates.append((event_ts, retries_num, f"retries {retries_num}: {err_msg}"))
                break

        valid_ws_fails = [item for item in ws_fail_events if item[0] > newest_success_ts]
        if len(valid_ws_fails) >= 2:
            latest_ws_ts, latest_ws_err = max(valid_ws_fails, key=lambda item: item[0])
            ws_retries_num = max(3, min(5, len(valid_ws_fails)))
            candidates.append((latest_ws_ts, ws_retries_num, f"retries {ws_retries_num}: {latest_ws_err}"))

    max_seen_ts = max([since_ts] + [c[0] for c in candidates])
    triggered = [c for c in candidates if c[0] > newest_success_ts]
    if triggered:
        best = max(triggered, key=lambda c: (c[1], c[0]))
        return True, best[0], best[2]
    return False, max_seen_ts, ""
