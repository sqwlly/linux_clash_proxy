"""本地 H2/WebSocket 保活网关的 Root CA 与多域名叶子证书生成与信任库管理。

Root CA 默认施加 critical X.509 `NameConstraints`（仅允许 AI 域名子树），
并支持 `cryptography` 主路径与 `openssl` CLI 回退路径。
"""

from __future__ import annotations

import logging
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..config import advisory_file_lock, atomic_write_bytes, atomic_write_text

logger = logging.getLogger(__name__)

CLOUDCODE_HOST = "daily-cloudcode-pa.googleapis.com"
ANTHROPIC_API_HOST = "api.anthropic.com"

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
CA_PERMITTED_DNS_SUBTREES = (
    "googleapis.com",
    "chatgpt.com",
    "openai.com",
    "anthropic.com",
)
LEAF_SAN_VERSION = "v3:googleapis+chatgpt+openai+anthropic"
CA_COMMON_NAME = "cproxy Local H2 Keepalive CA"

_SYSTEM_CA_ANCHOR_PATHS = (
    Path("/etc/pki/ca-trust/source/anchors/cproxy-h2-ca.crt"),
    Path("/usr/local/share/ca-certificates/cproxy-h2-ca.crt"),
)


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


def _win_no_window_kwargs(*, subprocess_mod: Any = subprocess) -> dict[str, Any]:
    if sys.platform == "win32":
        flags = getattr(subprocess_mod, "CREATE_NO_WINDOW", 0)
        if flags:
            return {"creationflags": flags}
    return {}


def is_local_ca_trusted(
    ca_crt: Path,
    *,
    anchor_paths: tuple[Path, ...] = _SYSTEM_CA_ANCHOR_PATHS,
) -> bool:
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

    for anchor in anchor_paths:
        try:
            if anchor.is_file() and ssl.PEM_cert_to_DER_cert(anchor.read_text(encoding="utf-8")) == target_der:
                return True
        except Exception:
            continue
    return False


