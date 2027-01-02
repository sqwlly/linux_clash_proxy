"""Regression tests for the P0–P3 security, routing, AI-CLAUDE parity, concurrency, and Windows fixes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from cproxy.ai_registry import (
    AI_EGRESS_GROUPS,
    AI_MANAGED_GROUPS,
    default_group_for_profile,
    should_prefer_non_iepl,
)
from cproxy.backend.models import ProxyGroup
from cproxy.completion import _candidates
from cproxy.config import (
    advisory_file_lock,
    ai_claude_order_file,
    config_file,
    default_paths,
)
from cproxy.interactive import _windows_read_key
from cproxy.output import build_root_parser
from cproxy.services import bundle as bundle_mod
from cproxy.services import flush as flush_mod
from cproxy.services import h2_keepalive as h2_mod
from cproxy.services import prompt as prompt_mod
from cproxy.services import refresh as refresh_mod
from cproxy.services import traffic as traffic_mod
from cproxy.services import verge as verge_mod


def _make_paths(tmp_path: Path):
    paths = default_paths(tmp_path)
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    return paths


def test_render_verge_script_prevents_multipass_js_injection(tmp_path: Path):
    paths = _make_paths(tmp_path)
    poisoned = "const AI_MANUAL_PREFER = [];\u2028alert(1)"
    config_file(paths).write_text(
        yaml.safe_dump(
            {
                "ai-gemini-prefer": [poisoned],
                "ai-manual-prefer": ["US-01"],
                "ai-claude-prefer": ["SG-01"],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    rendered = verge_mod.render_verge_preprocess_script(paths)
    # Second replacement pass must NOT match inside the JSON string of AI_GEMINI_PREFER
    assert "\\u2028" in rendered
    assert 'const AI_MANUAL_PREFER = ["US-01"];' in rendered
    assert 'const AI_CLAUDE_PREFER = ["SG-01"];' in rendered
    # Only one top-level declaration of AI_MANUAL_PREFER at line start
    decl_lines = [line for line in rendered.splitlines() if line.startswith("const AI_MANUAL_PREFER =")]
    assert len(decl_lines) == 1


def test_verge_safe_profile_subpath_blocks_traversal(tmp_path: Path):
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    assert verge_mod._safe_profile_subpath(profiles_dir, "../evil.js") is None
    assert verge_mod._safe_profile_subpath(profiles_dir, "/etc/passwd") is None
    assert verge_mod._safe_profile_subpath(profiles_dir, "a/../../evil.js") is None
    safe = verge_mod._safe_profile_subpath(profiles_dir, "Script.js")
    assert safe == (profiles_dir / "Script.js").resolve()


def test_subscription_strip_keys_and_redirect_ssrf():
    for key in (
        "ai-claude-api-url",
        "verge-mode",
        "verge-dir",
        "external-controller-cors",
        "tls",
        "ai-gemini-prefer",
        "ai-manual-prefer",
        "ai-claude-prefer",
    ):
        assert key in refresh_mod.SUBSCRIPTION_STRIP_KEYS

    handler = refresh_mod._SafeSubscriptionRedirectHandler(allow_local=False)
    from urllib.request import Request

    req = Request("https://public.example.com/sub")
    with pytest.raises(ValueError):
        handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")
    with pytest.raises(ValueError):
        handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:9090/configs")
    with pytest.raises(ValueError):
        handler.redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data/")


def test_bundle_import_rejects_local_webhook_and_preserves_claude_order(tmp_path: Path):
    src = _make_paths(tmp_path / "src")
    dst = _make_paths(tmp_path / "dst")
    config_file(src).write_text("mixed-port: 7890\n", encoding="utf-8")
    ai_claude_order_file(src).write_text(json.dumps(["JP-01", "SG-01"]), encoding="utf-8")

    exported = bundle_mod.export_bundle(src)
    assert exported["ai_claude_order"] == ["JP-01", "SG-01"]

    bad_bundle = tmp_path / "bad-bundle.json"
    exported["notify"] = {"webhook_url": "http://127.0.0.1:8080/hook", "events": ["switch"]}
    bad_bundle.write_text(json.dumps(exported, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="本机|内网"):
        bundle_mod.import_bundle(dst, bad_bundle)

    exported.pop("notify")
    ok_bundle = tmp_path / "ok-bundle.json"
    ok_bundle.write_text(json.dumps(exported, ensure_ascii=False), encoding="utf-8")
    summary = bundle_mod.import_bundle(dst, ok_bundle)
    assert summary["orders_restored"] is True
    assert json.loads(ai_claude_order_file(dst).read_text(encoding="utf-8")) == ["JP-01", "SG-01"]


def test_h2_keepalive_rejects_non_allowlisted_connect_and_has_ca_name_constraints(tmp_path: Path):
    # 1. Verify CA certificate carries critical NameConstraints limiting to AI domains
    from cryptography import x509

    tls_dir = tmp_path / "tls"
    ca_crt, _leaf_crt, _leaf_key, _ = h2_mod.ensure_local_ca_and_leaf_cert(tls_dir, install_system_trust=False)
    ca_cert = x509.load_pem_x509_certificate(ca_crt.read_bytes())
    nc_ext = ca_cert.extensions.get_extension_for_class(x509.NameConstraints)
    assert nc_ext.critical is True
    permitted = {name.value for name in (nc_ext.value.permitted_subtrees or [])}
    assert set(h2_mod.CA_PERMITTED_DNS_SUBTREES).issubset(permitted)

    # 2. Verify CONNECT to non-allowlisted host or non-443 port returns 403 Forbidden
    async def _check_connect_acl() -> None:
        proxy = h2_mod.H2KeepaliveProxy(
            listen_host="127.0.0.1",
            listen_port=0,
            upstream_host="127.0.0.1",
            upstream_port=1,
            tls_dir=tls_dir,
            install_system_trust=False,
        )
        server = await asyncio.start_server(proxy.handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            for req in (
                b"CONNECT evil.example.com:443 HTTP/1.1\r\nHost: evil.example.com:443\r\n\r\n",
                b"CONNECT api.anthropic.com:8443 HTTP/1.1\r\nHost: api.anthropic.com:8443\r\n\r\n",
                b"CONNECT cp.cloudflare.com:443 HTTP/1.1\r\nHost: cp.cloudflare.com:443\r\n\r\n",
                b"CONNECT evil.example.com:80 HTTP/1.1\r\nHost: evil.example.com:80\r\n\r\n",
            ):
                r, w = await asyncio.open_connection("127.0.0.1", port)
                w.write(req)
                await w.drain()
                resp = await asyncio.wait_for(r.read(256), timeout=3.0)
                w.close()
                await w.wait_closed()
                assert resp.startswith(b"HTTP/1.1 403 Forbidden")
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(_check_connect_acl())


def test_h2_keepalive_serves_mihomo_connect_generate204_locally_without_upstream(tmp_path: Path):
    """验证 mihomo `type: http` 出站的 `CONNECT cp.cloudflare.com:80` + 双次 `HEAD /generate_204`
    （unified-delay）在本地零上游拨号直接返回 204，且隧道内拒绝非 generate_204 路径。
    """
    tls_dir = tmp_path / "tls"
    h2_mod.ensure_local_ca_and_leaf_cert(tls_dir, install_system_trust=False)

    async def _check() -> None:
        # upstream_port=1 不可达，证明探活完全在本地闭环、绝不依赖 mihomo / CyberGuard 上游
        proxy = h2_mod.H2KeepaliveProxy(
            listen_host="127.0.0.1",
            listen_port=0,
            upstream_host="127.0.0.1",
            upstream_port=1,
            tls_dir=tls_dir,
            install_system_trust=False,
        )
        server = await asyncio.start_server(proxy.handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            # 1. mihomo unified-delay: CONNECT cp.cloudflare.com:80 后连续两次 HEAD /generate_204
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(
                b"CONNECT cp.cloudflare.com:80 HTTP/1.1\r\n"
                b"Host: cp.cloudflare.com:80\r\n"
                b"Proxy-Connection: Keep-Alive\r\n\r\n"
            )
            await w.drain()
            est = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=3.0)
            assert est.startswith(b"HTTP/1.1 200 Connection Established")

            for _ in range(2):
                w.write(b"HEAD /generate_204 HTTP/1.1\r\nHost: cp.cloudflare.com\r\n\r\n")
                await w.drain()
                resp = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=3.0)
                assert resp.startswith(b"HTTP/1.1 204 No Content")
            w.close()
            await w.wait_closed()

            # 2. 隧道内非 generate_204 路径必须返回 403 Forbidden（不得放行或拨号上游）
            r2, w2 = await asyncio.open_connection("127.0.0.1", port)
            w2.write(b"CONNECT cp.cloudflare.com:80 HTTP/1.1\r\nHost: cp.cloudflare.com:80\r\n\r\n")
            await w2.drain()
            est2 = await asyncio.wait_for(r2.readuntil(b"\r\n\r\n"), timeout=3.0)
            assert est2.startswith(b"HTTP/1.1 200 Connection Established")

            w2.write(b"GET /admin HTTP/1.1\r\nHost: cp.cloudflare.com\r\n\r\n")
            await w2.drain()
            resp2 = await asyncio.wait_for(r2.readuntil(b"\r\n\r\n"), timeout=3.0)
            assert resp2.startswith(b"HTTP/1.1 403 Forbidden")
            w2.close()
            await w2.wait_closed()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(_check())


def test_status_telemetry_detects_h2_keepalive_bypass_state(tmp_path: Path, monkeypatch):
    from cproxy.backend.models import ProxyGroup
    from cproxy.services.telemetry import collect_ai_egress_deep_status

    paths = _make_paths(tmp_path)
    monkeypatch.setattr(h2_mod, "is_h2_keepalive_running", lambda *_a, **_kw: True)
    monkeypatch.setattr(h2_mod, "load_h2_keepalive_stats", lambda *_a, **_kw: {"h2_sessions": 5, "pings_sent": 10})
    monkeypatch.setattr("cproxy.services.telemetry.APIBackend.get_connections", lambda self: {"connections": []})

    base_groups = {
        "AI-GEMINI": ProxyGroup(name="AI-GEMINI", type="Fallback", current="DE-01", candidates=["DE-01", "UK-01"]),
    }

    bypassed_groups = {
        **base_groups,
        "AI-GEMINI-KEEPALIVE": ProxyGroup(
            name="AI-GEMINI-KEEPALIVE",
            type="Fallback",
            current="AI-GEMINI",
            candidates=["H2-KEEPALIVE", "AI-GEMINI"],
        ),
    }
    deep_bypassed = collect_ai_egress_deep_status(
        paths, groups_map=bypassed_groups, scheduler={"configured": False}
    )
    assert deep_bypassed["AI-GEMINI"]["h2_keepalive"]["bypassed"] is True
    assert deep_bypassed["AI-GEMINI"]["h2_keepalive"]["routed"] is False
    assert deep_bypassed["AI-GEMINI"]["h2_keepalive"]["routed_target"] == "AI-GEMINI"

    routed_groups = {
        **base_groups,
        "AI-GEMINI-KEEPALIVE": ProxyGroup(
            name="AI-GEMINI-KEEPALIVE",
            type="Fallback",
            current="H2-KEEPALIVE",
            candidates=["H2-KEEPALIVE", "AI-GEMINI"],
        ),
    }
    deep_routed = collect_ai_egress_deep_status(
        paths, groups_map=routed_groups, scheduler={"configured": False}
    )
    assert deep_routed["AI-GEMINI"]["h2_keepalive"]["bypassed"] is False
    assert deep_routed["AI-GEMINI"]["h2_keepalive"]["routed"] is True
    assert deep_routed["AI-GEMINI"]["h2_keepalive"]["routed_target"] == "H2-KEEPALIVE"


def test_status_truth_telemetry_pool_alive_default_egress_and_stopped_keepalive(
    tmp_path: Path, monkeypatch, capsys
):
    from cproxy import cli_render
    from cproxy.backend.models import ProxyGroup
    from cproxy.config import runtime_file
    from cproxy.services.telemetry import (
        collect_ai_egress_deep_status,
        collect_default_egress_status,
        collect_scheduler_telemetry,
    )

    paths = _make_paths(tmp_path)
    rt = runtime_file(paths)
    rt.parent.mkdir(parents=True, exist_ok=True)
    rt.write_text("rules:\n  - DOMAIN-SUFFIX,google.com,AI-GEMINI\n  - MATCH,CyberGuard\n", encoding="utf-8")

    # 1. 候选池真实 alive 计数 + 死节点踢出首选备选 + 默认出口 MATCH 链路离线检出
    groups = {
        "AI-MANUAL": ProxyGroup(
            name="AI-MANUAL",
            type="Fallback",
            current="US-01",
            candidates=["US-01", "DEAD-01", "UK-01"],
            alive=True,
        ),
        "AI-GEMINI": ProxyGroup(
            name="AI-GEMINI",
            type="Fallback",
            current="DE-01",
            candidates=["DE-01", "DEAD-02"],
            alive=True,
        ),
        "AI-CLAUDE": ProxyGroup(
            name="AI-CLAUDE",
            type="Fallback",
            current="FR-01",
            candidates=["FR-01"],
            alive=True,
        ),
        "AI-MANUAL-KEEPALIVE": ProxyGroup(
            name="AI-MANUAL-KEEPALIVE",
            type="Fallback",
            current="H2-KEEPALIVE",
            candidates=["H2-KEEPALIVE", "AI-MANUAL"],
        ),
        "AI-GEMINI-KEEPALIVE": ProxyGroup(
            name="AI-GEMINI-KEEPALIVE",
            type="Fallback",
            current="H2-KEEPALIVE",
            candidates=["H2-KEEPALIVE", "AI-GEMINI"],
        ),
        "AI-CLAUDE-KEEPALIVE": ProxyGroup(
            name="AI-CLAUDE-KEEPALIVE",
            type="Fallback",
            current="AI-CLAUDE",  # 模拟单通道被旁路
            candidates=["H2-KEEPALIVE", "AI-CLAUDE"],
        ),
        "US-01": ProxyGroup(name="US-01", type="Vless", current="-", candidates=[], alive=True, delay=180),
        "UK-01": ProxyGroup(name="UK-01", type="Vless", current="-", candidates=[], alive=True, delay=210),
        "DE-01": ProxyGroup(name="DE-01", type="Trojan", current="-", candidates=[], alive=True, delay=230),
        "FR-01": ProxyGroup(name="FR-01", type="Vless", current="-", candidates=[], alive=True, delay=240),
        "DEAD-01": ProxyGroup(name="DEAD-01", type="Vless", current="-", candidates=[], alive=False, delay=None),
        "DEAD-02": ProxyGroup(name="DEAD-02", type="Vless", current="-", candidates=[], alive=False, delay=None),
        "CyberGuard": ProxyGroup(
            name="CyberGuard", type="Selector", current="日本", candidates=["日本", "自动选择"], alive=True
        ),
        "日本": ProxyGroup(
            name="日本", type="Selector", current="JP-DEAD", candidates=["JP-DEAD", "JP-OK"], alive=True
        ),
        "JP-DEAD": ProxyGroup(name="JP-DEAD", type="Vless", current="-", candidates=[], alive=False, delay=None),
    }

    monkeypatch.setattr(h2_mod, "is_h2_keepalive_running", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        h2_mod,
        "load_h2_keepalive_stats",
        lambda *_a, **_kw: {"h2_sessions": 1200, "pings_sent": 3400, "active_sessions": 2, "updated_at": 1700000000.0},
    )

    sched = collect_scheduler_telemetry(paths, now=1700000010.0, groups_map=groups)
    h2_task = next(t for t in sched["tasks"] if t["name"] == "h2-keepalive")
    assert h2_task["interval"] == "常驻"
    assert h2_task["next_in_sec"] is None
    assert h2_task["degraded"] is True  # AI-CLAUDE-KEEPALIVE 被旁路
    assert "2/3" in h2_task["summary"]

    deep = collect_ai_egress_deep_status(paths, groups_map=groups, scheduler=sched, raw_connections=[])
    assert deep["AI-MANUAL"]["pool_size"] == 3
    assert deep["AI-MANUAL"]["dead_count"] == 1
    assert deep["AI-MANUAL"]["healthy_count"] == 2
    assert deep["AI-MANUAL"]["next_candidates"][0] == "UK-01"
    assert deep["AI-MANUAL"]["keepalive_state"] == "active"
    assert deep["AI-CLAUDE"]["keepalive_state"] == "bypassed"
    assert deep["AI-GEMINI"]["h2_keepalive"]["any_bypassed"] is True
    assert deep["AI-GEMINI"]["h2_keepalive"]["h2_ping_interval_sec"] == h2_mod.H2_PING_INTERVAL_SEC
    assert deep["AI-GEMINI"]["h2_keepalive"]["leaf_protocol"] == "Trojan"

    default_egress = collect_default_egress_status(
        paths,
        groups_map=groups,
        raw_connections=[{"chains": ["JP-DEAD", "日本", "CyberGuard"]}],
    )
    assert default_egress is not None
    assert default_egress["group"] == "CyberGuard"
    assert default_egress["leaf"] == "JP-DEAD"
    assert default_egress["switch_group"] == "日本"
    assert default_egress["alive"] is False
    assert default_egress["active_connections"] == 1

    # 2. 渲染检查：含默认出口离线、真实协议 TROJAN、不出现旧版硬编码 VLESS-WS / 94%
    monkeypatch.setenv("CPROXY_COLOR", "never")
    monkeypatch.setattr(cli_render, "_status_terminal_width", lambda: 120)
    cli_render._render_ai_egress_topology(deep, "AI-GEMINI -> DE-01 (230ms)", default_egress=default_egress)
    out = capsys.readouterr().out
    assert "默认出口" in out
    assert "✖ 离线" in out
    assert "CyberGuard → 日本" in out
    assert "TROJAN" in out
    assert "VLESS-WS" not in out
    assert "94%" not in out
    assert "AI-CLAUDE-KEEPALIVE→AI-CLAUDE" in out

    # 3. 窄终端 (<104 列) 自动降级为单行保活摘要且不崩溃
    monkeypatch.setattr(cli_render, "_status_terminal_width", lambda: 80)
    cli_render._render_ai_egress_topology(deep, "AI-GEMINI -> DE-01 (230ms)", default_egress=default_egress)
    narrow_out = capsys.readouterr().out
    assert "保活网关" in narrow_out
    assert "已被旁路" in narrow_out

    # 4. h2-keepalive 停机时不再静默消失，调度表标停用、egress 标 stopped
    monkeypatch.setattr(h2_mod, "is_h2_keepalive_running", lambda *_a, **_kw: False)
    sched_stopped = collect_scheduler_telemetry(paths, now=1700000010.0, groups_map=groups)
    h2_stopped = next(t for t in sched_stopped["tasks"] if t["name"] == "h2-keepalive")
    assert h2_stopped["active"] is False
    deep_stopped = collect_ai_egress_deep_status(paths, groups_map=groups, scheduler=sched_stopped, raw_connections=[])
    assert deep_stopped["AI-GEMINI"]["keepalive_state"] == "stopped"
    assert deep_stopped["AI-GEMINI"]["h2_keepalive"]["stopped"] is True


def test_ai_claude_registry_cli_defaults_completion_flush_traffic_and_prompt(tmp_path: Path, monkeypatch):
    # Registry & CLI defaults
    assert "AI-CLAUDE" in AI_EGRESS_GROUPS
    assert "AI-CLAUDE" in AI_MANAGED_GROUPS
    assert default_group_for_profile("claude") == "AI-CLAUDE"
    assert default_group_for_profile("gemini") == "AI-GEMINI"
    assert default_group_for_profile("codex") == "AI-MANUAL"
    assert should_prefer_non_iepl("AI-CLAUDE", "codex") is True
    assert should_prefer_non_iepl("AI-MANUAL", "claude") is True
    assert should_prefer_non_iepl("Proxy", "general") is False

    parser = build_root_parser()
    assert parser.parse_args(["ai-use", "claude"]).group is None
    assert parser.parse_args(["shadow-probe", "claude"]).group is None

    # Completion includes AI-CLAUDE and claude/gemini/ai flush targets
    paths = _make_paths(tmp_path)
    assert "claude" in _candidates(paths, ["cproxy", "flush", ""], 2)
    assert "gemini" in _candidates(paths, ["cproxy", "flush", ""], 2)

    # Traffic attributes api.anthropic.com keepalive to claude
    assert (
        traffic_mod._conn_process(
            {"metadata": {"host": "api.anthropic.com", "process": "python3"}, "chains": ["H2-KEEPALIVE", "AI-CLAUDE"]}
        )
        == "claude"
    )

    # Flush includes AI-CLAUDE
    assert "AI-CLAUDE" in flush_mod.AI_MANAGED_GROUPS

    # Prompt includes claude_node when present
    monkeypatch.setattr("cproxy.services.prompt.ProcessBackend.is_running", lambda self: True)
    monkeypatch.setattr(
        "cproxy.services.prompt.APIBackend.get_groups",
        lambda self, **kw: {
            "AI-MANUAL": ProxyGroup("AI-MANUAL", "Fallback", "🇺🇸美国 01", ["🇺🇸美国 01"]),
            "AI-CLAUDE": ProxyGroup("AI-CLAUDE", "Fallback", "🇸🇬新加坡 01", ["🇸🇬新加坡 01"]),
            "🇺🇸美国 01": ProxyGroup("🇺🇸美国 01", "VLESS", "-", []),
            "🇸🇬新加坡 01": ProxyGroup("🇸🇬新加坡 01", "VLESS", "-", []),
        },
    )
    snap = prompt_mod.collect_prompt_snapshot(paths)
    assert snap.claude_compact == "🇸🇬狮城01"
    assert "Cld:🇸🇬狮城01" in prompt_mod.format_prompt(snap, "full")
    assert "\t🇸🇬狮城01" in prompt_mod.format_prompt(snap, raw=True)

    # Refresh prune removes stale AI-CLAUDE order entries
    ai_claude_order_file(paths).write_text(json.dumps(["Alive-1", "Gone-2"]), encoding="utf-8")
    refresh_mod._prune_stale_ai_state(paths, {"proxies": [{"name": "Alive-1"}]})
    assert json.loads(ai_claude_order_file(paths).read_text(encoding="utf-8")) == ["Alive-1"]


def test_advisory_file_lock_blocks_concurrent_holder(tmp_path: Path):
    lock_file = tmp_path / "test.lock"
    with advisory_file_lock(lock_file, timeout=1.0):
        # On Windows msvcrt locks per-file-descriptor (same process second open blocks);
        # on POSIX flock locks per-open-file-description (second open also blocks).
        with pytest.raises(BlockingIOError):
            with advisory_file_lock(lock_file, nonblocking=True):
                pass


def test_windows_read_key_maps_arrows_and_special_keys(monkeypatch):
    from cproxy import interactive as interactive_mod

    keys = iter(["\xe0", "H", "\xe0", "P", "\x00", "G", "\xe0", "O", "\x08", "\x1b", "a"])
    fake_msvcrt = SimpleNamespace(getwch=lambda: next(keys))
    monkeypatch.setattr(interactive_mod.sys, "platform", "win32")
    monkeypatch.setattr(interactive_mod, "msvcrt", fake_msvcrt, raising=False)
    read = _windows_read_key()

    assert read() == "\x1b[A"  # Up
    assert read() == "\x1b[B"  # Down
    assert read() == "\x1b[H"  # Home
    assert read() == "\x1b[F"  # End
    assert read() == "\x08"  # Backspace (handled in _BACKSPACE_KEYS)
    assert read() == "\x1b"  # Escape
    assert read() == "a"


def test_api_backend_keepalive_reuses_tcp_connection_and_rejects_pipe(tmp_path: Path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from cproxy.backend.api import APIBackend, APIUnavailableError

    paths = _make_paths(tmp_path)

    # 1. Fail-closed on external-controller-pipe
    config_file(paths).write_text("external-controller-pipe: //./pipe/mihomo\n", encoding="utf-8")
    with pytest.raises(APIUnavailableError, match="external-controller-pipe"):
        APIBackend(paths).controller_url()

    # 2. Live HTTP/1.1 Keep-Alive server proves multiple requests reuse the same TCP connection
    accepted_peers: set[tuple[str, int]] = set()
    req_count = 0

    class _KeepAliveHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            nonlocal req_count
            req_count += 1
            accepted_peers.add(self.client_address)
            body = b'{"version":"1.19.0"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config_file(paths).write_text(f"external-controller: 127.0.0.1:{port}\n", encoding="utf-8")
        api = APIBackend(paths)
        try:
            for _ in range(5):
                assert api.version() == {"version": "1.19.0"}
            assert req_count == 5
            assert len(accepted_peers) == 1
        finally:
            api.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_security_hardening_cgnat_noncanonical_ipv4_cors_allow_lan_and_whitespace_secret(tmp_path: Path):
    from cproxy.security import is_private_or_loopback_host, validate_controller_security

    assert is_private_or_loopback_host("100.64.0.1") is True
    assert is_private_or_loopback_host("0x7f000001") is True
    assert is_private_or_loopback_host("2130706433") is True
    assert is_private_or_loopback_host("0177.0.0.1") is True
    assert is_private_or_loopback_host("8.8.8.8") is False

    paths = _make_paths(tmp_path)
    config_file(paths).parent.mkdir(parents=True, exist_ok=True)
    config_file(paths).write_text(
        yaml.safe_dump(
            {
                "external-controller": "127.0.0.1:9090",
                "secret": "   ",
                "allow-lan": True,
                "bind-address": "192.168.1.10",
                "external-controller-cors": {
                    "allow-origins": ["*"],
                    "allow-private-network": True,
                },
            }
        ),
        encoding="utf-8",
    )
    report = validate_controller_security(paths)
    codes = {i.code for i in report.issues}
    assert "missing-secret" in codes
    assert "allow-lan-unauthenticated" in codes
    assert "permissive-controller-cors" in codes


def test_refresh_sanitize_subscription_providers_blocks_traversal_and_private_urls():
    from cproxy.services.refresh import _sanitize_subscription_providers

    merged = {
        "rule-providers": {
            "bad_path": {"type": "file", "path": "./tls/cproxy-h2-ca.key"},
            "bad_escape": {"type": "file", "path": "../secret.yaml"},
            "bad_ssrf": {"type": "http", "url": "http://100.64.0.1/rules.yaml", "path": "./ruleset/x.yaml"},
            "good": {"type": "file", "path": "./ruleset/ok.yaml"},
        },
        "proxy-providers": {
            "existing": {"type": "file", "path": "./ruleset/hijack.yaml"},
        },
    }
    existing = {
        "proxy-providers": {
            "existing": {"type": "file", "path": "./providers/local.yaml"},
        }
    }
    _sanitize_subscription_providers(merged, existing)
    assert list(merged["rule-providers"].keys()) == ["good"]
    assert merged["proxy-providers"]["existing"]["path"] == "./providers/local.yaml"


def test_runtime_chinamax_no_resolve_stripe_removed_conflict_and_clearcut(tmp_path: Path):
    from cproxy.backend.runtime import CHINAMAX_RULE, RuntimeBackend, _is_ai_conflict_rule

    assert CHINAMAX_RULE == "RULE-SET,ChinaMax,DIRECT,no-resolve"
    chinamax = Path(__file__).resolve().parents[1] / "src" / "cproxy" / "data" / "ruleset" / "ChinaMax.yml"
    assert "DOMAIN-KEYWORD,stripe" not in chinamax.read_text(encoding="utf-8")
    assert _is_ai_conflict_rule("DOMAIN-SUFFIX,openai.com,PROXY,no-resolve") is True

    paths = _make_paths(tmp_path)
    config_file(paths).parent.mkdir(parents=True, exist_ok=True)
    config_file(paths).write_text(
        yaml.safe_dump(
            {
                "block-google-clearcut": False,
                "ai-manual-prefer": ["US"],
                "proxies": [
                    {
                        "name": "🇺🇸US-IEPL 01",
                        "type": "ss",
                        "server": "1.1.1.1",
                        "port": 443,
                        "cipher": "aes-128-gcm",
                        "password": "x",
                    },
                    {
                        "name": "🇺🇸US-1X 01",
                        "type": "ss",
                        "server": "1.1.1.2",
                        "port": 443,
                        "cipher": "aes-128-gcm",
                        "password": "x",
                    },
                    {
                        "name": "🇸🇬SG-1X 01",
                        "type": "ss",
                        "server": "2.2.2.1",
                        "port": 443,
                        "cipher": "aes-128-gcm",
                        "password": "x",
                    },
                ],
                "proxy-groups": [{"name": "PROXY", "type": "select", "proxies": ["🇺🇸US-IEPL 01", "🇺🇸US-1X 01"]}],
                "rules": ["RULE-SET,ChinaMax,DIRECT", "MATCH,PROXY"],
            }
        ),
        encoding="utf-8",
    )
    rt = RuntimeBackend(paths).render_runtime()
    data = yaml.safe_load(rt.read_text(encoding="utf-8"))
    assert "DOMAIN,play.googleapis.com,REJECT" not in data["rules"]
    assert "RULE-SET,ChinaMax,DIRECT,no-resolve" in data["rules"]
    assert "RULE-SET,ChinaMax,DIRECT" not in data["rules"]
    manual = next(g for g in data["proxy-groups"] if g["name"] == "AI-MANUAL")
    assert manual["proxies"].index("🇺🇸US-1X 01") < manual["proxies"].index("🇺🇸US-IEPL 01")


def test_verge_script_protection_const_injection_and_verge_dir_persist(tmp_path: Path):
    from cproxy.services.rules import add_custom_rule
    from cproxy.services.verge import (
        configured_verge_dir,
        init_verge_config,
        inject_verge_global_script,
        render_verge_preprocess_script,
    )

    verge_dir = tmp_path / "custom-verge"
    (verge_dir / "profiles").mkdir(parents=True)
    (verge_dir / "clash-verge.yaml").write_text("mixed-port: 7899\nexternal-controller: 127.0.0.1:9099\n", encoding="utf-8")
    (verge_dir / "profiles.yaml").write_text(
        yaml.safe_dump(
            {
                "current": "sub1",
                "chain": [],
                "items": [
                    {"uid": "sub1", "type": "remote", "option": {"script": "prof_js"}},
                    {"uid": "prof_js", "type": "script", "file": "profile-only.js"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (verge_dir / "profiles" / "profile-only.js").write_text("// keep me\n", encoding="utf-8")

    paths = _make_paths(tmp_path)
    init_verge_config(paths, verge_dir=verge_dir)
    assert configured_verge_dir(paths) == verge_dir

    cfg = yaml.safe_load(config_file(paths).read_text(encoding="utf-8"))
    cfg["max-ai-multiplier"] = 2.0
    cfg["verge-game-direct"] = True
    cfg["block-google-clearcut"] = False
    config_file(paths).write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    add_custom_rule(paths, "perplexity.ai", "ai")

    rendered = render_verge_preprocess_script(paths)
    assert "const MAX_AI_MULTIPLIER = 2.0;" in rendered
    assert "const ENABLE_GAME_DIRECT_RULES = true;" in rendered
    assert "const BLOCK_GOOGLE_CLEARCUT = false;" in rendered
    assert "DOMAIN-SUFFIX,perplexity.ai,AI-MANUAL" in rendered

    js_path, enabled = inject_verge_global_script(verge_dir, paths=paths)
    assert enabled is True
    assert js_path.name != "profile-only.js"
    assert (verge_dir / "profiles" / "profile-only.js").read_text(encoding="utf-8") == "// keep me\n"


def test_why_final_geoip_keepalive_chain_and_exact_host_process(tmp_path: Path, monkeypatch):
    from cproxy.backend.models import ProxyGroup
    from cproxy.services.why import explain_route

    paths = _make_paths(tmp_path)
    (paths.data_dir / "runtime.yaml").parent.mkdir(parents=True, exist_ok=True)
    (paths.data_dir / "runtime.yaml").write_text(
        yaml.safe_dump(
            {
                "rules": [
                    "AND,((DOMAIN,daily-cloudcode-pa.googleapis.com),(NETWORK,TCP)),AI-GEMINI-KEEPALIVE",
                    "PROCESS-NAME,codex.exe,AI-MANUAL",
                    "GEOIP,LAN,DIRECT,no-resolve",
                    "GEOIP,CN,DIRECT,no-resolve",
                    "FINAL,Proxy",
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "cproxy.services.why.APIBackend.get_groups",
        lambda self, **kw: {
            "AI-GEMINI-KEEPALIVE": ProxyGroup("AI-GEMINI-KEEPALIVE", "Fallback", "H2-KEEPALIVE", ["H2-KEEPALIVE", "AI-GEMINI"]),
            "H2-KEEPALIVE": ProxyGroup("H2-KEEPALIVE", "HTTP", "-", [], delay=2, alive=True),
            "AI-GEMINI": ProxyGroup("AI-GEMINI", "Fallback", "KR-01", ["KR-01"]),
            "KR-01": ProxyGroup("KR-01", "VLESS", "-", [], delay=120, alive=True),
            "Proxy": ProxyGroup("Proxy", "Selector", "JP-01", ["JP-01"]),
            "JP-01": ProxyGroup("JP-01", "VLESS", "-", [], delay=80, alive=True),
        },
    )
    # Only a child subdomain active connection exists; must NOT auto-adopt codex.exe for parent example.com
    monkeypatch.setattr(
        "cproxy.services.why.APIBackend.get_connections",
        lambda self: {"connections": [{"metadata": {"host": "sub.example.com", "process": "codex.exe"}, "chains": ["JP-01"]}]},
    )

    rep_ka = explain_route(paths, "daily-cloudcode-pa.googleapis.com")
    assert rep_ka.chain == ["AI-GEMINI-KEEPALIVE", "H2-KEEPALIVE", "AI-GEMINI", "KR-01"]
    assert rep_ka.exit_node == "KR-01"

    assert explain_route(paths, "192.168.1.5").policy_group == "DIRECT"
    assert explain_route(paths, "foo.cn").matched_rule == "FINAL,Proxy"
    assert explain_route(paths, "example.com").process is None


def test_doctor_and_benchmark_verge_mode_and_cli_json_contracts(tmp_path: Path, monkeypatch, capsys):
    from cproxy import cli
    from cproxy.completion import _values_for
    from cproxy.doctor import run_doctor
    from cproxy.services.benchmark import evaluate_providers
    from cproxy.services.rules import add_custom_rule

    paths = _make_paths(tmp_path)
    verge_dir = tmp_path / "verge"
    verge_dir.mkdir(parents=True)
    (verge_dir / "clash-verge.yaml").write_text(
        yaml.safe_dump({"proxies": [{"name": "🇺🇸US-1X", "type": "ss", "server": "1.1.1.1", "port": 443}]}),
        encoding="utf-8",
    )
    config_file(paths).parent.mkdir(parents=True, exist_ok=True)
    config_file(paths).write_text(
        yaml.safe_dump({"verge-mode": True, "verge-dir": str(verge_dir), "external-controller": "127.0.0.1:9097"}),
        encoding="utf-8",
    )
    monkeypatch.setattr("cproxy.doctor.APIBackend.version", lambda self: {"version": "1.19.0"})
    doc = run_doctor(paths)
    check_map = {c["name"]: c["status"] for c in doc["checks"]}
    assert check_map["Verge 运行配置"] == "正常"
    assert "GeoIP 数据" not in check_map

    monkeypatch.setattr("cproxy.services.benchmark.APIBackend.get_groups", lambda self, **kw: {})
    cards = evaluate_providers(paths)
    assert cards and cards[0].total_nodes == 1

    add_custom_rule(paths, "example.org", "ai")
    assert "example.org" in _values_for(paths, "rule-target", "rule", ["remove"])

    monkeypatch.setattr(cli, "default_paths", lambda: paths)
    assert cli.run(["tun", "status", "--apply"]) == 2
    assert cli.run(["security-check", "--json"]) in (0, 1)
    assert '"schema_version": 1' in capsys.readouterr().out

