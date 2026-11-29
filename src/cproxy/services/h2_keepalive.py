from __future__ import annotations

import asyncio
import http
import ipaddress
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_KEEPALIVE_HOST = "127.0.0.1"
DEFAULT_KEEPALIVE_PORT = 7895
DEFAULT_UPSTREAM_PROXY_HOST = "127.0.0.1"
DEFAULT_UPSTREAM_PROXY_PORT = 7890
CLOUDCODE_HOST = "daily-cloudcode-pa.googleapis.com"
ANTHROPIC_API_HOST = "api.anthropic.com"
H1_TO_H2_HOSTS = frozenset(
    {
        CLOUDCODE_HOST,
        "aicode.googleapis.com",
        ANTHROPIC_API_HOST,
    }
)
KEEPALIVE_HOSTS = frozenset(
    {
        CLOUDCODE_HOST,
        "aicode.googleapis.com",
        "chatgpt.com",
        "ws.chatgpt.com",
        "api.openai.com",
        ANTHROPIC_API_HOST,
    }
)
LEAF_CERT_SANS = (
    CLOUDCODE_HOST,
    "*.googleapis.com",
    "chatgpt.com",
    "*.chatgpt.com",
    "openai.com",
    "*.openai.com",
    ANTHROPIC_API_HOST,
    "*.anthropic.com",
)
LEAF_SAN_VERSION = "v3:googleapis+chatgpt+openai+anthropic"
CA_COMMON_NAME = "cproxy Local H2 Keepalive CA"
# 上游 Cloudflare 按 TLS 指纹挑战。stdlib OpenSSL 会得到 Cf-Mitigated，
# 同一出口上完整 Chrome 指纹可以到达源站（401，缺登录态）。
_UPSTREAM_CHROME_FINGERPRINT = "chrome:stable"

H2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
H2_MAX_FRAME_PAYLOAD_BYTES = 1024 * 1024
_MAX_H1_TRAILER_BYTES = 65536
STATS_FLUSH_INTERVAL_SEC = 0.25
PING_INTERVAL_SEC = 4.5
H2_PING_INTERVAL_SEC = 25.0
H2_MAX_PINGS_WITHOUT_DATA = 18
H2_MAX_IDLE_PINGS = 4
SSE_DOWNSTREAM_KEEPALIVE_SEC = 45.0
WS_IDLE_PING_INTERVAL_SEC = 35.0
WS_PRE_REPLY_TURN_TIMEOUT_SEC = 600.0
WS_POST_REPLY_TURN_TIMEOUT_SEC = 180.0

_SYSTEM_CA_ANCHOR_PATHS = (
    Path("/etc/pki/ca-trust/source/anchors/cproxy-h2-ca.crt"),
    Path("/usr/local/share/ca-certificates/cproxy-h2-ca.crt"),
)

_WS_TERMINAL_EVENT_MARKERS = (
    b'"response.completed"',
    b'"response.failed"',
    b'"response.incomplete"',
    b'"response.cancelled"',
    b'"type":"error"',
    b'"type": "error"',
)

_SS_AGY_RE = re.compile(r'users:\(\("agy[^"]*",pid=(\d+),')
_SS_LASTSND_RE = re.compile(r"\blastsnd:(\d+)\b")
_SS_BYTES_RCV_RE = re.compile(r"\bbytes_received:(\d+)\b")
_SS_BYTES_SENT_RE = re.compile(r"\bbytes_sent:(\d+)\b")


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            if sys.platform != "win32":
                os.fchmod(fh.fileno(), mode)
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def is_windows_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _is_posix_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return bool(callable(geteuid) and geteuid() == 0)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == 259
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def is_local_ca_trusted(ca_crt: Path) -> bool:
    """检查本地保活 Root CA 是否已被当前操作系统根证书库信任（零弹窗只读检查）。"""
    if not ca_crt.is_file():
        return False
    try:
        target_der = ssl.PEM_cert_to_DER_cert(ca_crt.read_text(encoding="utf-8"))
    except Exception:
        return False

    if sys.platform == "win32" and hasattr(ssl, "enum_certificates"):
        try:
            for der_bytes, encoding_type, _trust in ssl.enum_certificates("ROOT"):
                if encoding_type == "x509_asn" and der_bytes == target_der:
                    return True
        except Exception:
            pass
        return False

    for anchor in _SYSTEM_CA_ANCHOR_PATHS:
        try:
            if anchor.is_file() and ssl.PEM_cert_to_DER_cert(anchor.read_text(encoding="utf-8")) == target_der:
                return True
        except Exception:
            continue
    return (ca_crt.parent / "ca-trust.installed").is_file()


def _win_no_window_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            return {"creationflags": flags}
    return {}


def _leaf_cert_needs_renewal(leaf_crt: Path, san_marker: Path) -> bool:
    if not leaf_crt.is_file() or not san_marker.is_file():
        return True
    try:
        if san_marker.read_text(encoding="utf-8").strip() != LEAF_SAN_VERSION:
            return True
    except OSError:
        return True
    try:
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(leaf_crt.read_bytes())
        not_after = getattr(cert, "not_valid_after_utc", None)
        if not_after is None:
            not_after = cert.not_valid_after.replace(tzinfo=timezone.utc)
        return (not_after - datetime.now(timezone.utc)) < timedelta(days=30)
    except ImportError:
        pass
    except Exception:
        return True
    try:
        proc = subprocess.run(
            ["openssl", "x509", "-checkend", str(30 * 86400), "-noout", "-in", str(leaf_crt)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            **_win_no_window_kwargs(),
        )
        return proc.returncode != 0
    except Exception:
        return False


def _generate_certs_with_cryptography(
    ca_key_path: Path,
    ca_crt_path: Path,
    leaf_key_path: Path,
    leaf_crt_path: Path,
    *,
    need_ca: bool,
    need_leaf: bool,
) -> bool:
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    except Exception:
        return False

    now = datetime.now(timezone.utc)
    ca_priv: Any
    if need_ca:
        ca_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME)])
        ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_priv.public_key())
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_name)
            .issuer_name(ca_name)
            .public_key(ca_priv.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(ca_ski, critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
            .sign(private_key=ca_priv, algorithm=hashes.SHA256())
        )
        _atomic_write_bytes(
            ca_key_path,
            ca_priv.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            ),
            mode=0o600,
        )
        _atomic_write_bytes(ca_crt_path, ca_cert.public_bytes(serialization.Encoding.PEM), mode=0o644)
    else:
        ca_priv = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
        ca_cert = x509.load_pem_x509_certificate(ca_crt_path.read_bytes())

    if need_leaf:
        leaf_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CLOUDCODE_HOST)])
        leaf_ski = x509.SubjectKeyIdentifier.from_public_key(leaf_priv.public_key())
        try:
            ca_ski_ext = ca_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
            aki = x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski_ext)
        except Exception:
            aki = x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_priv.public_key())

        leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(leaf_name)
            .issuer_name(ca_cert.subject)
            .public_key(leaf_priv.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=True,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in LEAF_CERT_SANS]), critical=False)
            .add_extension(leaf_ski, critical=False)
            .add_extension(aki, critical=False)
            .sign(private_key=ca_priv, algorithm=hashes.SHA256())
        )
        _atomic_write_bytes(
            leaf_key_path,
            leaf_priv.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            ),
            mode=0o600,
        )
        _atomic_write_bytes(leaf_crt_path, leaf_cert.public_bytes(serialization.Encoding.PEM), mode=0o644)
    return True


def _make_temp_file(parent: Path, prefix: str, suffix: str, *, mode: int = 0o600) -> Path:
    fd, tmp_name = tempfile.mkstemp(dir=parent, prefix=prefix, suffix=suffix)
    try:
        if sys.platform != "win32":
            os.fchmod(fd, mode)
    finally:
        os.close(fd)
    return Path(tmp_name)


