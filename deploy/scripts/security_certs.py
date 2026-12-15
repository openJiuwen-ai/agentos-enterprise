#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentOS 请求认证证书助手（证书路径 / 校验 / 部署侧解密分发）。

职责（只处理证书，不启动/停止任何组件）：
  - 读取 deploy/config.yaml 的 security.certificate_path 开关；
  - 校验 manager external 证书目录的布局、权限、有效期、SAN、EKU、
    私钥匹配、证书链与密钥强度（fail-closed，问题项可定位）；
  - 通过 agentos_certs / CBB UDS 解开口令加密私钥，把 0600 明文副本
    落到受保护运行目录（默认 /run/agentos/certs，tmpfs）；
  - 生成稳定的路径契约 material.env，供 agent-runtime/afs/etcd/redis 等
    部署脚本读取（各组件不再自行解密或解析 cert.json）；
  - clean 在停机流程中删除明文副本。

本脚本不生成、不续签、不分发证书，也不记录私钥/口令明文。

用法（agentos.sh 内部调用）：
  security_certs.py check   --config <yaml> [--node-ip IP] [--profiles internal,common]
  security_certs.py prepare --config <yaml> [--node-ip IP] [--profiles ...] [--runtime-dir DIR]
  security_certs.py clean   [--runtime-dir DIR] [--force]
  security_certs.py env     [--runtime-dir DIR]
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import shlex
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# check 必须只读：禁止 Python 在部署目录写 __pycache__（含 config/agentos_certs）。
sys.dont_write_bytecode = True

# 同目录的 config.py 先于其它同名模块；直接以脚本方式运行时也能被导入。
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))
import config as deploy_config  # noqa: E402

DEFAULT_RUNTIME_DIR = "/run/agentos/certs"
DEFAULT_PROFILES = ("internal", "common")
PROFILE_CERT = "server.crt"
PROFILE_KEY = "server.key"
PROFILE_CERT_JSON = "cert.json"

# 证书档位与 EKU 契约（见《宿主机进程证书改造.md》2.3）。
REQUIRED_EKU = {
    "public": {"server"},
    "internal": {"server", "client"},
    "common": {"server", "client"},
}
# 模块 -> 所需证书档位（可多档）。Execd/Runtime Control 无证书；
# jiuwenswarm(Gateway) 需要 public 服务端证书、common 作为 etcd 客户端身份，
# 以及 internal 作为 Registry/auth 等 AgentOS 内部服务客户端身份；
# jiuwenbox 用 common 作为 etcd 客户端；agent-gateway 模块是 A2X Registry，
# 服务端与 etcd 客户端都用 common。
PROFILE_BY_MODULE = {
    "agent-runtime": ("internal",),
    "afs": ("internal",),
    "etcd": ("common",),
    # Redis 服务端用 common，客户端（ADX/redis-cli）用 internal 档位证书。
    "redis": ("common", "internal"),
    "workspace-storage": ("common",),
    "agent-gateway": ("common",),
    "jiuwenbox": ("common",),
    "jiuwenswarm": ("public", "common", "internal"),
}
_ALLOWED_EC_CURVES = {
    "prime256v1", "secp256r1", "p256",
    "secp384r1", "p384",
    "secp521r1", "p521",
}
# 已知弱曲线：显式判失败，不能因为"不认识"就只告警放行。
_WEAK_EC_CURVES = {
    "secp112r1", "secp112r2", "secp128r1", "secp128r2",
    "secp160k1", "secp160r1", "secp160r2",
    "prime192v1", "prime192v2", "prime192v3", "secp192k1", "secp192r1", "p192",
    "prime239v1", "prime239v2", "prime239v3",
}
# 已知弱/不适用于 TLS 身份的公钥算法。
_WEAK_KEY_ALGORITHMS = ("dsa", "dh", "rsa1024")
EXPIRY_WARN_SECONDS = 30 * 24 * 3600
OPENSSL_TIMEOUT = 20
# POSIX mode bits are the deployment contract on Linux. Windows dev/test hosts
# expose synthetic modes (e.g. directories report 0777), so enforcement is
# skipped there instead of failing on an ACL that mode bits cannot express.
_POSIX_MODE_ENFORCED = os.name != "nt"

PASS = "PASS"
FAIL = "FAIL"
WARN = "WARN"
SKIP = "SKIP"


class CertificateError(RuntimeError):
    """证书/配置/工具不可用时抛出的可定位错误。"""


class ToolError(CertificateError):
    """外部命令（openssl）不可用或执行失败。"""


@dataclass
class CheckResult:
    status: str
    item: str
    message: str


class Report:
    """按检查项收集结果；任一 FAIL 即视为证书校验失败。"""

    def __init__(self) -> None:
        self.results: list[CheckResult] = []

    def add(self, status: str, item: str, message: str) -> None:
        self.results.append(CheckResult(status, item, message))

    def ok(self, item: str, message: str) -> None:
        self.add(PASS, item, message)

    def fail(self, item: str, message: str) -> None:
        self.add(FAIL, item, message)

    def warn(self, item: str, message: str) -> None:
        self.add(WARN, item, message)

    def skip(self, item: str, message: str) -> None:
        self.add(SKIP, item, message)

    @property
    def has_failures(self) -> bool:
        return any(result.status == FAIL for result in self.results)

    def counts(self) -> dict[str, int]:
        counts = {PASS: 0, FAIL: 0, WARN: 0, SKIP: 0}
        for result in self.results:
            counts[result.status] = counts.get(result.status, 0) + 1
        return counts

    def render(self, stream=None) -> None:
        stream = stream or sys.stdout
        width = max((len(result.item) for result in self.results), default=0)
        for result in self.results:
            print(f"[{result.status}] {result.item:<{width}}  {result.message}", file=stream)
        counts = self.counts()
        print("", file=stream)
        print(
            "Summary: {pass} passed, {fail} failed, {warn} warnings, {skip} skipped".format(
                **{
                    "pass": counts[PASS],
                    "fail": counts[FAIL],
                    "warn": counts[WARN],
                    "skip": counts[SKIP],
                }
            ),
            file=stream,
        )


@dataclass
class CertificateInfo:
    sans: list[tuple[str, str]]
    not_before: float
    not_after: float
    subject: str
    eku: set[str]
    key_algorithm: str
    key_bits: int | None
    key_curve: str | None
    signature_algorithm: str
    is_ca: bool


