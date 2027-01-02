from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ..ai_registry import (
    CLAUDE_KEEPALIVE_HOSTS,
    CLOUDCODE_KEEPALIVE_HOSTS,
    OPENAI_KEEPALIVE_HOSTS,
)
from ..backend.api import APIBackend
from ..config import AppPaths, traffic_db_file

DEFAULT_TOP = 15
SEEN_RETENTION = timedelta(hours=24)
SAMPLE_RETENTION_DAYS = 90

DIMENSIONS = ("node", "rule", "host", "process")

_DELETED_SUFFIX_RE = re.compile(r"\s+\(deleted\)$")
_AGY_OLD_BINARY_RE = re.compile(r"(^|[\\/])(agy(?:\.exe)?)\.\d+\.old$", re.IGNORECASE)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS traffic_samples (
    day TEXT NOT NULL,
    hour TEXT NOT NULL,
    chain TEXT NOT NULL,
    rule TEXT NOT NULL,
    host TEXT NOT NULL,
    download INTEGER NOT NULL,
    upload INTEGER NOT NULL,
    PRIMARY KEY (day, hour, chain, rule, host)
);
CREATE TABLE IF NOT EXISTS traffic_process_samples (
    day TEXT NOT NULL,
    hour TEXT NOT NULL,
    process TEXT NOT NULL,
    chain TEXT NOT NULL,
    download INTEGER NOT NULL,
    upload INTEGER NOT NULL,
    PRIMARY KEY (day, hour, process, chain)
);
CREATE TABLE IF NOT EXISTS connections_seen (
    id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    rule TEXT NOT NULL,
    chain TEXT NOT NULL,
    download INTEGER NOT NULL,
    upload INTEGER NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    process TEXT NOT NULL DEFAULT ''
);
"""


def _normalize_process_label(raw: str) -> str:
    """剥离内核 `(deleted)` 标记并将热更新产生的 `agy.<ts>.old` 归并回 `agy`。"""
    cleaned = _DELETED_SUFFIX_RE.sub("", raw.strip())
    cleaned = _AGY_OLD_BINARY_RE.sub(r"\1\2", cleaned)
    return cleaned or "-"


def _resolve_agy_process_label(connections: list[dict[str, Any]] | None = None) -> str:
    for conn in connections or []:
        chains = [str(x) for x in (conn.get("chains") or [])]
        if "H2-KEEPALIVE" in chains:
            meta = conn.get("metadata") or {}
            host = str(meta.get("host") or "").strip().lower()
            if host not in CLOUDCODE_KEEPALIVE_HOSTS:
                continue
            raw = str(meta.get("processPath") or meta.get("process") or "").strip()
            norm = _normalize_process_label(raw)
            if norm and norm != "-" and not any(k in norm.lower() for k in ("cproxy", "python")):
                return norm
    from pathlib import Path

    cand = Path.home() / ".local" / "bin" / "agy"
    if cand.exists():
        return str(cand)
    return "agy"


def _conn_process(conn: dict[str, Any], agy_label: str | None = None) -> str:
    metadata = conn.get("metadata") or {}
    process = str(metadata.get("processPath") or "").strip()
    if not process:
        process = str(metadata.get("process") or "").strip()
    label = _normalize_process_label(process)
    chains = [str(x) for x in (conn.get("chains") or [])]
    host = str(metadata.get("host") or "").strip().lower()
    if "H2-KEEPALIVE" in chains and any(k in label.lower() for k in ("cproxy", "python")):
        if host in CLOUDCODE_KEEPALIVE_HOSTS:
            return agy_label or _resolve_agy_process_label()
        if host in OPENAI_KEEPALIVE_HOSTS:
            return "codex"
        if host in CLAUDE_KEEPALIVE_HOSTS:
            return "claude"
    return label


@dataclass(frozen=True)
class TrafficRow:
    label: str
    download: int
    upload: int


@dataclass(frozen=True)
class ProcessTrafficRow:
    """按进程聚合的全量流量，附代理/直连拆分，用于回答“流量消耗在哪些进程”。"""

    label: str
    download: int
    upload: int
    proxy_download: int
    proxy_upload: int

    @property
    def total(self) -> int:
        return self.download + self.upload


@dataclass(frozen=True)
class ProcessTrafficReport:
    """按进程流量报表。

    ``total`` 是窗口内**所有进程**的合计，作为占比分母——不能用
    ``traffic_samples`` 的合计代替：进程归因上线时间晚于样本表，
    两者历史累计并不相等（实测差 ~24%），混用会让占比系统性低估。
    """

    rows: list[ProcessTrafficRow]
    total: int


@dataclass(frozen=True)
class CollectResult:
    connections: int
    download_delta: int
    upload_delta: int

    @property
    def total_delta(self) -> int:
        return self.download_delta + self.upload_delta


def format_bytes(size: int | float) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(value) < 1024:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TB"


# 链路是否走直连。mihomo 以字面量 DIRECT 表示直连出站；若某分组当前选中的节点就是
# DIRECT，链路形如 "Group -> ... -> DIRECT"，该流量同样不经代理，所以判据是
# **链路末端动作**为 DIRECT。使用 SQLite 区分大小写的 GLOB 避免把名为 "Direct" 的代理误判为直连。
_DIRECT_CHAIN = "(chain = 'DIRECT' OR chain GLOB '* -> DIRECT')"

# 按进程聚合全量流量并拆出代理部分。不做直连过滤：直连常占绝大多数，
# 只统计代理会漏掉主要消耗方（“仅代理”视角改由 proxy_* 两列体现）。
# grand_total 用窗口函数在同一次查询里取全量合计，作为占比分母（SQLite ≥ 3.25）。
_PROCESS_BREAKDOWN_SQL = f"""
SELECT process AS label,
       SUM(download) AS download,
       SUM(upload) AS upload,
       SUM(CASE WHEN NOT {_DIRECT_CHAIN} THEN download ELSE 0 END) AS proxy_download,
       SUM(CASE WHEN NOT {_DIRECT_CHAIN} THEN upload ELSE 0 END) AS proxy_upload,
       SUM(SUM(download) + SUM(upload)) OVER () AS grand_total
