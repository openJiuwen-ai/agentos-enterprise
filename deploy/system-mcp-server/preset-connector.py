"""Deployment-time provisioning for a verified MindAgent administrator, run during maintenance."""
import argparse
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import subprocess
import tempfile
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPSHandler, HTTPRedirectHandler, ProxyHandler
from uuid import UUID

NAME = "system-mcp-server"
AUTH = Path("/etc/system-mcp-server/auth.json")
HOME_BASE = Path("/home/agentos/users")
STORAGE = Path("/home/agentos/.users")
IMPORTS = Path("/run/afs/imports")


def validate_admin(admin):
    username = admin.get("username")
    if (admin.get("role") != "admin" or admin.get("is_active") is not True
            or not isinstance(username, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}", username)):
        raise ValueError("Expected an active administrator record")
    return {"username": username, "user_id": str(UUID(str(admin.get("user_id"))))}


def validate_url(url, path, *, scheme="http"):
    parts = urlsplit(url)
    if (parts.scheme != scheme or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or parts.path != path or parts.port == 0
            or any(c.isspace() or c in "{}$" or ord(c) < 32 for c in url)):
        raise ValueError(f"Invalid fixed {scheme.upper()} endpoint")


def read_record(path):
    if path.is_symlink():
        raise ValueError("Refusing symlink")
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("Expected a regular file")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def save(path, data, *, workspace=False):
    # Never use a shared staging directory for credentials.
    owner = (path if path.exists() else path.parent).stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            if hasattr(os, "fchown"):
                os.fchown(fd, owner.st_uid, owner.st_gid)
                os.fchmod(fd, 0o600 if workspace else 0o640)
            os.fsync(fd)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def revoke(auth):
    # Keep the binding as a tombstone so install cannot silently undo revocation.
    record = read_record(auth)
    record.pop("sha256", None)
    # Revoking during the very first wait must also stop pending enrollment.
    save(auth, record or {"revoked": True})


def provision(state, auth, admin, url, action, *, check=False):
    identity = validate_admin(admin)
    validate_url(url, "/mcp")
    data = read_record(state)
    original = dict(data)
    records = data.setdefault("mcp", {})
    if not isinstance(records, dict):
        raise ValueError("Invalid MCP state")
    if "agentos-mcp" in records:
        raise ValueError("Legacy agentos-mcp connector exists; revoke and retire it before provisioning")
    if "mcp" in original:
        original["mcp"] = records.copy()
    prior = read_record(auth)
    if action not in ("install", "rotate", "rebind"):
        raise ValueError("Unknown action")
    if action == "rebind":
        if not prior or "sha256" in prior:
            raise ValueError("Rebind requires an explicitly revoked binding")
        if prior != {"revoked": True}:
            if set(prior) != {"username", "user_id", "url"}:
                raise ValueError("Invalid revoked binding; inspect before rebinding")
            validate_admin({**prior, "role": "admin", "is_active": True})
            validate_url(prior["url"], "/mcp")
        if NAME in records:
            raise ValueError("Remove the existing connector before rebinding")
        # Explicit operator action only; the background task must keep treating
        # the revoked record as a tombstone until the final auth commit.
        prior = {}
    if prior == {"revoked": True} and action == "rotate":
        prior = {}
    entry = records.get(NAME)
    if NAME in records and (not isinstance(entry, dict) or not prior
                            or entry.get("managed_by") != NAME or entry.get("url") != prior.get("url")):
        raise ValueError("Unmanaged or conflicting connector; inspect before retrying")
    if prior and any(prior.get(k) != v for k, v in identity.items()):
        raise ValueError("Administrator changed; revoke the old binding, then use rebind")
    binding = dict(identity, url=url)
    if prior and action != "rotate":
        if not entry or not isinstance(entry.get("headers"), dict):
            raise ValueError("Incomplete binding; rotate to recover")
        header = entry["headers"].get("Authorization", "")
        match = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", str(header))
        if not match or prior != dict(binding, sha256=hashlib.sha256(match[1].encode()).hexdigest()):
            raise ValueError("Revoked or inconsistent binding; rotate to recover")
        token = match[1]
    elif not check:
        token = secrets.token_urlsafe(32)
    if check:
        return
    records[NAME] = {"managed_by": NAME, "transport": "streamable-http", "url": url,
                     "integration_type": "remote-mcp", "state": "connected", "enabled": True,
                     "headers": {"Authorization": "Bearer " + token}}
    if prior and action == "install" and data == original and not (state.stat().st_mode & 0o077):
        return
    # Commit the server digest last. A failed workspace write never activates a new token.
    if read_record(state) != original:
        raise DiscoveryError("Workspace connector state changed; retry after other writers finish")
    save(state, data, workspace=True)
    try:
        save(auth, dict(binding, sha256=hashlib.sha256(token.encode()).hexdigest()))
    except OSError:
        if read_record(state) == data:
            save(state, original, workspace=True)
        raise


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def trusted_record(path):
    meta = path.lstat()
    if meta.st_uid or meta.st_mode & 0o022 or not stat.S_ISREG(meta.st_mode):
        raise ValueError("Expected a protected, root-owned record")
    return read_record(path)


# Run each read-only query in its owning product Python environment. Only
# identity/readiness fields cross the process boundary, never DB credentials.
MANAGER_QUERY = """
import asyncio, json
from sqlalchemy import Boolean, text
from app import database
from app.config import settings

async def lookup():
    engine = database.init_engine()
    try:
        name = settings.AGENTOS_ADMIN_USERNAME.strip().lower()
        query = text('SELECT id, username, role, is_active FROM "user" WHERE username = :name').columns(is_active=Boolean)
        async with engine.connect() as conn:
            row = (await conn.execute(query, {"name": name})).one()
        print(json.dumps(dict(user_id=str(row.id), username=row.username, role=row.role, is_active=row.is_active)))
    finally:
        await database.dispose_engine()

asyncio.run(lookup())
"""

OWNERSHIP_QUERY = """
import json, sys
from app.config import settings
from app.services.workspace_api_client import get_workspace_api_client

record = get_workspace_api_client().get_ownership(sys.argv[1])
print(json.dumps(None if record is None else dict(
    owner=record.owner, state=record.state, node_id=record.node_id, node_ip=record.node_ip,
    access_path=record.access_path, uid=settings.AGENTOS_SYS_UID)))
"""

WORKSPACE_QUERY = """
import json, sys
from app.config import settings
from app.core.fs_utils import home_path, config_yaml_path
from app.handlers.assets_async import preset_assets_pending

username = sys.argv[1]
home = home_path(username)
print(json.dumps({
    'username': username, 'home': str(home), 'exists': home.is_dir(),
    'uid': settings.AGENTOS_SYS_UID,
    'workspace': {'exists': (home / 'workspace').is_dir()},
    'config': {'exists': config_yaml_path(username).is_file()},
    'assets': {'preset_pending': preset_assets_pending(username)},
}))
"""


class DiscoveryError(ValueError):
    pass


def query(argv, component, **options):
    try:
        return subprocess.run(argv, check=True, timeout=20, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                              cwd="/", **options).stdout.strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise DiscoveryError(f"{component} unavailable; check installation and readiness") from None


def discover_admin():
    # Do not guess 'admin', pick the first administrator, or use a directory name.
    docker = ["docker", "--host", "unix:///var/run/docker.sock"]
    container = query(docker + ["ps", "-q", "--no-trunc", "--filter", "label=com.docker.compose.project=agentos-manager",
                                "--filter", "label=com.docker.compose.service=agentos"], "Manager container")
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise DiscoveryError("Expected exactly one running local Manager container")
    result = query(docker + ["exec", "-w", "/opt/agentos/backend", container,
                             "/opt/agentos/backend/.venv/bin/python", "-B", "-c", MANAGER_QUERY], "Manager user lookup")
    return json.loads(result)


def platform_query(program, username):
    # Gateway's default sandbox-type probe may stat root-only ADX config. Neither
    # query uses sandbox settings. Keep real workspace settings from Gateway .env.
    env = {"PATH": "/usr/bin:/bin", "HOME": "/home/agentos", "ADX_CONFIG_DIR": "/var/empty"}
    result = query(["/usr/local/mindagent/.venv/bin/python", "-I", "-B", "-c", program, username],
                   "Platform workspace lookup", user="agentos", group="agentos", extra_groups=[], env=env)
    return json.loads(result)


def local_workspace(username):
    return platform_query(WORKSPACE_QUERY, username)


def mount_record(target):
    # Stat first to trigger autofs. Never accept a parent filesystem as the mount.
    info = target.stat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_nlink:
        raise DiscoveryError("Missing or stale workspace mount")
    for line in reversed(Path("/proc/self/mountinfo").read_text().splitlines()):
        left, right = line.split(" - ", 1)
        fields = left.split()
        if fields[4] != str(target):
            continue
        kind, source, options = right.split()[:3]
        if kind == "autofs" or "rw" not in fields[5].split(",") or "rw" not in options.split(","):
            raise DiscoveryError("Workspace mount unavailable or read-only")
        return kind, source
    raise DiscoveryError("Expected a mounted workspace, refusing plain directory")


def local_ip(address):
    interfaces = json.loads(query(["ip", "-j", "-4", "addr", "show"], "Local address lookup"))
    return any(item.get("local") == address for interface in interfaces for item in interface.get("addr_info", []))


def resolve_workspace(args, username, home):
    # Query ownership BEFORE touching the access path (autofs negative cache).
    record = platform_query(OWNERSHIP_QUERY, username)
    if (not isinstance(record, dict) or record.get("owner") != username or record.get("state") != "ready"
            or record.get("access_path") != str(home) or not home.is_absolute()
            or home.parent.resolve(strict=True) != home.parent):
        raise DiscoveryError("Workspace ownership missing, mismatched or not ready")
    node = record.get("node_id")
    if not isinstance(node, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", node) or ".." in node:
        raise DiscoveryError("Invalid workspace node ID")
    address = str(ipaddress.IPv4Address(record["node_ip"]))
    if not args.storage_root.is_absolute() or not args.afs_import_root.is_absolute():
        raise DiscoveryError("Storage roots must be absolute")
    if home.is_symlink():
        # AFS publishes exactly one trusted link. The import mount contains all users.
        mount = args.afs_import_root / node / "users"
        physical = mount / username
        if home.readlink() != physical or physical.resolve(strict=True) != physical:
            raise DiscoveryError("AFS link does not match workspace ownership")
        storage = args.storage_root
        backend = "afs"
    else:
        # On autofs the per-user directory is itself the bind/NFS mount.
        physical = mount = home
        storage = args.storage_root / username
        backend = "autofs-nfs"
    kind, source = mount_record(mount)
    if kind in ("nfs", "nfs4"):
        if source.rstrip("/") != f"{address}:{storage}":
            raise DiscoveryError("NFS export does not match workspace ownership")
    elif not local_ip(address) or not mount.samefile(storage):
        raise DiscoveryError("Local workspace bind does not match ownership or storage root")
    info = physical.stat()
    if not info.st_nlink or not stat.S_ISDIR(info.st_mode) or info.st_uid != record.get("uid"):
        raise DiscoveryError("Stale workspace or unexpected owner")
    print(f"Workspace verified: {backend}, node={node}, mount={kind}")
    return physical


def endpoint_from_unit(unit):
    matches = re.findall(r"^ExecStart=\S+ -B /usr/local/lib/system-mcp-server/server\.py --host (\S+) --port (\d+)$",
                         unit, re.MULTILINE)
    if len(matches) != 1:
        raise DiscoveryError("Cannot determine system-mcp-server endpoint; check the installed unit or specify --url")
    host, port = matches[0]
    ip = ipaddress.IPv4Address(host)
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast or not 1 <= int(port) <= 65535:
        raise ValueError("Invalid MCP deployment address")
    return f"http://{ip}:{port}/mcp"


def discover_url():
    query(["systemctl", "is-active", "--quiet", "system-mcp-server.service"], "system-mcp-server.service")
    unit = Path("/etc/systemd/system/system-mcp-server.service")
    meta = unit.lstat()
    if meta.st_uid or meta.st_mode & 0o022 or not stat.S_ISREG(meta.st_mode):
        raise DiscoveryError("Untrusted system-mcp-server unit")
    return endpoint_from_unit(unit.read_text(encoding="utf-8"))


def verify_workspace(args, username, home):
    if args.workspace_record:
        data = trusted_record(args.workspace_record)["data"]
    elif args.platform:
        validate_url(args.platform, "", scheme="https")
        if not all((args.ca, args.cert, args.key)):
            raise ValueError("Platform mTLS requires CA, certificate and private key")
        context = ssl.create_default_context(cafile=args.ca)
        context.load_cert_chain(args.cert, args.key)
        opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=context))
        target = args.platform + "/api/v1/workspace?" + urlencode({"username": username})
        with opener.open(target, timeout=15) as response:
            data = json.load(response)["data"]
    else:
        data = local_workspace(username)
        if data["uid"] is None or data["uid"] != home.stat().st_uid:
            raise DiscoveryError("Unexpected Platform workspace owner")
    pending = data["assets"]["preset_pending"]
    if pending == {"mcp": ["rag"]}:
        # A deliberately disconnected RAG is reported as pending on B050.
        # Only tolerate an existing explicit disconnect, never a missing preset.
        state = read_record(home / ".jiuwenswarm/agent/workspace/mcp/state.json")
        if state.get("mcp", {}).get("rag", {}).get("state") == "disconnected":
            pending = {}
    if (data["username"] != username or data["exists"] is not True or Path(data["home"]) != home
            or data["workspace"]["exists"] is not True or data["config"]["exists"] is not True
            or pending != {}):
        raise DiscoveryError("Workspace unavailable, wrong owner or presets still pending")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("revoke")
    commands.add_parser("auto", help="Automatic enrollment for the background service")
    for action in ("install", "rotate", "rebind"):
        cmd = commands.add_parser(action)
        if action != "rebind":
            cmd.add_argument("--admin-record", type=Path, help="Override local Manager discovery with a trusted user record")
        cmd.add_argument("--home-base", type=Path, default=HOME_BASE)
        cmd.add_argument("--storage-root", type=Path, default=STORAGE)
        cmd.add_argument("--afs-import-root", type=Path, default=IMPORTS)
        cmd.add_argument("--url", help="Override the installed MCP HTTP endpoint")
        cmd.add_argument("--check", action="store_true", help="Validate inputs without generating credentials or writing state")
        source = cmd.add_mutually_exclusive_group()
        source.add_argument("--workspace-record", type=Path, help="Fresh trusted GET /api/v1/workspace response")
        source.add_argument("--platform", help="Platform mTLS origin, no trailing slash")
        for field in ("ca", "cert", "key"):
            cmd.add_argument("--" + field)
    args = parser.parse_args(argv)
    if args.action in ("install", "rotate", "rebind"):
        if not args.platform and any((args.ca, args.cert, args.key)):
            parser.error("--ca, --cert and --key require --platform")
    return args