def _generate_certs_with_openssl(
    tls_dir: Path,
    ca_key_path: Path,
    ca_crt_path: Path,
    leaf_key_path: Path,
    leaf_crt_path: Path,
    *,
    need_ca: bool,
    need_leaf: bool,
) -> None:
    if need_ca:
        tmp_ca_key = _make_temp_file(tls_dir, ".cproxy-h2-ca.key.", ".tmp", mode=0o600)
        tmp_ca_crt = _make_temp_file(tls_dir, ".cproxy-h2-ca.crt.", ".tmp", mode=0o644)
        try:
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(tmp_ca_key),
                    "-out",
                    str(tmp_ca_crt),
                    "-days",
                    "3650",
                    "-subj",
                    f"/CN={CA_COMMON_NAME}",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_win_no_window_kwargs(),
            )
            if sys.platform != "win32":
                os.chmod(tmp_ca_key, 0o600)
                os.chmod(tmp_ca_crt, 0o644)
            os.replace(tmp_ca_key, ca_key_path)
            os.replace(tmp_ca_crt, ca_crt_path)
        except BaseException:
            for p in (tmp_ca_key, tmp_ca_crt):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    if need_leaf:
        tmp_csr = _make_temp_file(tls_dir, ".cloudcode.csr.", ".tmp", mode=0o600)
        tmp_ext = _make_temp_file(tls_dir, ".cloudcode.ext.", ".tmp", mode=0o600)
        tmp_leaf_key = _make_temp_file(tls_dir, ".cloudcode.key.", ".tmp", mode=0o600)
        tmp_leaf_crt = _make_temp_file(tls_dir, ".cloudcode.crt.", ".tmp", mode=0o644)
        try:
            san_csv = ",".join(f"DNS:{h}" for h in LEAF_CERT_SANS)
            tmp_ext.write_text(
                "authorityKeyIdentifier=keyid,issuer\n"
                "basicConstraints=critical,CA:FALSE\n"
                "keyUsage = critical, digitalSignature, keyEncipherment\n"
                "extendedKeyUsage = serverAuth\n"
                f"subjectAltName = {san_csv}\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(tmp_leaf_key),
                    "-out",
                    str(tmp_csr),
                    "-subj",
                    f"/CN={CLOUDCODE_HOST}",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_win_no_window_kwargs(),
            )
            subprocess.run(
                [
                    "openssl",
                    "x509",
                    "-req",
                    "-in",
                    str(tmp_csr),
                    "-CA",
                    str(ca_crt_path),
                    "-CAkey",
                    str(ca_key_path),
                    "-CAcreateserial",
                    "-out",
                    str(tmp_leaf_crt),
                    "-days",
                    "365",
                    "-extfile",
                    str(tmp_ext),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_win_no_window_kwargs(),
            )
            if sys.platform != "win32":
                os.chmod(tmp_leaf_key, 0o600)
                os.chmod(tmp_leaf_crt, 0o644)
            os.replace(tmp_leaf_key, leaf_key_path)
            os.replace(tmp_leaf_crt, leaf_crt_path)
        finally:
            for p in (tmp_csr, tmp_ext, tmp_leaf_key, tmp_leaf_crt):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass


def _install_system_ca_trust(
    ca_crt: Path,
    trust_marker: Path,
    *,
    allow_user_prompt: bool = False,
) -> None:
    if sys.platform == "win32":
        if is_local_ca_trusted(ca_crt):
            if not trust_marker.exists():
                _atomic_write_text(trust_marker, str(time.time()), mode=0o600)
            return
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if is_windows_admin():
            subprocess.run(
                ["certutil.exe", "-addstore", "-f", "Root", str(ca_crt)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15.0,
                creationflags=creationflags,
            )
        elif allow_user_prompt:
            subprocess.run(
                ["certutil.exe", "-user", "-addstore", "-f", "Root", str(ca_crt)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60.0,
                creationflags=creationflags,
            )
        if is_local_ca_trusted(ca_crt):
            _atomic_write_text(trust_marker, str(time.time()), mode=0o600)
        return

    if not _is_posix_root():
        return

    rhel_dir = Path("/etc/pki/ca-trust/source/anchors")
    deb_dir = Path("/usr/local/share/ca-certificates")
    if rhel_dir.is_dir():
        anchor_file = rhel_dir / "cproxy-h2-ca.crt"
        need_update = not anchor_file.exists() or anchor_file.read_bytes() != ca_crt.read_bytes()
        if need_update:
            shutil.copyfile(ca_crt, anchor_file)
            subprocess.run(
                ["update-ca-trust"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _atomic_write_text(trust_marker, str(time.time()), mode=0o600)
        elif not trust_marker.exists():
            _atomic_write_text(trust_marker, str(anchor_file.stat().st_mtime), mode=0o600)
    elif deb_dir.is_dir():
        anchor_file = deb_dir / "cproxy-h2-ca.crt"
        need_update = not anchor_file.exists() or anchor_file.read_bytes() != ca_crt.read_bytes()
        if need_update:
            shutil.copyfile(ca_crt, anchor_file)
            subprocess.run(
                ["update-ca-certificates"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _atomic_write_text(trust_marker, str(time.time()), mode=0o600)
        elif not trust_marker.exists():
            _atomic_write_text(trust_marker, str(anchor_file.stat().st_mtime), mode=0o600)


def ensure_local_ca_and_leaf_cert(
    tls_dir: Path,
    *,
    install_system_trust: bool = True,
    allow_user_prompt: bool = False,
) -> tuple[Path, Path, Path, float]:
    """确保本地 H2/WebSocket 保活网关的 Root CA 与多域名叶子证书（Cloud Code + ChatGPT/Codex）就绪。

    返回 `(ca_cert_path, leaf_cert_path, leaf_key_path, trust_installed_mtime)`。
    """
    tls_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform != "win32":
        try:
            os.chmod(tls_dir, 0o700)
        except OSError:
            pass
    ca_key = tls_dir / "cproxy-h2-ca.key"
    ca_crt = tls_dir / "cproxy-h2-ca.crt"
    leaf_key = tls_dir / "cloudcode.key"
    leaf_crt = tls_dir / "cloudcode.crt"
    san_marker = tls_dir / "cloudcode.sans"
    trust_marker = tls_dir / "ca-trust.installed"

    need_ca = not ca_crt.exists() or not ca_key.exists()
    need_leaf = need_ca or not leaf_key.exists() or _leaf_cert_needs_renewal(leaf_crt, san_marker)

    if need_ca or need_leaf:
        ok = _generate_certs_with_cryptography(
            ca_key,
            ca_crt,
            leaf_key,
            leaf_crt,
            need_ca=need_ca,
            need_leaf=need_leaf,
        )
        if not ok:
            _generate_certs_with_openssl(
                tls_dir,
                ca_key,
                ca_crt,
                leaf_key,
                leaf_crt,
                need_ca=need_ca,
                need_leaf=need_leaf,
            )
        _atomic_write_text(san_marker, f"{LEAF_SAN_VERSION}\n", mode=0o644)

    if sys.platform != "win32":
        for key_path in (ca_key, leaf_key):
            if key_path.exists():
                try:
                    os.chmod(key_path, 0o600)
                except OSError:
                    pass

    if install_system_trust:
        _install_system_ca_trust(ca_crt, trust_marker, allow_user_prompt=allow_user_prompt)

    anchor_file = next((p for p in _SYSTEM_CA_ANCHOR_PATHS if p.exists()), None)

    if anchor_file is not None:
        trust_mtime = anchor_file.stat().st_mtime
    elif trust_marker.exists():
        try:
            trust_mtime = float(trust_marker.read_text(encoding="utf-8").strip())
        except ValueError:
            trust_mtime = trust_marker.stat().st_mtime
    else:
        trust_mtime = ca_crt.stat().st_mtime
    return ca_crt, leaf_crt, leaf_key, trust_mtime


def _proc_start_time(pid: int) -> float:
    try:
        stat_fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
        starttime_ticks = int(stat_fields[19])
        clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        for line in Path("/proc/stat").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("btime "):
                return int(line.split()[1]) + (starttime_ticks / clk_tck)
    except Exception:
        pass
    return os.stat(f"/proc/{pid}").st_mtime


def _load_utls():
    import utls

    return utls


def _upstream_client_context(alpn: list[str]) -> ssl.SSLContext:
    """建一条朝向源站的 TLS。

    保活网关要插入 HTTP/2 PING，所以必须终结桌面端的 TLS。第二跳如果仍用
    Python 自带的 OpenSSL，Cloudflare 会返回人机验证页，ChatGPT 的账号设置
    请求因此失败。这里换成 Chrome 的 ClientHello；客户端自己的 HTTP/2 帧
    仍原样转发，PING 注入逻辑不变。`utls` 缺失时退回 stdlib，行为与旧版相同。
    """
    ctx: Any
    try:
        utls_mod = _load_utls()
    except ImportError:
        ctx = ssl.create_default_context()
    else:
        try:
            ctx = utls_mod.create_default_context()
            ctx.set_fingerprint(_UPSTREAM_CHROME_FINGERPRINT)
        except Exception:
            ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(alpn)
    return ctx


def client_prefers_passthrough(
    trust_installed_mtime: float,
    mixed_port: int = DEFAULT_UPSTREAM_PROXY_PORT,
) -> bool:
    """检查当前刚向 mihomo 发起连接的 agy 进程是否启动于 CA 信任安装之前。

    Go 标准库 `crypto/x509.systemRootsPool()`（Linux）使用 `sync.Once` 在进程首次 TLS 握手时缓存
    系统根证书池；对于 CA 安装前已启动的旧 `agy` 进程，自动走透明 TCP 直通避免报证书未知错误，
    而新启动的 `agy` 进程（或显式配置了 `SSL_CERT_FILE` 的进程）自动启用 TLS 终结与 H2 PING 保活。
    """
    if sys.platform == "win32":
        return False
    try:
        proc = subprocess.run(
            ["ss", "-tnpi", f"dport = :{mixed_port}"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
    except Exception:
        return False

    best_pid: int | None = None
    best_key: tuple[int, int, int] = (1 << 60, 1 << 60, 1 << 60)
    lines = proc.stdout.splitlines()
    for idx, line in enumerate(lines):
        m_pid = _SS_AGY_RE.search(line)
        if not m_pid:
            continue
        pid = int(m_pid.group(1))
        detail = lines[idx + 1] if idx + 1 < len(lines) else ""
        m_rcv = _SS_BYTES_RCV_RE.search(detail)
        m_snt = _SS_BYTES_SENT_RE.search(detail)
        m_snd = _SS_LASTSND_RE.search(detail)
        bytes_rcv = int(m_rcv.group(1)) if m_rcv else 0
        bytes_snt = int(m_snt.group(1)) if m_snt else 0
        lastsnd = int(m_snd.group(1)) if m_snd else 0
        # 刚发送 CONNECT 尚未收到 200 响应的新建连接 bytes_received == 0 且 bytes_sent 极小
        cand_key = (bytes_rcv, lastsnd, bytes_snt)
        if cand_key < best_key and lastsnd <= 1000:
            best_key = cand_key
            best_pid = pid

    if best_pid is None:
        return False
    try:
        environ_bytes = Path(f"/proc/{best_pid}/environ").read_bytes()
        if b"SSL_CERT_FILE=" in environ_bytes:
            return False
        return _proc_start_time(best_pid) < trust_installed_mtime
    except OSError:
        return False


async def _pipe_raw(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    eof_reached = False
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                eof_reached = True
                break
            writer.write(chunk)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            if eof_reached and writer.can_write_eof():
                writer.write_eof()
            else:
                writer.close()
        except Exception:
            pass


_KEEPALIVE_STAT_INT_FIELDS = (
    "h2_sessions",
    "ws_sessions",
    "http1_sessions",
    "pings_sent",
    "ws_pings_sent",
    "passthrough_sessions",
    "active_sessions",
    "active_passthrough",
)
_KEEPALIVE_GAUGE_FIELDS = frozenset({"active_sessions", "active_passthrough"})

_STATS_LOCK = threading.Lock()
_STATS_PENDING_DELTAS: dict[Path, dict[str, int]] = {}
_STATS_PENDING_OVERRIDES: dict[Path, dict[str, int]] = {}
_STATS_LAST_FLUSH: dict[Path, float] = {}
_STATS_FLUSH_TASKS: dict[Path, asyncio.Task[None]] = {}


def h2_keepalive_stats_file(state_dir: Path) -> Path:
    return state_dir / "h2-keepalive-stats.json"


def _default_keepalive_stats() -> dict[str, int | float]:
    base: dict[str, int | float] = {k: 0 for k in _KEEPALIVE_STAT_INT_FIELDS}
    base["updated_at"] = 0.0
    return base


def load_h2_keepalive_stats(state_dir: Path) -> dict[str, int | float]:
    path = h2_keepalive_stats_file(state_dir)
    if not path.exists():
        return _default_keepalive_stats()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            res: dict[str, int | float] = {
                k: int(data.get(k) or 0) for k in _KEEPALIVE_STAT_INT_FIELDS
            }
            for gk in _KEEPALIVE_GAUGE_FIELDS:
                res[gk] = max(0, int(res[gk]))
            res["updated_at"] = float(data.get("updated_at") or 0.0)
            return res
    except Exception:
        pass
    return _default_keepalive_stats()


def _queue_h2_keepalive_stats(
    stats_path: Path,
    *,
    deltas: dict[str, int] | None = None,
    overrides: dict[str, int] | None = None,
) -> None:
    resolved = stats_path.resolve()
    with _STATS_LOCK:
        if overrides:
            ov_map = _STATS_PENDING_OVERRIDES.setdefault(resolved, {})
            d_map = _STATS_PENDING_DELTAS.get(resolved)
            for field_name, val in overrides.items():
                ov_map[field_name] = max(0, int(val)) if field_name in _KEEPALIVE_GAUGE_FIELDS else int(val)
                if d_map is not None:
                    d_map.pop(field_name, None)
        if deltas:
            cur_ov = _STATS_PENDING_OVERRIDES.get(resolved)
            d_map = _STATS_PENDING_DELTAS.setdefault(resolved, {})
            for field_name, delta in deltas.items():
                if cur_ov is not None and field_name in cur_ov:
                    nxt = cur_ov[field_name] + int(delta)
                    cur_ov[field_name] = max(0, nxt) if field_name in _KEEPALIVE_GAUGE_FIELDS else nxt
                else:
                    d_map[field_name] = d_map.get(field_name, 0) + int(delta)


def _flush_h2_keepalive_stats_sync(stats_path: Path) -> None:
    resolved = stats_path.resolve()
    with _STATS_LOCK:
        deltas = _STATS_PENDING_DELTAS.pop(resolved, None)
        overrides = _STATS_PENDING_OVERRIDES.pop(resolved, None)
        if not deltas and not overrides:
            return
        try:
            cur = load_h2_keepalive_stats(stats_path.parent)
            if overrides:
                for field_name, val in overrides.items():
                    cur[field_name] = max(0, int(val)) if field_name in _KEEPALIVE_GAUGE_FIELDS else int(val)
            if deltas:
                for field_name, delta in deltas.items():
                    val = int(cur.get(field_name) or 0) + int(delta)
                    cur[field_name] = max(0, val) if field_name in _KEEPALIVE_GAUGE_FIELDS else val
            cur["updated_at"] = time.time()
            _atomic_write_text(stats_path, json.dumps(cur, ensure_ascii=False), mode=0o600)
            _STATS_LAST_FLUSH[resolved] = time.monotonic()
        except Exception:
            pass


def _update_h2_keepalive_stats(
    stats_path: Path | None,
    *,
    deltas: dict[str, int] | None = None,
    overrides: dict[str, int] | None = None,
) -> None:
    if stats_path is None:
        return
    try:
        _queue_h2_keepalive_stats(stats_path, deltas=deltas, overrides=overrides)
        _flush_h2_keepalive_stats_sync(stats_path)
    except Exception:
        pass


def _record_h2_keepalive_stat(stats_path: Path | None, field: str, delta: int = 1) -> None:
    _update_h2_keepalive_stats(stats_path, deltas={field: delta})


async def _update_h2_keepalive_stats_async(
    stats_path: Path | None,
    *,
    deltas: dict[str, int] | None = None,
    overrides: dict[str, int] | None = None,
) -> None:
    if stats_path is None:
        return
    _queue_h2_keepalive_stats(stats_path, deltas=deltas, overrides=overrides)
    try:
        await asyncio.to_thread(_flush_h2_keepalive_stats_sync, stats_path)
    except Exception:
        pass


def _schedule_h2_keepalive_stats_flush(
    stats_path: Path | None,
    *,
    deltas: dict[str, int] | None = None,
    overrides: dict[str, int] | None = None,
) -> None:
    if stats_path is None:
        return
    _queue_h2_keepalive_stats(stats_path, deltas=deltas, overrides=overrides)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _flush_h2_keepalive_stats_sync(stats_path)
        return
    resolved = stats_path.resolve()
    existing = _STATS_FLUSH_TASKS.get(resolved)
    if existing is not None and not existing.done() and existing.get_loop() is loop:
        return

    async def _deferred_flush() -> None:
        try:
            with _STATS_LOCK:
                last_ts = _STATS_LAST_FLUSH.get(resolved, 0.0)
            wait_sec = max(0.0, STATS_FLUSH_INTERVAL_SEC - (time.monotonic() - last_ts))
            if wait_sec > 0:
                await asyncio.sleep(wait_sec)
            await asyncio.to_thread(_flush_h2_keepalive_stats_sync, stats_path)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            if _STATS_FLUSH_TASKS.get(resolved) is asyncio.current_task():
                _STATS_FLUSH_TASKS.pop(resolved, None)

    _STATS_FLUSH_TASKS[resolved] = loop.create_task(_deferred_flush())


async def _flush_pending_stats_on_exit(stats_path: Path | None) -> None:
    if stats_path is None:
        return
    resolved = stats_path.resolve()
    task = _STATS_FLUSH_TASKS.pop(resolved, None)
    if task is not None and not task.done():
        try:
            if task.get_loop() is asyncio.get_running_loop():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        except Exception:
            pass
    try:
        await asyncio.to_thread(_flush_h2_keepalive_stats_sync, stats_path)
    except Exception:
        pass


async def _forward_h2_frames_with_ping(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    ping_interval: float = H2_PING_INTERVAL_SEC,
    stats_path: Path | None = None,
) -> None:
    """在 HTTP/2 帧边界上透明转发双向流量，并在存在未完结流 (active_streams > 0) 且静默达到阈值时
    自动向远端发送 17 字节 HTTP/2 PING 帧（遵守单次无数据 PING 上限以避免触发 Google GFE `too_many_pings`），
    彻底阻断上游 VLESS/anytls 80s connIdle 断流。
    """
    preface = await client_r.readexactly(len(H2_PREFACE))
    if preface != H2_PREFACE:
        raise ValueError("Invalid HTTP/2 client preface")
    upstream_w.write(preface)
    await upstream_w.drain()
    await _update_h2_keepalive_stats_async(stats_path, deltas={"h2_sessions": 1})

    upstream_lock = asyncio.Lock()
    client_lock = asyncio.Lock()
    active_streams: set[int] = set()
    state: dict[str, float | int | bool] = {
        "last_io": time.monotonic(),
        "closed": False,
        "goaway": False,
        "pings_without_data": 0,
    }

    async def c2u() -> None:
        try:
            while True:
                hdr = await client_r.readexactly(9)
                length = int.from_bytes(hdr[0:3], "big")
                if length > H2_MAX_FRAME_PAYLOAD_BYTES:
                    raise ValueError(f"HTTP/2 client frame payload {length} exceeds limit")
                ftype = hdr[3]
                stream_id = int.from_bytes(hdr[5:9], "big") & 0x7FFFFFFF
                payload = await client_r.readexactly(length) if length else b""
                if stream_id > 0:
                    if ftype in (0x00, 0x01):  # DATA / HEADERS
                        state["pings_without_data"] = 0
                    if ftype == 0x01:  # HEADERS
                        active_streams.add(stream_id)
                    elif ftype == 0x03:  # RST_STREAM
                        active_streams.discard(stream_id)
                elif ftype == 0x07:  # GOAWAY
                    state["goaway"] = True
                async with upstream_lock:
                    upstream_w.write(hdr + payload)
                    await upstream_w.drain()
                state["last_io"] = time.monotonic()
        finally:
            state["closed"] = True

    async def u2c() -> None:
        try:
            while True:
                hdr = await upstream_r.readexactly(9)
                length = int.from_bytes(hdr[0:3], "big")
                if length > H2_MAX_FRAME_PAYLOAD_BYTES:
                    raise ValueError(f"HTTP/2 upstream frame payload {length} exceeds limit")
                ftype = hdr[3]
                flags = hdr[4]
                stream_id = int.from_bytes(hdr[5:9], "big") & 0x7FFFFFFF
                payload = await upstream_r.readexactly(length) if length else b""
                if stream_id > 0:
                    if ftype in (0x00, 0x01):  # DATA / HEADERS
                        state["pings_without_data"] = 0
                    if ftype in (0x00, 0x01) and (flags & 0x01):  # END_STREAM
                        active_streams.discard(stream_id)
                    elif ftype == 0x03:  # RST_STREAM
                        active_streams.discard(stream_id)
                elif ftype == 0x07:  # GOAWAY
                    state["goaway"] = True
                elif ftype == 0x06 and (flags & 0x01) and payload.startswith(b"cproxy"):
                    state["last_io"] = time.monotonic()
                    continue
                async with client_lock:
                    client_w.write(hdr + payload)
                    await client_w.drain()
                state["last_io"] = time.monotonic()
        finally:
            state["closed"] = True

    async def pinger() -> None:
        seq = 0
        tick = min(1.0, max(0.02, ping_interval / 4.0))
        try:
            while not state["closed"] and not state["goaway"]:
                await asyncio.sleep(tick)
                if state["closed"] or state["goaway"] or not active_streams:
                    continue
                if int(state["pings_without_data"]) >= H2_MAX_PINGS_WITHOUT_DATA:
                    continue
                if (time.monotonic() - float(state["last_io"])) >= ping_interval:
                    sent_ping = False
                    async with upstream_lock:
                        if (
                            not state["closed"]
                            and not state["goaway"]
                            and active_streams
                            and int(state["pings_without_data"]) < H2_MAX_PINGS_WITHOUT_DATA
                            and (time.monotonic() - float(state["last_io"])) >= ping_interval
                        ):
                            seq = (seq + 1) % 100
                            ping_frame = b"\x00\x00\x08\x06\x00\x00\x00\x00\x00" + f"cproxy{seq:02d}".encode()
                            upstream_w.write(ping_frame)
                            await upstream_w.drain()
                            state["last_io"] = time.monotonic()
                            state["pings_without_data"] = int(state["pings_without_data"]) + 1
                            sent_ping = True
                    if sent_ping:
                        _schedule_h2_keepalive_stats_flush(stats_path, deltas={"pings_sent": 1})
        except Exception:
            pass

    c2u_task = asyncio.create_task(c2u())
    u2c_task = asyncio.create_task(u2c())
    pinger_task = asyncio.create_task(pinger())
    all_tasks = (c2u_task, u2c_task, pinger_task)
    try:
        done, _pending = await asyncio.wait(
            (c2u_task, u2c_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in done:
            if not t.cancelled():
                t.exception()
    finally:
        state["closed"] = True
        for t in all_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        await _flush_pending_stats_on_exit(stats_path)


def build_ws_masked_ping(payload: bytes, mask_key: bytes | None = None) -> bytes:
    """构造符合 RFC 6455 §5.3 / §5.5.2 的客户端到服务端掩码 Ping 控制帧 (opcode=0x9)。"""
    if len(payload) > 125:
        raise ValueError("WebSocket Ping payload must not exceed 125 bytes")
    mkey = mask_key if mask_key is not None and len(mask_key) == 4 else os.urandom(4)
    masked_payload = bytes(b ^ mkey[i & 3] for i, b in enumerate(payload))
    return bytes([0x89, 0x80 | len(payload)]) + mkey + masked_payload


def _is_websocket_upgrade_request(raw_headers: bytes) -> bool:
    has_upgrade_ws = False
    for line in raw_headers.split(b"\r\n")[1:]:
        if not line or b":" not in line:
            continue
        k, v = line.split(b":", 1)
        if k.strip().lower() == b"upgrade" and b"websocket" in v.lower():
            has_upgrade_ws = True
            break
    return has_upgrade_ws


def _is_http_101_response(raw_headers: bytes) -> bool:
    first_line = raw_headers.split(b"\r\n", 1)[0].strip()
    parts = first_line.split()
    return len(parts) >= 2 and parts[0].upper().startswith(b"HTTP/1.") and parts[1] == b"101"


async def _forward_ws_frames_with_ping(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    ping_interval: float = PING_INTERVAL_SEC,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    stats_path: Path | None = None,
) -> None:
    """在 RFC 6455 WebSocket 帧边界上流式透明转发双向帧（支持 20MB+ 超大上下文帧零缓冲直传），
    并在模型长思考/上下文压缩静默期按 `ping_interval` (4.5s) 注入掩码 Ping 控制帧，在轮次间空闲期按
    `idle_ping_interval` (35s) 维持长连接存活，同时吸收对应的 `cproxy*` Pong 帧，彻底消除 80s connIdle 10054 断流。
    """
    await _update_h2_keepalive_stats_async(stats_path, deltas={"ws_sessions": 1})
    upstream_lock = asyncio.Lock()
    client_lock = asyncio.Lock()
    now0 = time.monotonic()
    state: dict[str, float | bool] = {
        "last_io": now0,
        "active_turn_until": 0.0,
        "server_replied": False,
        "closing": False,
        "closed": False,
    }

    async def _read_ws_frame_header(reader: asyncio.StreamReader) -> tuple[int, bool, int, bytes]:
        hdr2 = await reader.readexactly(2)
        b0, b1 = hdr2[0], hdr2[1]
        masked = bool(b1 & 0x80)
        len7 = b1 & 0x7F
        if len7 == 126:
            ext = await reader.readexactly(2)
            plen = int.from_bytes(ext, "big")
        elif len7 == 127:
            ext = await reader.readexactly(8)
            plen = int.from_bytes(ext, "big")
        else:
            ext = b""
            plen = len7
        mkey = await reader.readexactly(4) if masked else b""
        return b0, masked, plen, hdr2 + ext + mkey

    async def c2u() -> None:
        try:
            while True:
                b0, _masked, payload_len, wire_hdr = await _read_ws_frame_header(client_r)
                opcode = b0 & 0x0F
                if opcode == 0x08:  # Close
                    state["closing"] = True
                elif opcode in (0x01, 0x02):  # Text / Binary turn request
                    state["server_replied"] = False
                    state["active_turn_until"] = time.monotonic() + WS_PRE_REPLY_TURN_TIMEOUT_SEC

                async with upstream_lock:
                    upstream_w.write(wire_hdr)
                    remaining = payload_len
                    while remaining > 0:
                        chunk = await client_r.read(min(65536, remaining))
                        if not chunk:
                            raise EOFError("Unexpected EOF inside client WebSocket frame")
                        upstream_w.write(chunk)
                        remaining -= len(chunk)
                        state["last_io"] = time.monotonic()
                        if remaining > 0:
                            await upstream_w.drain()
                    await upstream_w.drain()
                now_c = time.monotonic()
                state["last_io"] = now_c
                if opcode in (0x00, 0x01, 0x02) and float(state["active_turn_until"]) > 0.0:
                    state["active_turn_until"] = now_c + WS_PRE_REPLY_TURN_TIMEOUT_SEC
        finally:
            state["closed"] = True

    async def u2c() -> None:
        try:
            while True:
                b0, masked, payload_len, wire_hdr = await _read_ws_frame_header(upstream_r)
                opcode = b0 & 0x0F
                uncompressed_text = opcode == 0x01 and (b0 & 0x40) == 0

                if opcode == 0x0A and payload_len <= 125:  # Pong
                    payload = await upstream_r.readexactly(payload_len) if payload_len else b""
                    if masked:
                        mkey = wire_hdr[-4:]
                        unmasked = bytes(b ^ mkey[i & 3] for i, b in enumerate(payload))
                    else:
                        unmasked = payload
                    if unmasked.startswith(b"cproxy"):
                        state["last_io"] = time.monotonic()
                        continue
                    async with client_lock:
                        client_w.write(wire_hdr + payload)
                        await client_w.drain()
                    state["last_io"] = time.monotonic()
                    continue

                if opcode == 0x08:  # Close
                    state["closing"] = True

                head_sample = b""
                async with client_lock:
                    client_w.write(wire_hdr)
                    remaining = payload_len
                    while remaining > 0:
                        chunk = await upstream_r.read(min(65536, remaining))
                        if not chunk:
                            raise EOFError("Unexpected EOF inside upstream WebSocket frame")
                        if uncompressed_text and len(head_sample) < 256:
                            need = 256 - len(head_sample)
                            head_sample += chunk[:need]
                        client_w.write(chunk)
                        remaining -= len(chunk)
                        state["last_io"] = time.monotonic()
                        if remaining > 0:
                            await client_w.drain()
                    await client_w.drain()

                now_u = time.monotonic()
                state["last_io"] = now_u
                if opcode in (0x00, 0x01, 0x02):
                    if uncompressed_text and any(m in head_sample for m in _WS_TERMINAL_EVENT_MARKERS):
                        state["active_turn_until"] = 0.0
                        state["server_replied"] = False
                    elif float(state["active_turn_until"]) > 0.0:
                        state["server_replied"] = True
                        state["active_turn_until"] = now_u + WS_POST_REPLY_TURN_TIMEOUT_SEC
        finally:
            state["closed"] = True

    async def pinger() -> None:
        seq = 0
        eff_idle = idle_ping_interval if idle_ping_interval > 0 else ping_interval
        min_iv = min(ping_interval, eff_idle) if eff_idle > 0 else ping_interval
        tick = min(1.0, max(0.05, min_iv / 4.0))
        try:
            while not state["closed"] and not state["closing"]:
                await asyncio.sleep(tick)
                if state["closed"] or state["closing"]:
                    break
                now_p = time.monotonic()
                in_turn = now_p < float(state["active_turn_until"])
                threshold = ping_interval if in_turn else eff_idle
                if threshold <= 0:
                    continue
                if (now_p - float(state["last_io"])) >= threshold:
                    seq = (seq + 1) % 100
                    ping_frame = build_ws_masked_ping(f"cproxy{seq:02d}".encode("ascii"))
                    async with upstream_lock:
                        if state["closed"] or state["closing"]:
                            break
                        upstream_w.write(ping_frame)
                        await upstream_w.drain()
                    state["last_io"] = time.monotonic()
                    _schedule_h2_keepalive_stats_flush(
                        stats_path, deltas={"pings_sent": 1, "ws_pings_sent": 1}
                    )
        except Exception:
            pass

    c2u_task = asyncio.create_task(c2u())
    u2c_task = asyncio.create_task(u2c())
    pinger_task = asyncio.create_task(pinger())
    all_tasks = (c2u_task, u2c_task, pinger_task)
    try:
        done, _pending = await asyncio.wait(
            (c2u_task, u2c_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in done:
            if not t.cancelled():
                t.exception()
    finally:
        state["closed"] = True
        for t in all_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        await _flush_pending_stats_on_exit(stats_path)


async def _forward_http1_or_ws_with_ping(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    ping_interval: float = PING_INTERVAL_SEC,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    stats_path: Path | None = None,
) -> None:
    """识别 HTTP/1.1 `Upgrade: websocket` -> `101 Switching Protocols` 握手并切入 RFC 6455 帧级 Ping 保活；
    非 WebSocket 升级的普通 HTTP/1.1 请求保持零改动双向流直通。
    """
    try:
        req_hdr = await asyncio.wait_for(client_r.readuntil(b"\r\n\r\n"), timeout=30.0)
    except asyncio.IncompleteReadError as exc:
        if exc.partial:
            await _update_h2_keepalive_stats_async(stats_path, deltas={"http1_sessions": 1})
            upstream_w.write(exc.partial)
            await upstream_w.drain()
        return
    except asyncio.LimitOverrunError:
        await _update_h2_keepalive_stats_async(stats_path, deltas={"http1_sessions": 1})
        await asyncio.gather(
            _pipe_raw(client_r, upstream_w),
            _pipe_raw(upstream_r, client_w),
        )
        return
    except TimeoutError:
        await asyncio.gather(
            _pipe_raw(client_r, upstream_w),
            _pipe_raw(upstream_r, client_w),
        )
        return

    upstream_w.write(req_hdr)
    await upstream_w.drain()

    if not _is_websocket_upgrade_request(req_hdr):
        await _update_h2_keepalive_stats_async(stats_path, deltas={"http1_sessions": 1})
        await asyncio.gather(
            _pipe_raw(client_r, upstream_w),
            _pipe_raw(upstream_r, client_w),
        )
        return

    try:
        resp_hdr = await asyncio.wait_for(upstream_r.readuntil(b"\r\n\r\n"), timeout=60.0)
    except asyncio.IncompleteReadError as exc:
        if exc.partial:
            await _update_h2_keepalive_stats_async(stats_path, deltas={"http1_sessions": 1})
            client_w.write(exc.partial)
            await client_w.drain()
        return
    except (asyncio.LimitOverrunError, TimeoutError):
        await _update_h2_keepalive_stats_async(stats_path, deltas={"http1_sessions": 1})
        await asyncio.gather(
            _pipe_raw(client_r, upstream_w),
            _pipe_raw(upstream_r, client_w),
        )
        return

    client_w.write(resp_hdr)
    await client_w.drain()

    if _is_http_101_response(resp_hdr):
        await _forward_ws_frames_with_ping(
            client_r,
            client_w,
            upstream_r,
            upstream_w,
            ping_interval=ping_interval,
            idle_ping_interval=idle_ping_interval,
            stats_path=stats_path,
        )
    else:
        await _update_h2_keepalive_stats_async(stats_path, deltas={"http1_sessions": 1})
        await asyncio.gather(
            _pipe_raw(client_r, upstream_w),
            _pipe_raw(upstream_r, client_w),
        )


_H1_HOP_BY_HOP_HEADERS = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-connection",
        b"transfer-encoding",
        b"upgrade",
        b"http2-settings",
        b"proxy-authenticate",
        b"proxy-authorization",
    }
)


def _has_hyper_h2() -> bool:
    try:
        import h2.connection  # noqa: F401

        return True
    except Exception:
        return False


def _http_status_phrase(status_bytes: bytes) -> bytes:
    try:
        return http.HTTPStatus(int(status_bytes)).phrase.encode("ascii")
    except Exception:
        return b"OK"


async def _read_http1_header_block(reader: asyncio.StreamReader, *, max_bytes: int = 262144) -> bytes:
    """逐行读取单个 HTTP/1.1 请求头块直至空行 `\\r\\n`，避免预读污染后续请求体字节。"""
    lines: list[bytes] = []
    total = 0
    while True:
        line = await reader.readline()
        if not line:
            if not lines:
                return b""
            raise EOFError("Unexpected EOF while reading HTTP/1.1 request headers")
        if not lines and line in (b"\r\n", b"\n"):
            # RFC 9112 §2.2: keep-alive 请求前可能携带多余空行，安全跳过
            continue
        total += len(line)
        if total > max_bytes:
            raise ValueError("HTTP/1.1 request headers exceed size limit")
        if line in (b"\r\n", b"\n"):
            break
        lines.append(line.rstrip(b"\r\n"))
    return b"\r\n".join(lines) + b"\r\n\r\n"


@dataclass
class _H1H2StreamContext:
    stream_id: int
    method: bytes
    client_close: bool
    req_body_complete: bool
    done_fut: asyncio.Future[bool]
    headers_sent: bool = False
    bodyless: bool = False
    use_chunked: bool = False
    is_sse: bool = False
    chunk_terminated: bool = False
    expected_length: int | None = None
    bytes_sent: int = 0
    tail_bytes: bytes = b""
    last_client_io: float = 0.0
    trailers: list[tuple[bytes, bytes]] = field(default_factory=list)
    trailer_bytes: int = 0


async def _bridge_http1_client_to_h2_upstream(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    target_host: str,
    ping_interval: float = H2_PING_INTERVAL_SEC,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    sse_keepalive_interval: float = SSE_DOWNSTREAM_KEEPALIVE_SEC,
    stats_path: Path | None = None,
) -> None:
    """将本地客户端的 HTTP/1.1 (如 Go `net/http` over `HTTPS_PROXY` CONNECT) 自动升级桥接至上游 HTTP/2 连接，
    支持多 MB 请求体流控分片上传、SSE `text/event-stream` 零缓冲 chunked 回传、长连接顺序复用，
    并在模型长思考静默期按 `ping_interval` (默认 25s，单次静默上限 18 次以规避 GFE `too_many_pings`) /
    轮次空闲期按 `idle_ping_interval` (35s) 注入 HTTP/2 PING 帧，在收到 `PING ACK` 且 SSE 处于事件边界时
    按 `sse_keepalive_interval` (45s) 向下游刷新空事件心跳以防超长思考客户端读超时。
    """
    from h2.config import H2Configuration
    from h2.connection import ConnectionState, H2Connection
    from h2.errors import ErrorCodes
    from h2.events import (
        ConnectionTerminated,
        DataReceived,
        InformationalResponseReceived,
        PingAckReceived,
        RemoteSettingsChanged,
        ResponseReceived,
        StreamEnded,
        StreamReset,
        TrailersReceived,
        WindowUpdated,
    )
    from h2.settings import SettingCodes

    class _GracefulClientH2Connection(H2Connection):
        def _receive_goaway_frame(self, frame):  # type: ignore[no-untyped-def]
            has_inflight = int(frame.error_code) == 0 and any(
                sid <= int(frame.last_stream_id) and not getattr(stream_obj, "closed", False)
                for sid, stream_obj in self.streams.items()
            )
            if not has_inflight or self.state_machine.state == ConnectionState.CLOSED:
                return super()._receive_goaway_frame(frame)
            ev = ConnectionTerminated()
            ev.error_code = ErrorCodes.NO_ERROR
            ev.last_stream_id = frame.last_stream_id
            ev.additional_data = frame.additional_data or None
            return [], [ev]

    loop = asyncio.get_running_loop()
    conn = _GracefulClientH2Connection(
        config=H2Configuration(
            client_side=True,
            header_encoding=None,
            validate_inbound_headers=False,
        )
    )
    conn.initiate_connection()
    conn.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 4 * 1024 * 1024})
    conn.increment_flow_control_window(16 * 1024 * 1024)
    init_bytes = conn.data_to_send()
    if init_bytes:
        upstream_w.write(init_bytes)
        await upstream_w.drain()
    await _update_h2_keepalive_stats_async(stats_path, deltas={"h2_sessions": 1})

    h2_lock = asyncio.Lock()
    client_lock = asyncio.Lock()
    flow_event = asyncio.Event()
    flow_event.set()
    active_streams: dict[int, _H1H2StreamContext] = {}
    state: dict[str, float | int | bool] = {
        "last_io": time.monotonic(),
        "closed": False,
        "goaway": False,
        "pings_without_data": 0,
    }

    async def _send_h2_body_chunk(st: _H1H2StreamContext, buf: bytes, *, end_stream: bool) -> None:
        mv = memoryview(buf)
        offset = 0
        total = len(mv)
        while offset < total:
            if state["closed"] or st.done_fut.done():
                raise ConnectionError("H2 stream closed while uploading request body")
            sent_now = False
            async with h2_lock:
                if state["closed"] or st.done_fut.done():
                    raise ConnectionError("H2 stream closed while uploading request body")
                win = conn.local_flow_control_window(st.stream_id)
                if win > 0:
                    take = min(total - offset, win, conn.max_outbound_frame_size)
                    piece = bytes(mv[offset : offset + take])
                    offset += take
                    is_last = end_stream and (offset == total)
                    conn.send_data(st.stream_id, piece, end_stream=is_last)
                    out = conn.data_to_send()
                    if out:
                        upstream_w.write(out)
                        await upstream_w.drain()
                    state["last_io"] = time.monotonic()
                    state["pings_without_data"] = 0
                    sent_now = True
                else:
                    flow_event.clear()
            if not sent_now:
                await flow_event.wait()

        if total == 0 and end_stream:
            async with h2_lock:
                if not state["closed"] and not st.done_fut.done():
                    conn.end_stream(st.stream_id)
                    out = conn.data_to_send()
                    if out:
                        upstream_w.write(out)
                        await upstream_w.drain()
                    state["last_io"] = time.monotonic()
                    state["pings_without_data"] = 0

    async def c2u() -> None:
        try:
            while not state["closed"] and not state["goaway"]:
                hdr_block = await _read_http1_header_block(client_r)
                if not hdr_block:
                    break
                raw_lines = hdr_block.rstrip(b"\r\n").split(b"\r\n")
                req_line_parts = raw_lines[0].split(None, 2)
                if len(req_line_parts) < 3:
                    break
                method, req_target, http_ver = req_line_parts[0].upper(), req_line_parts[1], req_line_parts[2].upper()

                parsed_headers: list[tuple[bytes, bytes]] = []
                for line in raw_lines[1:]:
                    if not line:
                        continue
                    if line[0] in (0x20, 0x09) and parsed_headers:
                        prev_k, prev_v = parsed_headers[-1]
                        parsed_headers[-1] = (prev_k, prev_v + b" " + line.strip())
                        continue
                    if line.lstrip().startswith(b":"):
                        raise ValueError("Pseudo-header forbidden in HTTP/1.1 request")
                    if b":" not in line:
                        continue
                    k_raw, v_raw = line.split(b":", 1)
                    k_lc = k_raw.strip().lower()
                    if k_lc.startswith(b":"):
                        raise ValueError("Pseudo-header forbidden in HTTP/1.1 request")
                    if k_lc:
                        parsed_headers.append((k_lc, v_raw.strip()))

                conn_tokens: set[bytes] = set()
                host_hdr: bytes | None = None
                req_chunked = False
                req_content_length: int | None = None
                for k_lc, v_val in parsed_headers:
                    if k_lc == b"host" and host_hdr is None:
                        host_hdr = v_val
                    elif k_lc in (b"connection", b"proxy-connection"):
                        for tok in v_val.split(b","):
                            t_lc = tok.strip().lower()
                            if t_lc:
                                conn_tokens.add(t_lc)
                    elif k_lc == b"transfer-encoding":
                        if b"chunked" in v_val.lower():
                            req_chunked = True
                    elif k_lc == b"content-length":
                        cl_parts = [p.strip() for p in v_val.split(b",")]
                        if not cl_parts or any(not p or not p.isdigit() for p in cl_parts):
                            raise ValueError("Invalid Content-Length header")
                        for p in cl_parts:
                            parsed_cl = int(p)
                            if req_content_length is not None and req_content_length != parsed_cl:
                                raise ValueError("Conflicting duplicate Content-Length headers")
                            req_content_length = parsed_cl

                if req_chunked:
                    req_content_length = None

                client_close = (b"close" in conn_tokens) or (
                    http_ver == b"HTTP/1.0" and b"keep-alive" not in conn_tokens
                )
                extra_hop = conn_tokens - {b"te"}

                scheme = b"https"
                authority = host_hdr or target_host.encode("idna")
                if req_target.startswith((b"https://", b"http://")):
                    sp = urlsplit(req_target.decode("latin1"))
                    if sp.scheme:
                        scheme = sp.scheme.lower().encode("ascii")
                    if sp.netloc and host_hdr is None:
                        authority = sp.netloc.encode("latin1")
                    path_str = sp.path or "/"
                    if sp.query:
                        path_str = f"{path_str}?{sp.query}"
                    path = path_str.encode("latin1")
                elif method == b"OPTIONS" and req_target == b"*":
                    path = b"*"
                else:
                    path = req_target if req_target.startswith(b"/") else (b"/" + req_target)

                h2_headers: list[tuple[bytes, bytes]] = [
                    (b":method", method),
                    (b":authority", authority),
                    (b":scheme", scheme),
                    (b":path", path),
                ]
                te_trailers_added = False
                cl_added = False
                for k_lc, v_val in parsed_headers:
                    if k_lc == b"host" or k_lc.startswith(b":"):
                        continue
                    if k_lc in _H1_HOP_BY_HOP_HEADERS or k_lc in extra_hop:
                        continue
                    if k_lc == b"content-length":
                        if req_chunked:
                            continue
                        if not cl_added and req_content_length is not None:
                            h2_headers.append((b"content-length", str(req_content_length).encode("ascii")))
                            cl_added = True
                        continue
                    if k_lc == b"te":
                        te_parts = [p.strip().lower() for p in v_val.split(b",")]
                        if b"trailers" in te_parts and not te_trailers_added:
                            h2_headers.append((b"te", b"trailers"))
                            te_trailers_added = True
                        continue
                    h2_headers.append((k_lc, v_val))

                has_body = req_chunked or (req_content_length is not None and req_content_length > 0)
                async with h2_lock:
                    if state["closed"] or state["goaway"]:
                        break
                    stream_id = conn.get_next_available_stream_id()
                    st = _H1H2StreamContext(
                        stream_id=stream_id,
                        method=method,
                        client_close=client_close,
                        req_body_complete=not has_body,
                        done_fut=loop.create_future(),
                    )
                    active_streams[stream_id] = st
                    conn.send_headers(stream_id, h2_headers, end_stream=not has_body)
                    out = conn.data_to_send()
                    if out:
                        upstream_w.write(out)
                        await upstream_w.drain()
                    state["last_io"] = time.monotonic()
                    state["pings_without_data"] = 0

                if req_chunked:
                    while True:
                        size_line = await client_r.readline()
                        if not size_line:
                            raise EOFError("Unexpected EOF in chunked request body")
                        size_hex = size_line.split(b";", 1)[0].strip()
                        if not size_hex or any(b not in b"0123456789abcdefABCDEF" for b in size_hex):
                            raise ValueError("Invalid chunk size in HTTP/1.1 request")
                        chunk_len = int(size_hex, 16)
                        if chunk_len < 0:
                            raise ValueError("Negative chunk size in HTTP/1.1 request")
                        if chunk_len == 0:
                            req_trailers: list[tuple[bytes, bytes]] = []
                            req_trailer_bytes = 0
                            while True:
                                tr_line = await client_r.readline()
                                if not tr_line or tr_line in (b"\r\n", b"\n"):
                                    break
                                req_trailer_bytes += len(tr_line)
                                if req_trailer_bytes > _MAX_H1_TRAILER_BYTES:
                                    raise ValueError("HTTP/1.1 chunked trailers exceed size limit")
                                if tr_line.lstrip().startswith(b":"):
                                    raise ValueError("Pseudo-header forbidden in HTTP/1.1 trailers")
                                if b":" in tr_line:
                                    tk, tv = tr_line.split(b":", 1)
                                    tk_lc = tk.strip().lower()
                                    if tk_lc.startswith(b":"):
                                        raise ValueError("Pseudo-header forbidden in HTTP/1.1 trailers")
                                    if tk_lc and tk_lc not in _H1_HOP_BY_HOP_HEADERS:
                                        req_trailers.append((tk_lc, tv.strip()))
                            st.req_body_complete = True
                            if req_trailers:
                                async with h2_lock:
                                    if not state["closed"] and not st.done_fut.done():
                                        conn.send_headers(stream_id, req_trailers, end_stream=True)
                                        out = conn.data_to_send()
                                        if out:
                                            upstream_w.write(out)
                                            await upstream_w.drain()
                                        state["last_io"] = time.monotonic()
                                        state["pings_without_data"] = 0
                            else:
                                await _send_h2_body_chunk(st, b"", end_stream=True)
                            break
                        rem = chunk_len
                        while rem > 0:
                            piece = await client_r.readexactly(min(65536, rem))
                            rem -= len(piece)
                            await _send_h2_body_chunk(st, piece, end_stream=False)
                        crlf = await client_r.readexactly(2)
                        if crlf != b"\r\n":
                            raise ValueError("Malformed chunked request body CRLF")
                elif req_content_length is not None and req_content_length > 0:
                    rem = req_content_length
                    while rem > 0:
                        piece = await client_r.readexactly(min(65536, rem))
                        rem -= len(piece)
                        if rem == 0:
                            st.req_body_complete = True
                        await _send_h2_body_chunk(st, piece, end_stream=(rem == 0))

                stream_ok = await st.done_fut
                if not stream_ok or st.client_close or not st.req_body_complete or state["goaway"]:
                    break
        except Exception:
            pass
        finally:
            state["closed"] = True
            flow_event.set()

    async def u2c() -> None:
        try:
            while not state["closed"]:
                raw = await upstream_r.read(65536)
                if not raw:
                    break
                wake_flow = False
                async with h2_lock:
                    events = conn.receive_data(raw)
                    for ev in events:
                        if isinstance(
                            ev,
                            (
                                InformationalResponseReceived,
                                ResponseReceived,
                                DataReceived,
                                TrailersReceived,
                            ),
                        ):
                            state["pings_without_data"] = 0
                        if isinstance(ev, DataReceived) and ev.flow_controlled_length > 0:
                            conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                        elif isinstance(ev, (WindowUpdated, RemoteSettingsChanged)):
                            wake_flow = True
                        elif isinstance(ev, ConnectionTerminated):
                            state["goaway"] = True
                            wake_flow = True
                    out = conn.data_to_send()
                    if out:
                        upstream_w.write(out)
                        await upstream_w.drain()
                    state["last_io"] = time.monotonic()

                if wake_flow:
                    flow_event.set()

                for ev in events:
                    if isinstance(ev, InformationalResponseReceived):
                        st = active_streams.get(ev.stream_id)
                        if st is None:
                            continue
                        status_b = b"100"
                        info_hdrs: list[bytes] = []
                        for hk, hv in ev.headers:
                            if hk == b":status":
                                status_b = hv
                            elif not hk.startswith(b":") and hk.lower() not in _H1_HOP_BY_HOP_HEADERS:
                                info_hdrs.append(hk + b": " + hv)
                        phrase = _http_status_phrase(status_b)
                        block = b"HTTP/1.1 " + status_b + b" " + phrase + b"\r\n"
                        if info_hdrs:
                            block += b"\r\n".join(info_hdrs) + b"\r\n"
                        block += b"\r\n"
                        async with client_lock:
                            client_w.write(block)
                            await client_w.drain()
                        now_io = time.monotonic()
                        st.last_client_io = now_io
                        state["last_io"] = now_io

                    elif isinstance(ev, ResponseReceived):
                        st = active_streams.get(ev.stream_id)
                        if st is None:
                            continue
                        status_b = b"200"
                        resp_hdrs: list[bytes] = []
                        cl_val: int | None = None
                        is_event_stream = False
                        content_encodings: list[bytes] = []
                        for hk, hv in ev.headers:
                            hk_lc = hk.lower()
                            if hk == b":status":
                                status_b = hv
                            elif hk.startswith(b":") or hk_lc in _H1_HOP_BY_HOP_HEADERS:
                                continue
                            else:
                                if hk_lc == b"content-type" and b"text/event-stream" in hv.lower():
                                    is_event_stream = True
                                if hk_lc == b"content-encoding":
                                    for enc in hv.split(b","):
                                        enc_lc = enc.strip().lower()
                                        if enc_lc:
                                            content_encodings.append(enc_lc)
                                if hk_lc == b"content-length" and cl_val is None:
                                    try:
                                        cl_val = max(0, int(hv.strip()))
                                    except ValueError:
                                        continue
                                resp_hdrs.append(hk + b": " + hv)

                        try:
                            status_int = int(status_b)
                        except ValueError:
                            status_int = 200
                        st.bodyless = status_int in (204, 304) or st.method == b"HEAD"
                        if (not st.req_body_complete and status_int >= 400) or bool(state["goaway"]):
                            st.client_close = True
                        if st.bodyless:
                            st.use_chunked = False
                            st.expected_length = None
                        elif cl_val is not None:
                            st.use_chunked = False
                            st.expected_length = cl_val
                        else:
                            st.use_chunked = True
                            st.expected_length = None
                            resp_hdrs.append(b"Transfer-Encoding: chunked")

                        is_unencoded_sse = not content_encodings or all(enc == b"identity" for enc in content_encodings)
                        st.is_sse = status_int == 200 and is_event_stream and st.use_chunked and is_unencoded_sse
                        resp_hdrs.append(b"Connection: close" if st.client_close else b"Connection: keep-alive")
                        phrase = _http_status_phrase(status_b)
                        block = (
                            b"HTTP/1.1 "
                            + status_b
                            + b" "
                            + phrase
                            + b"\r\n"
                            + b"\r\n".join(resp_hdrs)
                            + b"\r\n\r\n"
                        )
                        st.headers_sent = True
                        async with client_lock:
                            client_w.write(block)
                            await client_w.drain()
                        now_io = time.monotonic()
                        st.last_client_io = now_io
                        state["last_io"] = now_io

                    elif isinstance(ev, DataReceived):
                        st = active_streams.get(ev.stream_id)
                        if st is None or not ev.data or st.bodyless:
                            continue
                        st.bytes_sent += len(ev.data)
                        st.tail_bytes = (st.tail_bytes + ev.data)[-4:]
                        if st.use_chunked:
                            payload = f"{len(ev.data):x}\r\n".encode("ascii") + ev.data + b"\r\n"
                        else:
                            payload = ev.data
                        async with client_lock:
                            client_w.write(payload)
                            await client_w.drain()
                        now_io = time.monotonic()
                        st.last_client_io = now_io
                        state["last_io"] = now_io

                    elif isinstance(ev, TrailersReceived):
                        st = active_streams.get(ev.stream_id)
                        if st is not None:
                            for hk, hv in ev.headers:
                                if hk.startswith(b":") or hk.lower() in _H1_HOP_BY_HOP_HEADERS:
                                    continue
                                entry_size = len(hk) + len(hv) + 4
                                if st.trailer_bytes + entry_size > _MAX_H1_TRAILER_BYTES:
                                    break
                                st.trailer_bytes += entry_size
                                st.trailers.append((hk, hv))

                    elif isinstance(ev, PingAckReceived):
                        if sse_keepalive_interval > 0 and ev.ping_data.startswith(b"cproxy"):
                            now_ack = time.monotonic()
                            for st in list(active_streams.values()):
                                if (
                                    st.headers_sent
                                    and st.is_sse
                                    and st.use_chunked
                                    and not st.bodyless
                                    and not st.chunk_terminated
                                    and (st.bytes_sent == 0 or st.tail_bytes.endswith((b"\n\n", b"\r\n\r\n")))
                                    and (now_ack - st.last_client_io) >= sse_keepalive_interval
                                ):
                                    async with client_lock:
                                        if not st.chunk_terminated and not state["closed"]:
                                            client_w.write(b"2\r\n\n\n\r\n")
                                            await client_w.drain()
                                            st.tail_bytes = (st.tail_bytes + b"\n\n")[-4:]
                                            st.last_client_io = time.monotonic()

                    elif isinstance(ev, StreamEnded):
                        st = active_streams.pop(ev.stream_id, None)
                        if st is None:
                            continue
                        if (
                            not st.bodyless
                            and st.expected_length is not None
                            and st.bytes_sent != st.expected_length
                        ):
                            state["closed"] = True
                            flow_event.set()
                            if not st.done_fut.done():
                                st.done_fut.set_result(False)
                            return
                        if st.use_chunked and not st.chunk_terminated:
                            end_chunk = b"0\r\n"
                            for tk, tv in st.trailers:
                                end_chunk += tk + b": " + tv + b"\r\n"
                            end_chunk += b"\r\n"
                            st.chunk_terminated = True
                            async with client_lock:
                                client_w.write(end_chunk)
                                await client_w.drain()
                        now_io = time.monotonic()
                        st.last_client_io = now_io
                        state["last_io"] = now_io
                        flow_event.set()
                        if not st.done_fut.done():
                            st.done_fut.set_result(True)
                        if state["goaway"] and not active_streams:
                            state["closed"] = True
                            return

                    elif isinstance(ev, StreamReset):
                        st = active_streams.pop(ev.stream_id, None)
                        state["closed"] = True
                        flow_event.set()
                        if st is not None and not st.done_fut.done():
                            st.done_fut.set_result(False)
                        return

                    elif isinstance(ev, ConnectionTerminated):
                        async with h2_lock:
                            state["goaway"] = True
                        flow_event.set()
                        err_code = int(ev.error_code) if ev.error_code is not None else 0
                        if err_code != 0:
                            for sid in list(active_streams):
                                rst_st = active_streams.pop(sid, None)
                                if rst_st is not None and not rst_st.done_fut.done():
                                    rst_st.done_fut.set_result(False)
                            state["closed"] = True
                            return
                        last_sid = int(ev.last_stream_id) if ev.last_stream_id is not None else 0
                        rejected = [
                            sid for sid in list(active_streams) if sid > last_sid
                        ]
                        for sid in rejected:
                            rst_st = active_streams.pop(sid, None)
                            if rst_st is not None and not rst_st.done_fut.done():
                                rst_st.done_fut.set_result(False)
                        if not active_streams:
                            state["closed"] = True
                            return
        except Exception:
            pass
        finally:
            state["closed"] = True
            flow_event.set()
            for st in list(active_streams.values()):
                if not st.done_fut.done():
                    st.done_fut.set_result(False)

    async def pinger() -> None:
        seq = 0
        eff_idle = idle_ping_interval if idle_ping_interval > 0 else ping_interval
        min_iv = min(ping_interval, eff_idle) if eff_idle > 0 else ping_interval
        tick = min(1.0, max(0.02, min_iv / 4.0))
        try:
            while not state["closed"] and not state["goaway"]:
                await asyncio.sleep(tick)
                if state["closed"] or state["goaway"]:
                    break
                client_read_broken = client_r.exception() is not None or (
                    client_r.at_eof() and any(not st.req_body_complete for st in active_streams.values())
                )
                if active_streams and (client_read_broken or client_w.is_closing()):
                    state["closed"] = True
                    flow_event.set()
                    for st in list(active_streams.values()):
                        if not st.done_fut.done():
                            st.done_fut.set_result(False)
                    break
                threshold = ping_interval if active_streams else eff_idle
                if threshold <= 0:
                    continue
                max_strikes = H2_MAX_PINGS_WITHOUT_DATA if active_streams else H2_MAX_IDLE_PINGS
                if int(state["pings_without_data"]) >= max_strikes:
                    continue
                if (time.monotonic() - float(state["last_io"])) >= threshold:
                    sent_ping = False
                    async with h2_lock:
                        if state["closed"] or state["goaway"]:
                            break
                        max_strikes = H2_MAX_PINGS_WITHOUT_DATA if active_streams else H2_MAX_IDLE_PINGS
                        if (
                            int(state["pings_without_data"]) < max_strikes
                            and (time.monotonic() - float(state["last_io"])) >= threshold
                        ):
                            seq = (seq + 1) % 100
                            conn.ping(f"cproxy{seq:02d}".encode("ascii"))
                            out = conn.data_to_send()
                            if out:
                                upstream_w.write(out)
                                await upstream_w.drain()
                            state["last_io"] = time.monotonic()
                            state["pings_without_data"] = int(state["pings_without_data"]) + 1
                            sent_ping = True
                    if sent_ping:
                        _schedule_h2_keepalive_stats_flush(stats_path, deltas={"pings_sent": 1})
        except Exception:
            pass

    c2u_task = asyncio.create_task(c2u())
    u2c_task = asyncio.create_task(u2c())
    pinger_task = asyncio.create_task(pinger())
    all_tasks = (c2u_task, u2c_task, pinger_task)
    try:
        done, _pending = await asyncio.wait(
            (c2u_task, u2c_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in done:
            if not t.cancelled():
                t.exception()
    finally:
        state["closed"] = True
        flow_event.set()
        for t in all_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        await _flush_pending_stats_on_exit(stats_path)


def _parse_connect_authority(authority: str) -> tuple[str, int]:
    """解析并校验 HTTP CONNECT authority（支持域名、IPv4 与 `[IPv6]:port`）。"""
    raw = authority.strip()
    if not raw or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("Invalid CONNECT authority")
    if raw.startswith("["):
        bracket_end = raw.find("]")
        if bracket_end <= 1:
            raise ValueError("Malformed IPv6 CONNECT authority")
        host_part = raw[1:bracket_end]
        rest = raw[bracket_end + 1 :]
        if not rest:
            port_str = ""
        elif rest.startswith(":"):
            port_str = rest[1:]
        else:
            raise ValueError("Malformed IPv6 CONNECT port separator")
        try:
            ip_obj = ipaddress.IPv6Address(host_part)
        except ValueError as exc:
            raise ValueError("Invalid IPv6 address in CONNECT") from exc
        host = str(ip_obj)
    else:
        if ":" in raw:
            host_part, port_str = raw.rsplit(":", 1)
            if ":" in host_part:
                raise ValueError("Unbracketed IPv6 address in CONNECT")
        else:
            host_part, port_str = raw, ""
        host = host_part.strip().lower()
        if not host or any(ch in host for ch in ("/", "\\", "@", "?", "#")):
            raise ValueError("Invalid host in CONNECT")
        try:
            encoded_host = host.encode("idna")
        except UnicodeError as exc:
            raise ValueError("Invalid IDNA host in CONNECT") from exc
        if not encoded_host or len(encoded_host) > 255:
            raise ValueError("CONNECT host exceeds 255 bytes")

    if not port_str:
        port = 443
    else:
        if not port_str.isascii() or not port_str.isdigit():
            raise ValueError("Invalid port in CONNECT")
        port = int(port_str)
    if not (1 <= port <= 65535):
        raise ValueError("CONNECT port out of range 1..65535")
    return host, port


async def _connect_upstream_socks5(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    target_host: str,
    target_port: int,
) -> bool:
    """通过 SOCKS5 协议向上游 mihomo mixed-port 发起建连（以区分于客户端 HTTP CONNECT / TUN 入站）。"""
    if not (1 <= target_port <= 65535):
        return False
    writer.write(b"\x05\x01\x00")
    await writer.drain()
    auth_resp = await asyncio.wait_for(reader.readexactly(2), timeout=10.0)
    if auth_resp != b"\x05\x00":
        return False
    addr_part: bytes
    try:
        ip_obj = ipaddress.ip_address(target_host)
    except ValueError:
        try:
            host_bytes = target_host.encode("idna")
        except UnicodeError:
            return False
        if not host_bytes or len(host_bytes) > 255:
            return False
        addr_part = b"\x03" + bytes([len(host_bytes)]) + host_bytes
    else:
        if isinstance(ip_obj, ipaddress.IPv4Address):
            addr_part = b"\x01" + ip_obj.packed
        else:
            addr_part = b"\x04" + ip_obj.packed
    req = b"\x05\x01\x00" + addr_part + target_port.to_bytes(2, "big")
    writer.write(req)
    await writer.drain()
    hdr = await asyncio.wait_for(reader.readexactly(4), timeout=15.0)
    if hdr[1] != 0x00:
        return False
    atyp = hdr[3]
    if atyp == 0x01:
        await asyncio.wait_for(reader.readexactly(6), timeout=5.0)
    elif atyp == 0x03:
        dlen = (await asyncio.wait_for(reader.readexactly(1), timeout=5.0))[0]
        await asyncio.wait_for(reader.readexactly(dlen + 2), timeout=5.0)
    elif atyp == 0x04:
        await asyncio.wait_for(reader.readexactly(18), timeout=5.0)
    else:
        return False
    return True


class H2KeepaliveProxy:
    def __init__(
        self,
        tls_dir: Path,
        *,
        listen_host: str = DEFAULT_KEEPALIVE_HOST,
        listen_port: int = DEFAULT_KEEPALIVE_PORT,
        upstream_host: str = DEFAULT_UPSTREAM_PROXY_HOST,
        upstream_port: int = DEFAULT_UPSTREAM_PROXY_PORT,
        upstream_protocol: str = "socks5",
        ping_interval: float | None = None,
        h2_ping_interval: float | None = None,
        idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
        sse_keepalive_interval: float = SSE_DOWNSTREAM_KEEPALIVE_SEC,
        install_system_trust: bool = True,
        allow_user_prompt: bool = False,
        require_system_trust: bool = False,
        stats_path: Path | None = None,
    ) -> None:
        self.tls_dir = tls_dir
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.upstream_protocol = upstream_protocol
        self.ping_interval = PING_INTERVAL_SEC if ping_interval is None else ping_interval
        self.h2_ping_interval = (
            h2_ping_interval
            if h2_ping_interval is not None
            else (H2_PING_INTERVAL_SEC if ping_interval is None else ping_interval)
        )
        self.idle_ping_interval = idle_ping_interval
        self.sse_keepalive_interval = sse_keepalive_interval
        self.require_system_trust = require_system_trust
        self.stats_path = stats_path
        ca_crt, leaf_crt, leaf_key, trust_mtime = ensure_local_ca_and_leaf_cert(
            tls_dir,
            install_system_trust=install_system_trust,
            allow_user_prompt=allow_user_prompt,
        )
        self.ca_cert_path = ca_crt
        self.trust_installed_mtime = trust_mtime
        self._ca_trusted_cached = is_local_ca_trusted(ca_crt)
        self._ca_trust_checked_at = time.monotonic()
        self._passthrough_until: dict[str, float] = {}
        self._active_tasks: set[asyncio.Task[object]] = set()
        self.server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_ssl.load_cert_chain(certfile=str(leaf_crt), keyfile=str(leaf_key))
        self.server_ssl.set_alpn_protocols(["h2", "http/1.1"])
        self.client_ssl = _upstream_client_context(["h2", "http/1.1"])
        self.client_ssl_h1 = _upstream_client_context(["http/1.1"])

    def is_ca_trusted(self) -> bool:
        if self._ca_trusted_cached:
            return True
        now = time.monotonic()
        if (now - self._ca_trust_checked_at) >= 15.0:
            self._ca_trust_checked_at = now
            self._ca_trusted_cached = is_local_ca_trusted(self.ca_cert_path)
            if self._ca_trusted_cached:
                self.trust_installed_mtime = time.time()
        return self._ca_trusted_cached

    async def handle_client(
        self,
        client_r: asyncio.StreamReader,
        client_w: asyncio.StreamWriter,
    ) -> None:
        cur_task = asyncio.current_task()
        if cur_task is not None:
            self._active_tasks.add(cur_task)
        upstream_w: asyncio.StreamWriter | None = None
        counted_active_tls = False
        counted_active_pass = False
        try:
            req_head = await asyncio.wait_for(client_r.readuntil(b"\r\n\r\n"), timeout=10.0)
            first_line = req_head.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
            parts = first_line.split()
            if len(parts) >= 2 and parts[0].upper() in ("GET", "HEAD") and "generate_204" in parts[1]:
                client_w.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
                await client_w.drain()
                return
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                client_w.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                await client_w.drain()
                return
            try:
                target_host, target_port = _parse_connect_authority(parts[1])
            except ValueError:
                client_w.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                await client_w.drain()
                return

            now_mono = time.monotonic()
            host_cooldown = self._passthrough_until.get(target_host, 0.0) > now_mono
            ca_blocked = self.require_system_trust and not (
                self._ca_trusted_cached or await asyncio.to_thread(self.is_ca_trusted)
            )
            passthrough = (
                ca_blocked
                or host_cooldown
                or target_host not in KEEPALIVE_HOSTS
                or target_port != 443
            )
            if not passthrough and target_host in (CLOUDCODE_HOST, "aicode.googleapis.com"):
                passthrough = await asyncio.to_thread(
                    client_prefers_passthrough,
                    self.trust_installed_mtime,
                    self.upstream_port,
                )

            upstream_r, up_w = await asyncio.wait_for(
                asyncio.open_connection(self.upstream_host, self.upstream_port),
                timeout=10.0,
            )
            upstream_w = up_w
            if self.upstream_protocol == "socks5":
                ok = await _connect_upstream_socks5(upstream_r, up_w, target_host, target_port)
                if not ok:
                    client_w.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                    await client_w.drain()
                    return
            else:
                formatted_host = f"[{target_host}]" if ":" in target_host else target_host
                connect_req = (
                    f"CONNECT {formatted_host}:{target_port} HTTP/1.1\r\n"
                    f"Host: {formatted_host}:{target_port}\r\n\r\n"
                ).encode("ascii")
                up_w.write(connect_req)
                await up_w.drain()
                up_resp = await asyncio.wait_for(upstream_r.readuntil(b"\r\n\r\n"), timeout=15.0)
                if b" 200 " not in up_resp.split(b"\r\n", 1)[0]:
                    client_w.write(up_resp)
                    await client_w.drain()
                    return

            client_w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_w.drain()

            if passthrough:
                if target_host in KEEPALIVE_HOSTS:
                    counted_active_pass = True
                    await _update_h2_keepalive_stats_async(
                        self.stats_path,
                        deltas={"passthrough_sessions": 1, "active_passthrough": 1},
                    )
                await asyncio.gather(
                    _pipe_raw(client_r, up_w),
                    _pipe_raw(upstream_r, client_w),
                )
                return

            try:
                await client_w.start_tls(self.server_ssl)
            except ssl.SSLError as exc:
                # 若客户端（如未配置 NODE_EXTRA_CA_CERTS 的原生 claude.exe）拒绝本地叶子证书，
                # 短期降级该主机为透明 TCP 直通，确保客户端重试立即成功而非锁死。
                err_text = str(exc).lower()
                if target_host == ANTHROPIC_API_HOST and any(
                    tok in err_text for tok in ("unknown ca", "unknown_ca", "certificate unknown", "bad certificate")
                ):
                    self._passthrough_until[target_host] = time.monotonic() + 300.0
                return

            cli_ssl_obj = client_w.get_extra_info("ssl_object")
            cli_alpn = cli_ssl_obj.selected_alpn_protocol() if cli_ssl_obj else None
            want_h2 = cli_alpn == "h2" or (target_host in H1_TO_H2_HOSTS and _has_hyper_h2())
            up_ssl_ctx = self.client_ssl if want_h2 else self.client_ssl_h1

            await up_w.start_tls(up_ssl_ctx, server_hostname=target_host)

            counted_active_tls = True
            await _update_h2_keepalive_stats_async(self.stats_path, deltas={"active_sessions": 1})

            ssl_obj = up_w.get_extra_info("ssl_object")
            alpn = ssl_obj.selected_alpn_protocol() if ssl_obj else None
            if cli_alpn == "h2" and alpn == "h2":
                await _forward_h2_frames_with_ping(
                    client_r,
                    client_w,
                    upstream_r,
                    up_w,
                    ping_interval=self.h2_ping_interval,
                    stats_path=self.stats_path,
                )
            elif cli_alpn != "h2" and alpn == "h2" and target_host in H1_TO_H2_HOSTS:
                await _bridge_http1_client_to_h2_upstream(
                    client_r,
                    client_w,
                    upstream_r,
                    up_w,
                    target_host=target_host,
                    ping_interval=self.h2_ping_interval,
                    idle_ping_interval=self.idle_ping_interval,
                    sse_keepalive_interval=self.sse_keepalive_interval,
                    stats_path=self.stats_path,
                )
            else:
                await _forward_http1_or_ws_with_ping(
                    client_r,
                    client_w,
                    upstream_r,
                    up_w,
                    ping_interval=self.ping_interval,
                    idle_ping_interval=self.idle_ping_interval,
                    stats_path=self.stats_path,
                )
        except Exception:
            pass
        finally:
            dec_deltas: dict[str, int] = {}
            if counted_active_tls:
                dec_deltas["active_sessions"] = -1
            if counted_active_pass:
                dec_deltas["active_passthrough"] = -1
            if dec_deltas and self.stats_path is not None:
                _queue_h2_keepalive_stats(self.stats_path, deltas=dec_deltas)
                try:
                    await asyncio.to_thread(_flush_h2_keepalive_stats_sync, self.stats_path)
                except Exception:
                    pass
            for w in (client_w, upstream_w):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass
            if cur_task is not None:
                self._active_tasks.discard(cur_task)


async def run_h2_keepalive_server(
    tls_dir: Path,
    *,
    listen_host: str = DEFAULT_KEEPALIVE_HOST,
    listen_port: int = DEFAULT_KEEPALIVE_PORT,
    upstream_host: str = DEFAULT_UPSTREAM_PROXY_HOST,
    upstream_port: int = DEFAULT_UPSTREAM_PROXY_PORT,
    ping_interval: float | None = None,
    h2_ping_interval: float | None = None,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    sse_keepalive_interval: float = SSE_DOWNSTREAM_KEEPALIVE_SEC,
    pid_path: Path | None = None,
    install_system_trust: bool = True,
    allow_user_prompt: bool = False,
    require_system_trust: bool = True,
) -> None:
    stats_path = h2_keepalive_stats_file(pid_path.parent) if pid_path is not None else None
    proxy = H2KeepaliveProxy(
        tls_dir,
        listen_host=listen_host,
        listen_port=listen_port,
        upstream_host=upstream_host,
        upstream_port=upstream_port,
        ping_interval=ping_interval,
        h2_ping_interval=h2_ping_interval,
        idle_ping_interval=idle_ping_interval,
        sse_keepalive_interval=sse_keepalive_interval,
        install_system_trust=install_system_trust,
        allow_user_prompt=allow_user_prompt,
        require_system_trust=require_system_trust,
        stats_path=stats_path,
    )
    server = await asyncio.start_server(proxy.handle_client, listen_host, listen_port, limit=262144)
    my_pid = str(os.getpid())
    if pid_path is not None:
        try:
            _atomic_write_text(pid_path, f"{my_pid}\n", mode=0o600)
            await _update_h2_keepalive_stats_async(
                stats_path,
                overrides={"active_sessions": 0, "active_passthrough": 0},
            )
        except OSError:
            pass
    try:
        async with server:
            await server.serve_forever()
    finally:
        active = list(proxy._active_tasks)
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        await _flush_pending_stats_on_exit(stats_path)
        if pid_path is not None:
            try:
                if pid_path.exists() and pid_path.read_text(encoding="utf-8").strip() == my_pid:
                    pid_path.unlink(missing_ok=True)
            except OSError:
                pass


def h2_keepalive_pid_file(state_dir: Path) -> Path:
    return state_dir / "h2-keepalive.pid"


def is_h2_keepalive_running(
    state_dir: Path,
    *,
    host: str = DEFAULT_KEEPALIVE_HOST,
    port: int = DEFAULT_KEEPALIVE_PORT,
) -> bool:
    import socket

    pid_path = h2_keepalive_pid_file(state_dir)
    if not pid_path.exists():
        return False
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        if not _is_pid_alive(pid):
            return False
    except (OSError, ValueError):
        return False
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


def ensure_h2_keepalive_daemon(
    data_dir: Path,
    state_dir: Path,
    *,
    listen_port: int = DEFAULT_KEEPALIVE_PORT,
    upstream_port: int = DEFAULT_UPSTREAM_PROXY_PORT,
) -> bool:
    """确保本地 H2/WebSocket PING 保活网关守护进程已在后台监听。"""
    try:
        listen_port_int = int(listen_port)
        upstream_port_int = int(upstream_port)
    except (TypeError, ValueError):
        return False
    if not (1 <= listen_port_int <= 65535) or not (1 <= upstream_port_int <= 65535):
        return False

    if is_h2_keepalive_running(state_dir, port=listen_port_int):
        return True
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "h2-keepalive.log"
    pid_path = h2_keepalive_pid_file(state_dir)
    tls_dir = data_dir / "tls"

    exe_path = Path(sys.executable)
    if sys.platform == "win32":
        daemon_candidate = exe_path.parent / "cproxy-daemon.exe"
        if daemon_candidate.is_file():
            exe_path = daemon_candidate

    code = (
        "import asyncio; from pathlib import Path; "
        "from cproxy.services.h2_keepalive import run_h2_keepalive_server; "
        f"asyncio.run(run_h2_keepalive_server(Path({str(tls_dir)!r}), "
        f"listen_port={listen_port_int}, upstream_port={upstream_port_int}, "
        f"pid_path=Path({str(pid_path)!r})))"
    )
    try:
        with log_path.open("a", encoding="utf-8") as log_handle:
            if sys.platform == "win32":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                    subprocess, "DETACHED_PROCESS", 0
                )
                subprocess.Popen(
                    [str(exe_path), "-c", code],
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=log_handle,
                    creationflags=creationflags,
                )
            else:
                subprocess.Popen(
                    [str(exe_path), "-c", code],
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=log_handle,
                    start_new_session=True,
                )
        for _ in range(25):
            time.sleep(0.1)
            if is_h2_keepalive_running(state_dir, port=listen_port_int):
                return True
    except Exception:
        return False
    return False