FROM traffic_process_samples
WHERE day >= ? AND day <= ?
GROUP BY process
ORDER BY (SUM(download) + SUM(upload)) DESC
LIMIT ?
"""


def _process_breakdown(
    db: sqlite3.Connection,
    since: str,
    until: str,
    top: int,
) -> ProcessTrafficReport:
    rows = db.execute(_PROCESS_BREAKDOWN_SQL, (since, until, top)).fetchall()
    return ProcessTrafficReport(
        rows=[
            ProcessTrafficRow(
                label=str(row["label"]),
                download=int(row["download"]),
                upload=int(row["upload"]),
                proxy_download=int(row["proxy_download"]),
                proxy_upload=int(row["proxy_upload"]),
            )
            for row in rows
        ],
        total=int(rows[0]["grand_total"]) if rows else 0,
    )


def _conn_label(conn: dict[str, Any]) -> tuple[str, str, str]:
    metadata = conn.get("metadata") or {}
    host = str(metadata.get("host") or metadata.get("sniffHost") or "").strip()
    if not host:
        host = str(metadata.get("destinationIP") or "").strip()
    host = host or "-"
    rule = str(conn.get("rule") or "").strip()
    payload = str(conn.get("rulePayload") or "").strip()
    if rule and payload:
        rule = f"{rule}({payload})"
    rule = rule or "-"
    chains = [str(item) for item in (conn.get("chains") or []) if str(item)]
    chain = " -> ".join(reversed(chains)) if chains else "-"
    return chain, rule, host


class TrafficService:
    def __init__(self, paths: AppPaths):
        self.paths = paths
        self.api = APIBackend(paths)

    def _connect(self) -> sqlite3.Connection:
        db_path = traffic_db_file(self.paths)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        if os.name != "nt":
            for suffix in ("", "-wal", "-shm"):
                sidecar = db_path.parent / f"{db_path.name}{suffix}"
                if sidecar.exists():
                    try:
                        os.chmod(sidecar, 0o600)
                    except OSError:
                        pass
        try:
            mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            current_mode = str(mode_row[0]).lower() if mode_row else ""
            if current_mode != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=10000")
        except sqlite3.Error:
            pass
        existing_tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('traffic_samples', 'traffic_process_samples', 'connections_seen')"
            )
        }
        if len(existing_tables) < 3:
            conn.executescript(_SCHEMA)
        # 旧库迁移：connections_seen 补 process 列（并发启动时容忍已由对端先加列）
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(connections_seen)")}
        if "process" not in columns:
            try:
                conn.execute("ALTER TABLE connections_seen ADD COLUMN process TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
        return conn

    @staticmethod
    def _merge_legacy_agy_rows(db: sqlite3.Connection, canonical_agy: str) -> None:
        if not canonical_agy or canonical_agy == "agy":
            return
        rows_to_merge = db.execute(
            "SELECT day, hour, chain, download, upload FROM traffic_process_samples WHERE process = 'agy'"
        ).fetchall()
        if not rows_to_merge:
            return
        for r in rows_to_merge:
            db.execute(
                """
                INSERT INTO traffic_process_samples (day, hour, process, chain, download, upload)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (day, hour, process, chain) DO UPDATE SET
                    download = download + excluded.download,
                    upload = upload + excluded.upload
                """,
                (r["day"], r["hour"], canonical_agy, r["chain"], r["download"], r["upload"]),
            )
        db.execute("DELETE FROM traffic_process_samples WHERE process = 'agy'")

    def collect(self) -> CollectResult:
        payload = self.api.get_connections()
        connections = payload.get("connections") or []
        agy_label = _resolve_agy_process_label(connections)
        now = datetime.now().astimezone()
        day = now.strftime("%Y-%m-%d")
        hour = now.strftime("%H")
        now_text = now.astimezone(UTC).isoformat(timespec="seconds")

        with closing(self._connect()) as db:
            # 使用 BEGIN IMMEDIATE 在事务起点即获取写锁，避免 WAL 下多进程并发 collect()
            # 先读后升级写锁直接报 `database is locked`（跳过 busy_timeout 等待）
            db.isolation_level = None
            db.execute("BEGIN IMMEDIATE")
            try:
                self._merge_legacy_agy_rows(db, agy_label)
                seen = {
                    row["id"]: row
                    for row in db.execute("SELECT * FROM connections_seen")
                }
                download_delta = 0
                upload_delta = 0
                active_ids: set[str] = set()

                for conn in connections:
                    conn_id = str(conn.get("id") or "")
                    if not conn_id:
                        continue
                    active_ids.add(conn_id)
                    chain, rule, host = _conn_label(conn)
                    if chain == "H2-KEEPALIVE" or "H2-KEEPALIVE" in (conn.get("chains") or []):
                        continue
                    download = int(conn.get("download") or 0)
                    upload = int(conn.get("upload") or 0)
                    previous = seen.get(conn_id)
                    if previous is not None:
                        delta_download = max(0, download - int(previous["download"]))
                        delta_upload = max(0, upload - int(previous["upload"]))
                    else:
                        delta_download = download
                        delta_upload = upload
                    download_delta += delta_download
                    upload_delta += delta_upload

                    db.execute(
                        """
                        INSERT INTO traffic_samples (day, hour, chain, rule, host, download, upload)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (day, hour, chain, rule, host) DO UPDATE SET
                            download = download + excluded.download,
                            upload = upload + excluded.upload
                        """,
                        (day, hour, chain, rule, host, delta_download, delta_upload),
                    )
                    process = _conn_process(conn, agy_label=agy_label)
                    db.execute(
                        """
                        INSERT INTO traffic_process_samples (day, hour, process, chain, download, upload)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT (day, hour, process, chain) DO UPDATE SET
                            download = download + excluded.download,
                            upload = upload + excluded.upload
                        """,
                        (day, hour, process, chain, delta_download, delta_upload),
                    )
                    db.execute(
                        """
                        INSERT INTO connections_seen
                            (id, host, rule, chain, download, upload, first_seen, last_seen, process)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (id) DO UPDATE SET
                            host = excluded.host,
                            rule = excluded.rule,
                            chain = excluded.chain,
                            download = MAX(connections_seen.download, excluded.download),
                            upload = MAX(connections_seen.upload, excluded.upload),
                            last_seen = excluded.last_seen,
                            process = excluded.process
                        """,
                        (conn_id, host, rule, chain, download, upload, now_text, now_text, process),
                    )

                closed_ids = sorted(set(seen) - active_ids)
                if closed_ids:
                    chunk_size = 500
                    for offset in range(0, len(closed_ids), chunk_size):
                        batch = closed_ids[offset : offset + chunk_size]
                        placeholders = ",".join("?" for _ in batch)
                        db.execute(
                            f"DELETE FROM connections_seen WHERE id IN ({placeholders})",
                            tuple(batch),
                        )
                cutoff = (now - SEEN_RETENTION).astimezone(UTC).isoformat(timespec="seconds")
                db.execute("DELETE FROM connections_seen WHERE last_seen < ?", (cutoff,))
                db.execute(
                    "DELETE FROM traffic_samples WHERE day < ?",
                    ((now - timedelta(days=SAMPLE_RETENTION_DAYS)).strftime("%Y-%m-%d"),),
                )
                db.execute(
                    "DELETE FROM traffic_process_samples WHERE day < ?",
                    ((now - timedelta(days=SAMPLE_RETENTION_DAYS)).strftime("%Y-%m-%d"),),
                )
                db.execute("COMMIT")
            except BaseException:
                try:
                    db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

        return CollectResult(
            connections=len(connections),
            download_delta=download_delta,
            upload_delta=upload_delta,
        )

    def report(
        self,
        days: int = 1,
        dimension: str | None = None,
        top: int = DEFAULT_TOP,
    ) -> dict[str, Any]:
        days = max(1, days)
        top = max(1, top)
        now = datetime.now().astimezone()
        since = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        until = now.strftime("%Y-%m-%d")

        with closing(self._connect()) as db:
            dimensions: dict[str, list[TrafficRow]] = {}
            wanted = [dimension] if dimension in DIMENSIONS else list(DIMENSIONS)
            for name in wanted:
                dimensions[name] = self._dimension_rows(db, name, since, until, top)
            daily = [
                TrafficRow(row["day"], int(row["download"]), int(row["upload"]))
                for row in db.execute(
                    """
                    SELECT day, SUM(download) AS download, SUM(upload) AS upload
                    FROM traffic_samples
                    WHERE day >= ? AND day <= ?
                    GROUP BY day ORDER BY day
                    """,
                    (since, until),
                )
            ]
            totals = db.execute(
                """
                SELECT COALESCE(SUM(download), 0) AS download, COALESCE(SUM(upload), 0) AS upload
                FROM traffic_samples
                WHERE day >= ? AND day <= ?
                """,
                (since, until),
            ).fetchone()

        return {
            "since": since,
            "until": until,
            "days": days,
            "total_download": int(totals["download"]),
            "total_upload": int(totals["upload"]),
            "dimensions": dimensions,
            "daily": daily,
        }

    def audit(
        self,
        days: int = 1,
        top: int = DEFAULT_TOP,
    ) -> dict[str, Any]:
        """代理流量审计：区分走代理与直连的流量，并列出走代理的目标主机明细。

        进程维度不在这里返回——调用方改用 :meth:`process_breakdown`，其口径为
        “全量 + 代理拆分”，与 status 面板一致。
        """
        days = max(1, days)
        top = max(1, top)
        now = datetime.now().astimezone()
        since = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        until = now.strftime("%Y-%m-%d")

        with closing(self._connect()) as db:
            rows = db.execute(
                f"""
                SELECT host AS label, SUM(download) AS download, SUM(upload) AS upload
                FROM traffic_samples
                WHERE day >= ? AND day <= ? AND NOT {_DIRECT_CHAIN}
                GROUP BY host ORDER BY (SUM(download) + SUM(upload)) DESC LIMIT ?
                """,
                (since, until, top),
            ).fetchall()
            totals = db.execute(
                f"""
                SELECT
                    COALESCE(SUM(CASE WHEN NOT {_DIRECT_CHAIN} THEN download ELSE 0 END), 0) AS p_down,
                    COALESCE(SUM(CASE WHEN NOT {_DIRECT_CHAIN} THEN upload ELSE 0 END), 0) AS p_up,
                    COALESCE(SUM(CASE WHEN {_DIRECT_CHAIN} THEN download ELSE 0 END), 0) AS d_down,
                    COALESCE(SUM(CASE WHEN {_DIRECT_CHAIN} THEN upload ELSE 0 END), 0) AS d_up
                FROM traffic_samples
                WHERE day >= ? AND day <= ?
                """,
                (since, until),
            ).fetchone()

        return {
            "since": since,
            "until": until,
            "proxy_download": int(totals["p_down"]),
            "proxy_upload": int(totals["p_up"]),
            "direct_download": int(totals["d_down"]),
            "direct_upload": int(totals["d_up"]),
            "rows": [
                TrafficRow(str(row["label"]), int(row["download"]), int(row["upload"]))
                for row in rows
            ],
        }

    def process_breakdown(
        self,
        days: int = 1,
        top: int = DEFAULT_TOP,
    ) -> ProcessTrafficReport:
        """按进程聚合全量流量，并拆出其中走代理的部分。

        不过滤 DIRECT 链路：直连常占绝大多数（实测 ~92%），只看代理会漏掉主要消耗方；
        直连量由 ``download - proxy_download`` 等派生（直连是总量的子集，恒非负）。
        """
        days = max(1, days)
        top = max(1, top)
        now = datetime.now().astimezone()
        since = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        until = now.strftime("%Y-%m-%d")

        with closing(self._connect()) as db:
            return _process_breakdown(db, since, until, top)

    def _dimension_rows(
        self,
        db: sqlite3.Connection,
        dimension: str,
        since: str,
        until: str,
        top: int,
    ) -> list[TrafficRow]:
        if dimension == "process":
            rows = db.execute(
                """
                SELECT process AS label, SUM(download) AS download, SUM(upload) AS upload
                FROM traffic_process_samples
                WHERE day >= ? AND day <= ?
                GROUP BY process
                ORDER BY (SUM(download) + SUM(upload)) DESC
                LIMIT ?
                """,
                (since, until, top),
            )
            return [
                TrafficRow(str(row["label"]), int(row["download"]), int(row["upload"]))
                for row in rows
            ]
        column = {
            "node": "chain",
            "rule": "rule",
            "host": "host",
        }[dimension]
        rows = db.execute(
            f"""
            SELECT {column} AS label, SUM(download) AS download, SUM(upload) AS upload
            FROM traffic_samples
            WHERE day >= ? AND day <= ?
            GROUP BY {column}
            ORDER BY (SUM(download) + SUM(upload)) DESC
            LIMIT ?
            """,
            (since, until, top),
        )
        return [
            TrafficRow(str(row["label"]), int(row["download"]), int(row["upload"]))
            for row in rows
        ]