@contextmanager
def workspace_state(physical, owner, check):
    # Pin each directory while walking a user-writable tree as root. Only the
    # already validated AFS entrance may be a link. Never chown a path by name.
    folder = physical
    fd = None
    try:
        if os.name == "posix":
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open(physical, flags)
            if not os.path.samestat(owner, os.fstat(fd)):
                raise DiscoveryError("Workspace changed during provisioning")
            folder = Path(f"/proc/self/fd/{fd}")
        for part in (".jiuwenswarm", "agent", "workspace", "mcp"):
            child = folder / part
            create = not child.exists() and not check and part != ".jiuwenswarm"
            if create:
                child.mkdir(mode=0o700)
            if check and not child.exists() and not child.is_symlink():
                yield child / "state.json"
                return
            if fd is not None:
                new_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = new_fd
                folder = Path(f"/proc/self/fd/{fd}")
                if create:
                    os.fchown(fd, owner.st_uid, owner.st_gid)
            else:
                folder = child
            if not folder.is_dir() or folder.stat().st_uid != owner.st_uid:
                raise ValueError("Workspace owner mismatch")
        state = folder / "state.json"
        if state.exists() and state.lstat().st_uid != owner.st_uid:
            raise ValueError("MCP state owner mismatch")
        yield state
    finally:
        if fd is not None:
            os.close(fd)