@dataclass
class ProfileState:
    name: str
    directory: Path
    cert: Path
    key: Path
    cert_json: Path | None
    encrypted: bool
    password: str | None
    info: CertificateInfo


@dataclass
class Validation:
    report: Report
    source: Path
    profiles: list[str]
    node_ip: str
    bridge_ip: str
    states: list[ProfileState] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 外部命令与文件工具
# ---------------------------------------------------------------------------


def _tool_path(path: Path | str) -> str:
    """把 Path 转成交给 openssl 的路径；Windows 下统一为 / 分隔。"""
    text = str(path)
    if os.name == "nt":
        return text.replace("\\", "/")
    return text


def _run_tool(cmd: list[str], input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd,
            input=input_bytes,
            capture_output=True,
            timeout=OPENSSL_TIMEOUT,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ToolError(f"required tool not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"command timed out: {cmd[0]}") from exc


def _openssl(args: list[str], input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    return _run_tool(["openssl", *args], input_bytes=input_bytes)


@functools.lru_cache(maxsize=None)
def _openssl_verify_supports(option: str) -> bool:
    """判断当前 openssl verify 是否支持某选项（兼容 OpenSSL 1.1.1）。"""
    try:
        proc = _openssl(["verify", "-help"])
    except CertificateError:
        return False
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    return option in text


def _openssl_text(path: Path) -> subprocess.CompletedProcess:
    return _openssl(["x509", "-in", _tool_path(path), "-noout", "-text"])


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise CertificateError(f"cannot read {path}: {exc}") from exc


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _is_encrypted_key(data: bytes) -> bool:
    # PKCS#8 加密私钥 / 传统 PEM 加密头，两者 manager 都可能使用。
    return (
        b"-----BEGIN ENCRYPTED PRIVATE KEY-----" in data
        or b"Proc-Type: 4,ENCRYPTED" in data
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _format_time(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _atomic_write_bytes(path: Path, data: bytes, mode: int) -> bool:
    """原子写入；内容与权限均一致时不动文件（保证重复 up 幂等）。

    返回 True 表示实际写入，False 表示已是最新。
    """
    try:
        if path.is_file() and not path.is_symlink():
            if path.read_bytes() == data and (
                not _POSIX_MODE_ENFORCED or _mode(path) == mode
            ):
                return False
    except OSError:
        pass
    temporary = None
    try:
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        temporary = Path(name)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        temporary = None
        return True
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


def _ensure_private_dir(path: Path) -> None:
    """创建/收紧运行目录；拒绝 symlink、非当前用户所有、group/world-writable。"""
    if path.is_symlink():
        raise CertificateError(f"refusing symlinked runtime directory: {path}")
    existed = path.exists()
    if existed:
        if not path.is_dir():
            raise CertificateError(f"runtime path is not a directory: {path}")
        mode = _mode(path)
        if _POSIX_MODE_ENFORCED and mode & 0o022:
            raise CertificateError(
                f"runtime directory is group/world-writable (mode {mode:04o}): {path}"
            )
        if hasattr(os, "geteuid") and path.stat().st_uid != os.geteuid():
            raise CertificateError(
                f"runtime directory {path} is owned by uid {path.stat().st_uid}, "
                f"expected {os.geteuid()}"
            )
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise CertificateError(f"refusing symlinked runtime directory: {path}")
    os.chmod(path, 0o700)


MANIFEST_NAME = ".manifest.json"
MANAGED_BY = "security_certs"

_PROTECTED_RUNTIME_DIRS = {
    Path("/"),
    Path("/run"),
    Path("/run/agentos"),
    Path("/opt"),
    Path("/opt/agentos"),
    Path("/var"),
    Path("/var/lib"),
    Path("/var/lib/agentos"),
}


def _runtime_dir(value: str) -> Path:
    """解析并校验明文证书运行目录，防止误删/误 chmod 系统目录。"""
    raw = value or os.environ.get("AGENTOS_CERT_RUNTIME_DIR") or DEFAULT_RUNTIME_DIR
    path = Path(raw).expanduser()
    if path.is_symlink():
        raise CertificateError(f"refusing symlinked certificate runtime directory: {path}")
    resolved = path.resolve()
    if resolved in _PROTECTED_RUNTIME_DIRS or len(resolved.parts) < 3:
        raise CertificateError(f"refusing unsafe certificate runtime directory: {resolved}")
    return resolved


# 设计红线：明文私钥只能写 tmpfs；ramfs 虽在内存中但不是 tmpfs，同样拒绝。
_TMPFS_FILESYSTEMS = frozenset({"tmpfs"})

# /proc/self/mountinfo 用八进制转义表示空白与反斜杠。注意 Python 的
# "\040" 是八进制转义（单个空格），必须写成 r"\040" 才能匹配字面量。
_MOUNTINFO_ESCAPES = {
    "040": " ",
    "011": "\t",
    "012": "\n",
    "134": "\\",
}


def _unescape_mountinfo(value: str) -> str:
    """Decode the octal escapes used by /proc/self/mountinfo."""
    result: list[str] = []
    index = 0
    while index < len(value):
        if value[index] == "\\":
            escape = value[index + 1 : index + 4]
            if escape in _MOUNTINFO_ESCAPES:
                result.append(_MOUNTINFO_ESCAPES[escape])
                index += 4
                continue
        result.append(value[index])
        index += 1
    return "".join(result)


def _mountinfo_fstype(text: str, target: str) -> str:
    """Return the fstype of the deepest mount containing *target*.

    Stacked mounts on the same mount point are listed bottom-first, so the
    last matching entry is the visible (topmost) filesystem.
    """
    best_mount = ""
    best_type = ""
    for line in text.splitlines():
        parts = line.split()
        try:
            separator = parts.index("-")
        except ValueError:
            continue
        if len(parts) < 5 or len(parts) <= separator + 1:
            continue
        mount = _unescape_mountinfo(parts[4])
        normalized = mount.rstrip("/") or "/"
        if normalized == "/":
            # 根挂载必须显式特判；否则 "/" + "/" 会变成 "//" 永远匹配不到。
            inside = target.startswith("/")
        else:
            inside = target == normalized or target.startswith(normalized + "/")
        if not inside:
            continue
        if len(normalized) >= len(best_mount):
            best_mount = normalized
            best_type = _unescape_mountinfo(parts[separator + 1])
    return best_type


def _mount_fstype(path: Path) -> str:
    """Return the effective filesystem type backing *path* from mountinfo."""
    try:
        text = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    return _mountinfo_fstype(text, str(path.resolve()))


def _require_tmpfs_runtime(runtime: Path) -> None:
    """Enforce the plaintext-private-key red line: runtime dir must be tmpfs.

    Both the location (under /run or /dev/shm) and the effective fstype are
    checked; an unknown fstype fails closed instead of assuming tmpfs.
    """
    resolved = runtime.resolve()
    under_tmpfs_paths = _is_within(resolved, Path("/run")) or _is_within(
        resolved, Path("/dev/shm")
    )
    fstype = _mount_fstype(resolved)
    if not under_tmpfs_paths or fstype not in _TMPFS_FILESYSTEMS:
        raise CertificateError(
            f"certificate runtime directory {resolved} must be tmpfs "
            f"(/run or /dev/shm); detected fstype={fstype or 'unknown'}; "
            "point AGENTOS_CERT_RUNTIME_DIR at a tmpfs (for example mount -t tmpfs)"
        )


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _manifest_is_ours(runtime: Path, source: Path | None = None) -> bool:
    """运行目录必须带 prepare 写入且指向同一路径/来源的 manifest，才允许复用/清理。"""
    try:
        data = json.loads((runtime / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("managed_by") != MANAGED_BY:
        return False
    if str(data.get("runtime", "")) != str(runtime):
        return False
    if source is not None and str(data.get("source", "")) != str(source):
        return False
    return True


def _remove_tree(path: Path) -> None:
    """删除运行目录；先解除只读位（Windows 上 0444 的 ca.crt 会阻止删除）。"""
    for current, _dirs, files in os.walk(path, topdown=False):
        for name in files:
            target = os.path.join(current, name)
            if os.path.islink(target):
                # 不 chmod symlink 目标；rmtree 只会删除链接本身。
                continue
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
    shutil.rmtree(path)


# ---------------------------------------------------------------------------
# agentos_certs / CBB 口令来源
# ---------------------------------------------------------------------------

_AGENTOS_CERTS_CACHE = None
_AGENTOS_CERTS_ERROR = ""
_AGENTOS_CERTS_DONE = False


def _load_agentos_certs():
    """按约定路径加载 manager 提供的 agentos_certs；加载一次并缓存。

    加载失败不抛异常：明文私钥场景不需要它；加密私钥场景由调用方给出
    可定位的失败原因（AGENTOS_CERTS_PY / CBB UDS）。
    """
    global _AGENTOS_CERTS_CACHE, _AGENTOS_CERTS_ERROR, _AGENTOS_CERTS_DONE
    if _AGENTOS_CERTS_DONE:
        return _AGENTOS_CERTS_CACHE, _AGENTOS_CERTS_ERROR

    candidates: list[Path] = []
    env_path = os.environ.get("AGENTOS_CERTS_PY", "").strip()
    if env_path:
        candidates.append(Path(env_path))
    deploy_dir = os.environ.get("AGENTOS_DEPLOY_DIR", "").strip()
    if deploy_dir:
        candidates.append(Path(deploy_dir) / "cbb" / "agentos_certs.py")
    candidates.extend(
        [
            Path("/root/.agentos/.agent-manager/cbb/agentos_certs.py"),
            Path("/opt/agentos/agentos_certs.py"),
        ]
    )

    last_error = ""
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            if str(candidate.parent) not in sys.path:
                sys.path.insert(0, str(candidate.parent))
            spec = importlib.util.spec_from_file_location("agentos_certs", candidate)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules["agentos_certs"] = module
            spec.loader.exec_module(module)
            _AGENTOS_CERTS_CACHE = module
            _AGENTOS_CERTS_DONE = True
            return _AGENTOS_CERTS_CACHE, ""
        except Exception as exc:  # noqa: BLE001 - 逐个候选路径尝试
            sys.modules.pop("agentos_certs", None)
            last_error = f"{candidate}: {exc}"

    try:
        import agentos_certs as module  # type: ignore[import-not-found]

        _AGENTOS_CERTS_CACHE = module
        _AGENTOS_CERTS_ERROR = ""
    except Exception as exc:  # noqa: BLE001 - 报错信息需要保留原始原因
        _AGENTOS_CERTS_ERROR = last_error or str(exc)
    _AGENTOS_CERTS_DONE = True
    return _AGENTOS_CERTS_CACHE, _AGENTOS_CERTS_ERROR


def _profile_password(profile: str, base_dir: Path, key_path: Path) -> str:
    """从 agentos_certs 取得 profile 私钥的明文口令（不记录、不落盘）。"""
    module, error = _load_agentos_certs()
    if module is None:
        raise CertificateError(
            "private key is encrypted but agentos_certs is unavailable "
            f"({error or 'module not found'}); set AGENTOS_CERTS_PY "
            "(public/internal additionally need the manager CBB UDS)"
        )
    try:
        material = module.material(
            profile,
            base_dir=str(base_dir),
            need_password=True,
            require="server",
        )
    except Exception as exc:  # noqa: BLE001 - 保留 agentos_certs 的原始诊断
        raise CertificateError(
            f"agentos_certs.material(profile={profile!r}) failed for {key_path}: {exc}"
        ) from exc
    password = getattr(material, "password", None)
    if isinstance(password, bytes):
        password = password.decode("utf-8")
    if not isinstance(password, str) or not password:
        raise CertificateError(
            f"agentos_certs returned no password for profile {profile!r} ({key_path})"
        )
    return password


# ---------------------------------------------------------------------------
# 证书解析
# ---------------------------------------------------------------------------


def _extension_block(text: str, extension: str) -> str:
    # OpenSSL 把 critical 扩展打印为 ``X509v3 ...: critical``，不能只匹配 ``:\n``。
    match = re.search(
        rf"{re.escape(extension)}\s*:\s*(?:critical)?\s*\n((?:[ \t]+.+\n?)+)",
        text,
    )
    return match.group(1) if match else ""


def _parse_san_text(text: str) -> list[tuple[str, str]]:
    sans: list[tuple[str, str]] = []
    for match in re.finditer(r"IP Address:\s*([^,\s]+)", text):
        sans.append(("IP Address", match.group(1)))
    for match in re.finditer(r"DNS:\s*([^,\s]+)", text):
        sans.append(("DNS", match.group(1)))
    return sans


def _parse_subject_text(text: str) -> str:
    match = re.search(r"Subject:\s*([^\n]+)", text)
    return match.group(1).strip() if match else ""


def _parse_cert_time(value: str) -> float:
    value = value.strip()
    if "=" in value:
        value = value.split("=", 1)[1].strip()
    try:
        return float(ssl.cert_time_to_seconds(value))
    except ValueError:
        pass
    # 兼容 ``-dateopt iso_8601`` / 缺省 GMT 的少量差异。
    for fmt in ("%b %d %H:%M:%S %Y GMT", "%Y-%m-%d %H:%M:%S%z"):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    raise CertificateError(f"cannot parse certificate time: {value!r}")


def _decode_basic_cert(path: Path) -> dict | None:
    decoder = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if decoder is None:
        return None
    try:
        return decoder(str(path))
    except (ssl.SSLError, OSError, ValueError):
        return None


def read_certificate_info(path: Path) -> CertificateInfo:
    """解析证书的 SAN/有效期/EKU/密钥算法/签名算法。"""
    proc = _openssl_text(path)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()
        raise CertificateError(f"cannot parse certificate {path}: {detail}")
    text = proc.stdout.decode("utf-8", "replace")

    basic = _decode_basic_cert(path)
    if basic:
        sans = [
            (kind, value)
            for kind, value in basic.get("subjectAltName", ())
            if isinstance(kind, str) and isinstance(value, str)
        ]
        try:
            not_before = float(ssl.cert_time_to_seconds(basic["notBefore"]))
            not_after = float(ssl.cert_time_to_seconds(basic["notAfter"]))
        except (KeyError, ValueError) as exc:
            raise CertificateError(f"cannot parse certificate dates in {path}: {exc}") from exc
        subject = _parse_subject_text(text)
    else:
        not_before_match = re.search(r"Not Before\s*:\s*([^\n]+)", text)
        not_after_match = re.search(r"Not After\s*:\s*([^\n]+)", text)
        if not not_before_match or not not_after_match:
            raise CertificateError(f"cannot parse certificate dates in {path}")
        not_before = _parse_cert_time(not_before_match.group(1))
        not_after = _parse_cert_time(not_after_match.group(1))
        sans = _parse_san_text(_extension_block(text, "X509v3 Subject Alternative Name"))
        subject = _parse_subject_text(text)

    eku_block = _extension_block(text, "X509v3 Extended Key Usage")
    eku: set[str] = set()
    if "TLS Web Server Authentication" in eku_block or "serverAuth" in eku_block:
        eku.add("server")
    if "TLS Web Client Authentication" in eku_block or "clientAuth" in eku_block:
        eku.add("client")

    algorithm_match = re.search(r"Public Key Algorithm:\s*([^\n]+)", text)
    key_algorithm = algorithm_match.group(1).strip() if algorithm_match else ""
    bits_match = re.search(r"Public-Key:\s*\((\d+) bit\)", text)
    key_bits = int(bits_match.group(1)) if bits_match else None
    curve_match = re.search(r"(?:NIST CURVE|ASN1 OID):\s*([^\n]+)", text)
    key_curve = curve_match.group(1).strip() if curve_match else None
    signature_match = re.search(r"Signature Algorithm:\s*([^\n]+)", text)
    signature_algorithm = signature_match.group(1).strip() if signature_match else ""

    return CertificateInfo(
        sans=sans,
        not_before=not_before,
        not_after=not_after,
        subject=subject,
        eku=eku,
        key_algorithm=key_algorithm,
        key_bits=key_bits,
        key_curve=key_curve,
        signature_algorithm=signature_algorithm,
        is_ca="CA:TRUE" in text,
    )


def _public_key_der_from_cert(cert: Path) -> bytes:
    pub = _openssl(["x509", "-in", _tool_path(cert), "-noout", "-pubkey"])
    if pub.returncode != 0:
        raise CertificateError(
            f"cannot read public key from {cert}: {pub.stderr.decode('utf-8', 'replace').strip()}"
        )
    der = _run_tool(["openssl", "pkey", "-pubin", "-outform", "DER"], input_bytes=pub.stdout)
    if der.returncode != 0:
        raise CertificateError(f"cannot normalize public key from {cert}")
    return der.stdout


def _public_key_der_from_key(key: Path, password: str | None) -> bytes:
    cmd = ["openssl", "pkey", "-in", _tool_path(key), "-pubout", "-outform", "DER"]
    input_bytes = None
    if password is not None:
        cmd.extend(["-passin", "stdin"])
        input_bytes = (password + "\n").encode("utf-8")
    proc = _run_tool(cmd, input_bytes=input_bytes)
    if proc.returncode != 0:
        raise CertificateError(
            f"cannot read public key from {key}: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return proc.stdout


def _decrypt_key_bytes(key: Path, password: str, work_dir: Path) -> bytes:
    temporary = None
    try:
        # 明文只落在受保护运行目录（tmpfs/0700），不经过系统 /tmp。
        fd, name = tempfile.mkstemp(
            dir=work_dir, prefix=".agentos-key-", suffix=".pem"
        )
        os.close(fd)
        temporary = Path(name)
        proc = _openssl(
            [
                "pkey",
                "-in",
                _tool_path(key),
                "-out",
                _tool_path(temporary),
                "-passin",
                "stdin",
            ],
            input_bytes=(password + "\n").encode("utf-8"),
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()
            raise CertificateError(f"cannot decrypt private key {key}: {detail}")
        return temporary.read_bytes()
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 逐项校验
# ---------------------------------------------------------------------------


def _check_directory(path: Path, item: str, report: Report) -> bool:
    if not path.exists():
        report.fail(item, f"missing: {path}")
        return False
    if not path.is_dir():
        report.fail(item, f"not a directory: {path}")
        return False
    if not os.access(path, os.R_OK | os.X_OK):
        report.fail(item, f"not readable/executable: {path}")
        return False
    if _POSIX_MODE_ENFORCED and _mode(path) & 0o022:
        report.fail(item, f"group/world-writable directory (mode {_mode(path):04o}): {path}")
        return False
    report.ok(item, str(path))
    return True


def _check_file(
    path: Path,
    item: str,
    report: Report,
    *,
    allow_world_read: bool,
) -> bool:
    if not path.is_file():
        report.fail(item, f"missing: {path}")
        return False
    if not os.access(path, os.R_OK):
        report.fail(item, f"not readable: {path}")
        return False
    mode = _mode(path)
    if _POSIX_MODE_ENFORCED:
        if mode & 0o022:
            report.fail(item, f"group/world-writable file (mode {mode:04o}): {path}")
            return False
        if not allow_world_read and mode & 0o007:
            report.fail(item, f"private key material is world-accessible (mode {mode:04o}): {path}")
            return False
    report.ok(item, f"{path} ({mode:04o})")
    return True


def _check_validity(
    info: CertificateInfo,
    item: str,
    report: Report,
    *,
    now: float | None = None,
) -> None:
    current = time.time() if now is None else now
    if current < info.not_before:
        report.fail(item, f"not valid yet (notBefore={_format_time(info.not_before)})")
        return
    if current > info.not_after:
        report.fail(item, f"expired at {_format_time(info.not_after)}")
        return
    remaining = info.not_after - current
    if remaining < EXPIRY_WARN_SECONDS:
        report.warn(
            item,
            f"expires soon at {_format_time(info.not_after)} "
            f"({int(remaining // 86400)} days remaining)",
        )
        return
    report.ok(item, f"valid until {_format_time(info.not_after)}")


def _check_eku(profile: str, info: CertificateInfo, report: Report) -> None:
    required = REQUIRED_EKU.get(profile, set())
    missing = required - info.eku
    if missing:
        report.fail(
            f"{profile}:eku",
            "missing required EKU: " + ", ".join(sorted(missing)),
        )
        return
    report.ok(f"{profile}:eku", "EKU: " + ", ".join(sorted(info.eku)))


def _check_strength(profile: str, info: CertificateInfo, report: Report) -> None:
    algorithm = (info.key_algorithm or "").lower()
    if "rsa" in algorithm:
        if info.key_bits is None:
            report.warn(f"{profile}:key-strength", "cannot determine RSA key size")
        elif info.key_bits < 2048:
            report.fail(f"{profile}:key-strength", f"RSA key too weak: {info.key_bits} bits")
        else:
            report.ok(f"{profile}:key-strength", f"RSA {info.key_bits} bits")
    elif "ec" in algorithm:
        curve = (info.key_curve or "").lower().replace("_", "").replace("-", "")
        if curve in _ALLOWED_EC_CURVES:
            report.ok(f"{profile}:key-strength", f"ECDSA {info.key_curve}")
        elif curve in _WEAK_EC_CURVES or (
            info.key_bits is not None and info.key_bits < 256
        ):
            report.fail(
                f"{profile}:key-strength",
                f"ECDSA curve/key too weak: {info.key_curve or info.key_bits}",
            )
        elif not curve:
            report.warn(f"{profile}:key-strength", "cannot determine ECDSA curve")
        else:
            report.warn(
                f"{profile}:key-strength",
                f"unrecognized EC curve {info.key_curve!r}; manual review required",
            )
    elif any(token in algorithm for token in _WEAK_KEY_ALGORITHMS):
        report.fail(f"{profile}:key-strength", f"weak public key algorithm: {info.key_algorithm}")
    else:
        report.warn(
            f"{profile}:key-strength",
            f"unrecognized public key algorithm {info.key_algorithm!r}; manual review required",
        )

    signature = (info.signature_algorithm or "").lower()
    if any(token in signature for token in ("md5", "sha1")):
        report.fail(f"{profile}:signature", f"weak signature algorithm: {info.signature_algorithm}")
    elif any(token in signature for token in ("sha256", "sha384", "sha512")):
        report.ok(f"{profile}:signature", info.signature_algorithm)
    else:
        report.warn(
            f"{profile}:signature",
            f"unrecognized signature algorithm {info.signature_algorithm!r}; manual review required",
        )


def _required_ips(
    profile: str,
    node_ip: str,
    bridge_ip: str,
    ingress_vip: str = "",
) -> set[str]:
    del bridge_ip
    required = {"127.0.0.1"}
    if node_ip:
        required.add(node_ip)
    # Gateway 19000 与 Registry 4003 都通过统一入口对外服务；HA 使用独立 VIP
    # 时，public/common 证书必须覆盖该地址，否则客户端主机名校验会在运行时失败。
    if ingress_vip and profile in {"public", "common"}:
        required.add(ingress_vip)
    return required


def _check_san(
    profile: str,
    info: CertificateInfo,
    node_ip: str,
    bridge_ip: str,
    report: Report,
    ingress_vip: str = "",
) -> None:
    found_ips: set[str] = set()
    found_dns: set[str] = set()
    for kind, value in info.sans:
        if kind.lower().startswith("ip"):
            try:
                found_ips.add(str(ipaddress.ip_address(value)))
            except ValueError:
                continue
        elif kind.lower() == "dns":
            found_dns.add(value.lower())

    required = _required_ips(profile, node_ip, bridge_ip, ingress_vip)
    missing = required - found_ips
    if missing:
        report.fail(
            f"{profile}:san",
            "missing required IP SAN(s): "
            + ", ".join(sorted(missing))
            + "; found: "
            + (", ".join(sorted(found_ips)) or "none"),
        )
    else:
        report.ok(f"{profile}:san", "IP SAN covers " + ", ".join(sorted(required)))

    for name in ("external", "host.docker.internal"):
        if name not in found_dns:
            report.warn(f"{profile}:san-dns", f"optional DNS SAN missing: {name}")


def _check_key_match(
    profile: str,
    cert: Path,
    key: Path,
    password: str | None,
    report: Report,
) -> None:
    try:
        cert_public = _public_key_der_from_cert(cert)
        key_public = _public_key_der_from_key(key, password)
    except CertificateError as exc:
        report.fail(f"{profile}:key-match", str(exc))
        return
    if cert_public != key_public:
        report.fail(f"{profile}:key-match", "certificate and private key do not match")
        return
    report.ok(f"{profile}:key-match", "certificate and private key match")


def _check_chain(profile: str, cert: Path, ca: Path, report: Report) -> None:
    try:
        # 只信任 manager 的 ca.crt：关闭系统默认 CA 目录；-no-CAstore 仅在
        # OpenSSL 3.0+ 存在，1.1.1 传它会直接 "unknown option" 导致误失败。
        # manager 的 server.crt = 叶子 + Region CA 整链，openssl verify 不会自动
        # 使用目标文件中的中间证书，必须显式作为 -untrusted 传入。
        command = ["verify", "-CAfile", _tool_path(ca), "-no-CApath"]
        if _openssl_verify_supports("-no-CAstore"):
            command.append("-no-CAstore")
        command.extend(
            [
                "-untrusted",
                _tool_path(cert),
                "-purpose",
                "any",
                _tool_path(cert),
            ]
        )
        proc = _openssl(command)
    except CertificateError as exc:
        report.fail(f"{profile}:chain", str(exc))
        return
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()
        report.fail(f"{profile}:chain", f"chain verification failed: {detail}")
        return
    report.ok(f"{profile}:chain", "certificate chain verifies against ca.crt")


def _inspect_profile(
    source: Path,
    profile: str,
    node_ip: str,
    bridge_ip: str,
    report: Report,
    ca: Path,
    ingress_vip: str = "",
) -> ProfileState | None:
    directory = source / profile
    if not _check_directory(directory, f"{profile}:dir", report):
        return None

    cert = directory / PROFILE_CERT
    key = directory / PROFILE_KEY
    cert_ok = _check_file(cert, f"{profile}:server.crt", report, allow_world_read=True)
    key_ok = _check_file(key, f"{profile}:server.key", report, allow_world_read=False)
    if not cert_ok or not key_ok:
        return None

    key_data = _read_bytes(key)
    encrypted = _is_encrypted_key(key_data)
    cert_json = directory / PROFILE_CERT_JSON
    has_cert_json = cert_json.is_file()
    if has_cert_json:
        _check_file(cert_json, f"{profile}:cert.json", report, allow_world_read=False)
    if not encrypted:
        # manager external 三档均为口令加密私钥；明文私钥在严格模式下 fail-closed，
        # 无论是否同时存在 cert.json。
        report.fail(
            f"{profile}:server.key",
            "private key is not passphrase-encrypted; manager external profiles must be encrypted",
        )
    elif not has_cert_json:
        report.fail(
            f"{profile}:cert.json",
            f"encrypted private key requires sibling {PROFILE_CERT_JSON}: {cert_json}",
        )
        return None

    try:
        info = read_certificate_info(cert)
        report.ok(
            f"{profile}:server.crt",
            f"subject={info.subject or '-'}; issuer chain loaded",
        )
    except CertificateError as exc:
        report.fail(f"{profile}:server.crt", str(exc))
        return None

    _check_validity(info, f"{profile}:validity", report)
    _check_eku(profile, info, report)
    _check_strength(profile, info, report)
    _check_san(profile, info, node_ip, bridge_ip, report, ingress_vip)

    password: str | None = None
    if encrypted:
        try:
            password = _profile_password(profile, source, key)
            report.ok(f"{profile}:decrypt", "private key password available via agentos_certs")
        except CertificateError as exc:
            report.fail(f"{profile}:decrypt", str(exc))
            # 无口令无法完成密钥匹配；其余项已检查完，交由 prepare 统一中止。
            return None
    else:
        report.skip(f"{profile}:decrypt", "plaintext private key")

    _check_key_match(profile, cert, key, password, report)
    _check_chain(profile, cert, ca, report)

    return ProfileState(
        name=profile,
        directory=directory,
        cert=cert,
        key=key,
        cert_json=cert_json if has_cert_json else None,
        encrypted=encrypted,
        password=password,
        info=info,
    )


def _check_ca(source: Path, report: Report) -> Path | None:
    ca = source / "ca.crt"
    if not _check_file(ca, "ca.crt", report, allow_world_read=True):
        return None
    try:
        info = read_certificate_info(ca)
        report.ok("ca.crt:parse", f"subject={info.subject or '-'}")
    except CertificateError as exc:
        report.fail("ca.crt:parse", str(exc))
        return None
    _check_validity(info, "ca.crt:validity", report)
    if info.is_ca:
        report.ok("ca.crt:basic-constraints", "CA:TRUE")
    else:
        report.warn("ca.crt:basic-constraints", "certificate is not marked CA:TRUE")
    return ca


# ---------------------------------------------------------------------------
# 开关 / 节点 IP / 档位推导
# ---------------------------------------------------------------------------


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _resolve_node_ip(args: argparse.Namespace, report: Report) -> str:
    if args.node_ip:
        parsed = _parse_ip(args.node_ip)
        if (
            parsed is None
            or parsed.version != 4
            or parsed.is_loopback
            or parsed.is_unspecified
        ):
            report.fail(
                "node-ip",
                f"invalid node IP {args.node_ip!r}; expected a concrete non-loopback IPv4 address",
            )
            return ""
        return str(parsed)

    try:
        cluster = deploy_config.load_config(Path(args.config))
    except (OSError, ValueError) as exc:
        report.fail("node-ip", f"cannot read cluster inventory: {exc}")
        return ""

    # 与 init/up 使用同一个选址函数（configured inventory + 本机接口 + 路由源地址）。
    # 选址失败必须判失败；不能回退 127.0.0.1/首个候选，否则 check 会放过
    # init/up 必然失败的 inventory。
    try:
        return deploy_config.select_adx_node_ip(cluster, args.local_ips, "")
    except (ValueError, OSError) as exc:
        report.fail("node-ip", f"cannot select this node's address like init/up: {exc}")
        return ""


def _resolve_ingress_vip(args: argparse.Namespace, report: Report) -> str:
    """Return the unified ingress address used by Gateway and Registry.

    An unset or loopback entry address is a supported single-node setup, so it
    adds no SAN requirement and emits no diagnostic. Only a configured value
    that is not a usable IPv4 address fails, matching the IPv4 validation in
    check-ingress-master.sh.
    """
    try:
        cluster = deploy_config.load_config(Path(args.config))
    except (OSError, ValueError) as exc:
        report.fail("ingress-vip", f"cannot read cluster inventory: {exc}")
        return ""

    value = str(cluster.get("ingress_virtual_ip") or "").strip()
    if not value:
        return ""
    parsed = _parse_ip(value)
    if parsed is None or parsed.version != 4:
        report.fail(
            "ingress-vip",
            f"invalid ingress_virtual_ip {value!r}; expected an IPv4 address",
        )
        return ""
    # 127.0.0.1 is already required for every profile and 0.0.0.0 is not a
    # reachable entry address, so neither adds a VIP SAN requirement.
    if parsed.is_loopback or parsed.is_unspecified:
        return ""
    return str(parsed)


def _select_profiles(args: argparse.Namespace, report: Report) -> list[str]:
    if args.profiles is not None:
        profiles = []
        for part in args.profiles.split(","):
            part = part.strip()
            if part and part not in profiles:
                profiles.append(part)
        if not profiles:
            report.warn(
                "profiles",
                "--profiles is empty; only ca.crt is checked",
            )
    elif args.modules:
        profiles = []
        for module in re.split(r"[\s,]+", args.modules):
            for profile in PROFILE_BY_MODULE.get(module.strip(), ()):
                if profile not in profiles:
                    profiles.append(profile)
        if not profiles:
            report.warn(
                "profiles",
                "no certificate-consuming module in --modules; only ca.crt is checked",
            )
    else:
        profiles = list(DEFAULT_PROFILES)

    unknown = [profile for profile in profiles if profile not in REQUIRED_EKU]
    if unknown:
        report.fail("profiles", "unknown certificate profile(s): " + ", ".join(unknown))
        profiles = [profile for profile in profiles if profile in REQUIRED_EKU]
    return profiles


def _validation(args: argparse.Namespace) -> Validation | None:
    report = Report()
    try:
        security = deploy_config.load_security_config(Path(args.config))
    except (OSError, ValueError) as exc:
        report.fail("security.certificate_path", f"cannot read {args.config}: {exc}")
        return Validation(report, Path(args.config), [], "", "")

    certificate_path = security["certificate_path"]
    if not certificate_path:
        report.warn(
            "security.certificate_path",
            "empty; request authentication (strict mode) is disabled",
        )
        report.render()
        return None

    source = Path(certificate_path)
    if not source.is_absolute():
        report.fail("security.certificate_path", "must be an absolute path")
        return Validation(report, source, [], "", "")

    source = source.resolve()
    profiles = _select_profiles(args, report)
    node_ip = _resolve_node_ip(args, report)
    # Only the profiles serving the unified entry point need the VIP SAN.
    ingress_vip = (
        _resolve_ingress_vip(args, report)
        if {"public", "common"}.intersection(profiles)
        else ""
    )
    # 沙箱入口 10.88.0.1:8080 保持 HTTP，internal SAN 不再要求沙箱网桥 IP。
    bridge_ip = ""

    if not _check_directory(source, "source", report):
        return Validation(report, source, profiles, node_ip, bridge_ip)

    ca = _check_ca(source, report)
    states: list[ProfileState] = []
    if ca is not None:
        for profile in profiles:
            state = _inspect_profile(
                source, profile, node_ip, bridge_ip, report, ca, ingress_vip
            )
            if state is not None:
                states.append(state)
    else:
        report.skip("profiles", "ca.crt is unavailable; profile checks skipped")

    return Validation(report, source, profiles, node_ip, bridge_ip, states)


# ---------------------------------------------------------------------------
# 命令实现
# ---------------------------------------------------------------------------


def _source_fingerprint(source: Path, profiles: list[str]) -> str:
    digest = hashlib.sha256()
    for relative in ["ca.crt"] + [
        f"{profile}/{name}"
        for profile in profiles
        for name in (PROFILE_CERT, PROFILE_KEY, PROFILE_CERT_JSON)
    ]:
        path = source / relative
        if not path.is_file():
            continue
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _material_env(
    source: Path,
    runtime: Path,
    states: list[ProfileState],
    node_ip: str,
    bridge_ip: str,
) -> str:
    values: list[tuple[str, str]] = [
        ("AGENTOS_CERT_SOURCE_DIR", str(source)),
        ("AGENTOS_CERT_RUNTIME_DIR", str(runtime)),
        ("AGENTOS_CERT_CA", str(runtime / "ca.crt")),
        ("AGENTOS_CERT_PROFILES", ",".join(state.name for state in states)),
        ("AGENTOS_CERT_NODE_IP", node_ip),
        ("AGENTOS_CERT_SANDBOX_BRIDGE_IP", bridge_ip),
        ("AGENTOS_CERT_SOURCE_FINGERPRINT", _source_fingerprint(source, [s.name for s in states])),
    ]
    for state in states:
        upper = state.name.upper()
        values.extend(
            [
                (f"AGENTOS_CERT_{upper}_DIR", str(runtime / state.name)),
                (f"AGENTOS_CERT_{upper}_CERT", str(runtime / state.name / PROFILE_CERT)),
                (f"AGENTOS_CERT_{upper}_KEY", str(runtime / state.name / PROFILE_KEY)),
            ]
        )
    lines = [
        "# Generated by deploy/scripts/security_certs.py; do not edit.",
        "# Decrypted private keys are 0600 in the protected runtime directory.",
    ]
    lines.extend(f"{key}={shlex.quote(value)}" for key, value in values)
    return "\n".join(lines) + "\n"


def cmd_check(args: argparse.Namespace) -> int:
    result = _validation(args)
    if result is None:
        return 0
    result.report.render()
    return 1 if result.report.has_failures else 0


def cmd_prepare(args: argparse.Namespace) -> int:
    result = _validation(args)
    if result is None:
        return 0
    report = result.report
    if report.has_failures:
        report.render()
        return 1

    try:
        runtime = _runtime_dir(args.runtime_dir)
        if (
            runtime == result.source
            or _is_within(runtime, result.source)
            or _is_within(result.source, runtime)
        ):
            raise CertificateError(
                f"runtime directory {runtime} must not overlap certificate source {result.source}"
            )
        if runtime.exists():
            if not runtime.is_dir():
                raise CertificateError(f"runtime path is not a directory: {runtime}")
            try:
                non_empty = any(runtime.iterdir())
            except OSError as exc:
                raise CertificateError(f"cannot inspect runtime directory {runtime}: {exc}") from exc
            # 只复用 security_certs 自己创建的目录，避免 chmod/写入既有数据目录
            # （例如误配 /var/lib/agentos）后被 deinit/uninstall 的 clean 递归删除。
            # 只要求目录属于本工具且 manifest 的 runtime 指针一致；source 变化
            # （certificate_path 切换）时允许复用并覆盖，避免 prepare/clean 双方
            # 都因 source 不等而拒绝。
            if non_empty and not _manifest_is_ours(runtime):
                raise CertificateError(
                    f"runtime directory {runtime} is not empty and is not managed by "
                    "security_certs; choose a dedicated certificate directory"
                )
        # 先校验 fstype 再创建目录：AGENTOS_CERT_RUNTIME_DIR 指向磁盘时，
        # 不能先在持久盘上 mkdir/chmod 再失败。
        _require_tmpfs_runtime(runtime)
        _ensure_private_dir(runtime)
        # 先写占位 manifest，再写证书材料。若后续 ca/profile/material.env 写入
        # 中途失败，下一次 prepare 仍能识别并复用该目录，clean 也能清理。
        preparing_manifest = {
            "version": 1,
            "managed_by": MANAGED_BY,
            "state": "preparing",
            "source": str(result.source),
            "runtime": str(runtime),
            "profiles": [state.name for state in result.states],
            "node_ip": result.node_ip,
            "sandbox_bridge_ip": result.bridge_ip,
        }
        _atomic_write_bytes(
            runtime / MANIFEST_NAME,
            (json.dumps(preparing_manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            0o600,
        )
    except (CertificateError, OSError) as exc:
        report.fail("runtime-dir", str(exc))
        report.render()
        return 1

    try:
        ca_data = _read_bytes(result.source / "ca.crt")
        if _atomic_write_bytes(runtime / "ca.crt", ca_data, 0o444):
            report.ok("runtime:ca.crt", f"materialized {runtime / 'ca.crt'} (0444)")
        else:
            report.ok("runtime:ca.crt", "up-to-date")

        for state in result.states:
            profile_dir = runtime / state.name
            # 根目录是 tmpfs 不代表子目录没有被 bind mount 到磁盘；写私钥前复检。
            _require_tmpfs_runtime(profile_dir)
            _ensure_private_dir(profile_dir)
            cert_changed = _atomic_write_bytes(
                profile_dir / PROFILE_CERT, _read_bytes(state.cert), 0o644
            )
            if state.encrypted:
                if not state.password:
                    raise CertificateError(f"{state.name}: missing password after validation")
                key_data = _decrypt_key_bytes(state.key, state.password, profile_dir)
            else:
                key_data = _read_bytes(state.key)
            key_changed = _atomic_write_bytes(profile_dir / PROFILE_KEY, key_data, 0o600)
            report.ok(
                f"runtime:{state.name}",
                ("materialized " if cert_changed or key_changed else "up-to-date ")
                + str(profile_dir),
            )

        env_content = _material_env(
            result.source, runtime, result.states, result.node_ip, result.bridge_ip
        )
        _atomic_write_bytes(runtime / "material.env", env_content.encode("utf-8"), 0o600)
        report.ok("runtime:material.env", f"{runtime / 'material.env'} (0600)")

        manifest = {
            "version": 1,
            "managed_by": MANAGED_BY,
            "state": "ready",
            "source": str(result.source),
            "runtime": str(runtime),
            "profiles": [state.name for state in result.states],
            "node_ip": result.node_ip,
            "sandbox_bridge_ip": result.bridge_ip,
            "source_fingerprint": _source_fingerprint(
                result.source, [state.name for state in result.states]
            ),
        }
        _atomic_write_bytes(
            runtime / ".manifest.json",
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            0o600,
        )
        report.ok("runtime:manifest", f"{runtime / '.manifest.json'} (0600)")
    except (OSError, CertificateError) as exc:
        report.fail("runtime:materialize", str(exc))
        report.render()
        return 1

    report.render()
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    try:
        runtime = _runtime_dir(args.runtime_dir)
    except CertificateError as exc:
        print(f"[{FAIL}] runtime-dir  {exc}")
        return 1
    if not runtime.exists():
        print(f"[{SKIP}] runtime-dir  nothing to clean: {runtime}")
        return 0
    if not runtime.is_dir():
        print(f"[{FAIL}] runtime-dir  not a directory: {runtime}")
        return 1
    if not _manifest_is_ours(runtime) and not args.force:
        print(
            f"[{FAIL}] runtime-dir  refusing to remove {runtime}: "
            f"missing {MANIFEST_NAME} managed by security_certs for this path "
            "(use --force only for a confirmed security_certs runtime dir)"
        )
        return 1
    try:
        _remove_tree(runtime)
    except OSError as exc:
        print(f"[{FAIL}] runtime-dir  cannot remove {runtime}: {exc}")
        return 1
    print(f"[{PASS}] runtime-dir  removed {runtime}")
    return 0


def cmd_env(args: argparse.Namespace) -> int:
    try:
        runtime = _runtime_dir(args.runtime_dir)
    except CertificateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    env_file = runtime / "material.env"
    if not env_file.is_file():
        print(f"# no prepared certificate material at {env_file}", file=sys.stderr)
        return 1
    sys.stdout.write(env_file.read_text(encoding="utf-8"))
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        default=str(deploy_config.DEFAULT_CONFIG_PATH),
        help="deploy/config.yaml path (default: ~/.agentos/deploy/config.yaml)",
    )
    parser.add_argument("--node-ip", default="", help="this node's IPv4 address for SAN validation")
    parser.add_argument("--local-ips", default="", help="space-separated local IPv4 addresses")
    parser.add_argument("--modules", default="", help="space-separated AGENTOS_MODULES list")
    parser.add_argument(
        "--profiles",
        default=None,
        help="comma-separated certificate profiles; default derives from --modules",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AgentOS request-authentication certificate helper"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    check = sub.add_parser("check", help="validate certificates without modifying the system")
    _add_common_arguments(check)
    check.set_defaults(func=cmd_check)

    prepare = sub.add_parser(
        "prepare",
        help="validate and materialize decrypted 0600 key copies for running components",
    )
    _add_common_arguments(prepare)
    prepare.add_argument(
        "--runtime-dir",
        default="",
        help=f"protected runtime directory (default: {DEFAULT_RUNTIME_DIR})",
    )
    prepare.set_defaults(func=cmd_prepare)

    clean = sub.add_parser("clean", help="remove materialized certificate material")
    clean.add_argument("--runtime-dir", default="")
    clean.add_argument("--force", action="store_true", help="remove without .manifest.json")
    clean.set_defaults(func=cmd_clean)

    env_parser = sub.add_parser("env", help="print material.env generated by prepare")
    env_parser.add_argument("--runtime-dir", default="")
    env_parser.set_defaults(func=cmd_env)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except CertificateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