def _leaf_cert_needs_renewal(
    leaf_crt: Path,
    san_marker: Path,
    *,
    leaf_key: Path | None = None,
    ca_crt: Path | None = None,
    run_fn: Callable[..., Any] | None = None,
    subprocess_mod: Any = subprocess,
) -> bool:
    if not leaf_crt.is_file() or not san_marker.is_file():
        return True
    try:
        if san_marker.read_text(encoding="utf-8").strip() != LEAF_SAN_VERSION:
            return True
    except OSError:
        return True
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        cert = x509.load_pem_x509_certificate(leaf_crt.read_bytes())
        not_after = getattr(cert, "not_valid_after_utc", None)
        if not_after is None:
            not_after = cert.not_valid_after.replace(tzinfo=UTC)
        if (not_after - datetime.now(UTC)) < timedelta(days=30):
            return True
        if leaf_key is not None and leaf_key.is_file():
            priv = serialization.load_pem_private_key(leaf_key.read_bytes(), password=None)
            cert_pub = cert.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            priv_pub = priv.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            if cert_pub != priv_pub:
                return True
        if ca_crt is not None and ca_crt.is_file():
            ca_cert = x509.load_pem_x509_certificate(ca_crt.read_bytes())
            if cert.issuer != ca_cert.subject:
                return True
    except ImportError:
        pass
    except Exception:
        return True
    runner = run_fn or subprocess_mod.run
    try:
        proc = runner(
            ["openssl", "x509", "-checkend", str(30 * 86400), "-noout", "-in", str(leaf_crt)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            **_win_no_window_kwargs(subprocess_mod=subprocess_mod),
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

    now = datetime.now(UTC)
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
                x509.NameConstraints(
                    permitted_subtrees=[x509.DNSName(domain) for domain in CA_PERMITTED_DNS_SUBTREES],
                    excluded_subtrees=None,
                ),
                critical=True,
            )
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
        atomic_write_bytes(
            ca_key_path,
            ca_priv.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            ),
            mode=0o600,
        )
        atomic_write_bytes(ca_crt_path, ca_cert.public_bytes(serialization.Encoding.PEM), mode=0o644)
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
        atomic_write_bytes(
            leaf_key_path,
            leaf_priv.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            ),
            mode=0o600,
        )
        atomic_write_bytes(leaf_crt_path, leaf_cert.public_bytes(serialization.Encoding.PEM), mode=0o644)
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
    run_fn: Callable[..., Any] | None = None,
    subprocess_mod: Any = subprocess,
) -> None:
    runner = run_fn or subprocess_mod.run
    win_kw = _win_no_window_kwargs(subprocess_mod=subprocess_mod)
    if need_ca:
        tmp_ca_key = _make_temp_file(tls_dir, ".cproxy-h2-ca.key.", ".tmp", mode=0o600)
        tmp_ca_crt = _make_temp_file(tls_dir, ".cproxy-h2-ca.crt.", ".tmp", mode=0o644)
        tmp_ca_cfg = _make_temp_file(tls_dir, ".cproxy-h2-ca.cnf.", ".tmp", mode=0o600)
        try:
            nc_entries = ",".join(f"permitted;DNS:{domain}" for domain in CA_PERMITTED_DNS_SUBTREES)
            tmp_ca_cfg.write_text(
                "[req]\n"
                "distinguished_name=dn\n"
                "x509_extensions=v3_ca\n"
                "prompt=no\n"
                "[dn]\n"
                f"CN={CA_COMMON_NAME}\n"
                "[v3_ca]\n"
                "basicConstraints=critical,CA:TRUE,pathlen:0\n"
                "keyUsage=critical,digitalSignature,keyCertSign,cRLSign\n"
                "subjectKeyIdentifier=hash\n"
                "authorityKeyIdentifier=keyid:always,issuer\n"
                f"nameConstraints=critical,{nc_entries}\n",
                encoding="utf-8",
            )
            runner(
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
                    "-config",
                    str(tmp_ca_cfg),
                    "-extensions",
                    "v3_ca",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30.0,
                **win_kw,
            )
            if sys.platform != "win32":
                os.chmod(tmp_ca_key, 0o600)
                os.chmod(tmp_ca_crt, 0o644)
            os.replace(tmp_ca_key, ca_key_path)
            os.replace(tmp_ca_crt, ca_crt_path)
        finally:
            for p in (tmp_ca_cfg, tmp_ca_key, tmp_ca_crt):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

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
            runner(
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
                timeout=30.0,
                **win_kw,
            )
            runner(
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
                timeout=30.0,
                **win_kw,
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
    anchor_paths: tuple[Path, ...] = _SYSTEM_CA_ANCHOR_PATHS,
    run_fn: Callable[..., Any] | None = None,
    subprocess_mod: Any = subprocess,
) -> None:
    runner = run_fn or subprocess_mod.run
    if sys.platform == "win32":
        if is_local_ca_trusted(ca_crt, anchor_paths=anchor_paths):
            if not trust_marker.exists():
                atomic_write_text(trust_marker, str(time.time()), mode=0o600)
            return
        creationflags = getattr(subprocess_mod, "CREATE_NO_WINDOW", 0)
        if is_windows_admin():
            runner(
                ["certutil.exe", "-addstore", "-f", "Root", str(ca_crt)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15.0,
                creationflags=creationflags,
            )
        elif allow_user_prompt:
            runner(
                ["certutil.exe", "-user", "-addstore", "-f", "Root", str(ca_crt)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60.0,
                creationflags=creationflags,
            )
        if is_local_ca_trusted(ca_crt, anchor_paths=anchor_paths):
            atomic_write_text(trust_marker, str(time.time()), mode=0o600)
        return

    if not _is_posix_root():
        if not is_local_ca_trusted(ca_crt, anchor_paths=anchor_paths):
            logger.warning(
                "local H2 keepalive CA (%s) is not trusted in system store; run installer as root or set SSL_CERT_FILE",
                ca_crt,
            )
        return

    rhel_dir = Path("/etc/pki/ca-trust/source/anchors")
    deb_dir = Path("/usr/local/share/ca-certificates")
    for anchor_dir, cmd in ((rhel_dir, ["update-ca-trust"]), (deb_dir, ["update-ca-certificates"])):
        if anchor_dir.is_dir():
            anchor_file = anchor_dir / "cproxy-h2-ca.crt"
            need_update = not anchor_file.exists() or anchor_file.read_bytes() != ca_crt.read_bytes()
            if need_update:
                shutil.copyfile(ca_crt, anchor_file)
                try:
                    os.chmod(anchor_file, 0o644)
                except OSError:
                    pass
                proc = runner(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30.0)
                if getattr(proc, "returncode", 1) == 0:
                    atomic_write_text(trust_marker, str(time.time()), mode=0o600)
                else:
                    logger.warning("failed to update system CA trust with %s (rc=%s)", cmd[0], getattr(proc, "returncode", "?"))
            elif not trust_marker.exists():
                atomic_write_text(trust_marker, str(anchor_file.stat().st_mtime), mode=0o600)
            break


def ensure_local_ca_and_leaf_cert(
    tls_dir: Path,
    *,
    install_system_trust: bool = True,
    allow_user_prompt: bool = False,
    anchor_paths: tuple[Path, ...] = _SYSTEM_CA_ANCHOR_PATHS,
    run_fn: Callable[..., Any] | None = None,
    subprocess_mod: Any = subprocess,
) -> tuple[Path, Path, Path, float]:
    """确保本地 H2/WebSocket 保活网关的 Root CA 与多域名叶子证书（Cloud Code + ChatGPT/Codex + Claude）就绪。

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

    with advisory_file_lock(tls_dir / ".certs.lock", timeout=30.0):
        need_ca = not ca_crt.exists() or not ca_key.exists()
        need_leaf = (
            need_ca
            or not leaf_key.exists()
            or _leaf_cert_needs_renewal(
                leaf_crt,
                san_marker,
                leaf_key=leaf_key,
                ca_crt=ca_crt,
                run_fn=run_fn,
                subprocess_mod=subprocess_mod,
            )
        )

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
                    run_fn=run_fn,
                    subprocess_mod=subprocess_mod,
                )
            atomic_write_text(san_marker, f"{LEAF_SAN_VERSION}\n", mode=0o644)
            if need_ca:
                trust_marker.unlink(missing_ok=True)

        if sys.platform != "win32":
            for key_path in (ca_key, leaf_key):
                if key_path.exists():
                    try:
                        os.chmod(key_path, 0o600)
                    except OSError:
                        pass

        if install_system_trust:
            _install_system_ca_trust(
                ca_crt,
                trust_marker,
                allow_user_prompt=allow_user_prompt,
                anchor_paths=anchor_paths,
                run_fn=run_fn,
                subprocess_mod=subprocess_mod,
            )

    anchor_file = None
    try:
        target_der = ssl.PEM_cert_to_DER_cert(ca_crt.read_text(encoding="utf-8"))
        for candidate in anchor_paths:
            if candidate.is_file() and ssl.PEM_cert_to_DER_cert(candidate.read_text(encoding="utf-8")) == target_der:
                anchor_file = candidate
                break
    except Exception:
        anchor_file = None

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