def run_preset(args):
    url = args.url or discover_url()
    validate_url(url, "/mcp")
    admin_record = getattr(args, "admin_record", None)
    admin = trusted_record(admin_record) if admin_record else discover_admin()
    if not isinstance(admin, dict):
        raise DiscoveryError("Invalid Manager response")
    try:
        username = validate_admin(admin)["username"]
    except ValueError:
        raise DiscoveryError("Default administrator is missing, inactive or has an invalid identity") from None
    home = args.home_base / username
    physical = resolve_workspace(args, username, home)
    folder = physical / ".jiuwenswarm" / "agent" / "workspace" / "mcp"
    config = physical / ".jiuwenswarm/config/config.yaml"
    if (folder.resolve() != folder or (physical / "workspace").is_symlink()
            or not (physical / "workspace").is_dir() or config.resolve() != config):
        raise DiscoveryError("Workspace missing or unsafe; wait for Manager initialization")
    if not config.is_file():
        raise DiscoveryError("Workspace configuration is not ready")
    owner = physical.stat()
    verify_workspace(args, username, home)
    if not os.path.samestat(owner, home.stat()) or home.resolve(strict=True) != physical:
        raise DiscoveryError("Workspace changed during provisioning")
    with workspace_state(physical, owner, args.check) as state:
        if (folder.resolve() != folder or not os.path.samestat(owner, home.stat())
                or (not args.check and not state.parent.samefile(folder))):
            raise DiscoveryError("Workspace changed during provisioning")
        provision(state, AUTH, admin, url, args.action, check=args.check)
    print(f"system-mcp-server: {'check passed' if args.check else args.action + ' completed'} for {username} ({url})")


@contextmanager
def preset_lock():
    import fcntl
    with (AUTH.parent / "preset.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def auto_preset(*, timeout=600, interval=10, slow_interval=None):
    # No lock while sleeping: operations can revoke even before first enrollment.
    # Manager may be installed much later than Platform. Only readiness
    # failures retry; binding conflicts remain terminal.
    deadline = time.monotonic() + timeout
    while True:
        try:
            with preset_lock():
                prior = read_record(AUTH)
                if AUTH.exists() and "sha256" not in prior:
                    print("system-mcp-server: binding disabled; automatic enrollment skipped")
                    return
                args = parse_args(["install"])
                args.url = discover_url()
                health = args.url.removesuffix("/mcp") + "/healthz"
                status = query(["curl", "-q", "--noproxy", "*", "--max-time", "3",
                                "-sS", "-o", "/dev/null", "-w", "%{http_code}", health], "MCP HTTP readiness")
                if status != "204":
                    raise DiscoveryError("MCP HTTP endpoint is not ready")
                # An existing binding is verified without rewriting user choices.
                args.check = bool(prior)
                run_preset(args)
                return
        except (DiscoveryError, FileNotFoundError, BlockingIOError) as error:
            reason = str(error) if isinstance(error, DiscoveryError) else type(error).__name__
            remaining = deadline - time.monotonic()
            if remaining <= 0 and slow_interval is None:
                raise DiscoveryError(f"Automatic enrollment timed out: {reason}") from None
            delay = slow_interval if remaining <= 0 else min(interval, remaining)
            print(f"system-mcp-server: waiting for dependencies: {reason}; retry in {delay:g}s")
            time.sleep(delay)


def main():
    args = parse_args()
    if os.name != "posix" or os.geteuid() != 0:
        raise DiscoveryError("Run as the deployment administrator on the Linux management node")
    if not AUTH.parent.is_dir():
        raise DiscoveryError("Missing system-mcp-server configuration directory; start the service first")
    if args.action == "auto":
        return auto_preset(slow_interval=120)
    if args.action != "revoke" and args.check:
        return run_preset(args)
    with preset_lock():
        if args.action == "revoke":
            revoke(AUTH)
            print("system-mcp-server: revoked")
        else:
            run_preset(args)


if __name__ == "__main__":
    try:
        main()
    except DiscoveryError as error:
        raise SystemExit(f"Provisioning failed: {error}") from None
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(f"Provisioning failed ({type(error).__name__}); check identity, endpoint, workspace and binding") from None
