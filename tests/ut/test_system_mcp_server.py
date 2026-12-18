"""AgentOS MCP acceptance: isolated state, no real home, systemd or credentials."""
import asyncio
import importlib.util
import ipaddress
import json
import os
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

MODULE = Path(__file__).resolve().parents[2] / "deploy" / "system-mcp-server"
# RFC 5737 documentation addresses, used only as isolated test fixtures.
DOCUMENTATION_NETWORK = ipaddress.IPv4Network((0xC0000200, 24))


def documentation_ip(host):
    return str(DOCUMENTATION_NETWORK[host])


def load(name):
    spec = importlib.util.spec_from_file_location(name, MODULE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


server = load("server")
preset = load("preset-connector")


@pytest.fixture
def paths(tmp_path):
    state = tmp_path / "home" / "mcp" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"mcp": {"rag": {"enabled": True}}, "version": 1}))
    return state, tmp_path / "auth.json"


URL = "http://appliance.example:9722/mcp"
ADMIN = {"username": "ops", "user_id": "27507b39-ec6a-412f-8816-e2f2b54f6f55", "role": "admin", "is_active": True}


def apply(paths, action="install"):
    state, auth = paths
    preset.provision(state, auth, ADMIN, URL, action)
    data = json.loads(state.read_text())
    assert data["version"] == 1 and data["mcp"]["rag"] == {"enabled": True}
    entry = data["mcp"]["system-mcp-server"]
    assert entry["state"] == "connected" and entry["enabled"] is True
    assert entry["url"] == URL
    return entry["headers"]["Authorization"]


def test_idempotent_and_conflict(paths):
    state, auth = paths
    header = apply(paths)
    assert header.split()[1] not in auth.read_text()
    assert apply(paths) == header
    before = auth.read_bytes()
    state.write_text(json.dumps({"mcp": {"system-mcp-server": {"url": "https://other.example/mcp"}}}))
    with pytest.raises(ValueError):
        apply(paths)
    assert auth.read_bytes() == before
    assert json.loads(state.read_text())["mcp"]["system-mcp-server"] == {"url": "https://other.example/mcp"}


def test_legacy_connector_blocks_new_enrollment(paths):
    state, auth = paths
    state.write_text(json.dumps({"mcp": {"agentos-mcp": {"enabled": False}}}))
    before = state.read_bytes()
    with pytest.raises(ValueError, match="Legacy agentos-mcp"):
        preset.provision(state, auth, ADMIN, URL, "install")
    assert state.read_bytes() == before and not auth.exists()


@pytest.mark.parametrize("override", [{"role": "user"}, {"is_active": False}, {"username": "../ops"}])
def test_reject_ineligible_target(paths, override):
    state, auth = paths
    before = state.read_bytes()
    with pytest.raises(ValueError):
        preset.provision(state, auth, ADMIN | override, URL, "install")
    assert not auth.exists() and state.read_bytes() == before


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def assert_ping(session):
    tools = (await session.list_tools()).tools
    assert [tool.name for tool in tools] == ["system_mcp_server_ping"]
    assert not tools[0].inputSchema.get("properties")
    reply = await session.call_tool("system_mcp_server_ping", {})
    assert not reply.isError
    expected = {"service": "system-mcp-server", "status": "ok", "version": "0.1.0"}
    assert reply.structuredContent == expected
    assert json.loads(reply.content[0].text) == expected


@pytest.mark.anyio
async def test_real_sdk_discovery_and_revocation(paths):
    _, auth = paths
    app = server.create_app(auth)
    async with app.mcp.session_manager.run(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=URL
    ) as client:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "system_mcp_server_ping", "arguments": {}}}
        assert (await client.post(URL, json=call)).status_code == 401
        client.headers["Authorization"] = "Bearer invalid"
        assert (await client.post(URL, json=call)).status_code == 401
        client.headers["Authorization"] = apply(paths)
        async with streamable_http_client(URL, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                assert (await session.initialize()).serverInfo.name == "system-mcp-server"
                await assert_ping(session)
        new_header = apply(paths, "rotate")
        assert (await client.post(URL)).status_code == 401
        client.headers["Authorization"] = new_header
        preset.revoke(auth)
        assert (await client.post(URL)).status_code == 401
        with pytest.raises(ValueError):
            apply(paths)


@pytest.mark.anyio
async def test_rebind_requires_revocation_and_switches_credentials(paths, tmp_path):
    old_state, auth = paths
    old_header = apply(paths)
    old_workspace = old_state.read_bytes()
    app = server.create_app(auth)
    new_state = tmp_path / "new-state.json"
    new_state.write_text(json.dumps({"version": 1, "mcp": {"rag": {"enabled": True}}}))
    new_admin = ADMIN | {"username": "newadmin", "user_id": "36ad453b-3212-4349-bcec-c96aba20dd5a"}
    original_new = new_state.read_bytes()
    with pytest.raises(ValueError, match="explicitly revoked"):
        preset.provision(new_state, auth, new_admin, URL, "rebind")
    assert new_state.read_bytes() == original_new
    preset.revoke(auth)
    tombstone = auth.read_bytes()
    with pytest.raises(ValueError, match="Administrator changed"):
        preset.provision(new_state, auth, new_admin, URL, "install")
    assert auth.read_bytes() == tombstone
    preset.provision(new_state, auth, new_admin, URL, "rebind", check=True)
    assert auth.read_bytes() == tombstone and new_state.read_bytes() == original_new
    preset.provision(new_state, auth, new_admin, URL, "rebind")
    new_header = json.loads(new_state.read_text())["mcp"]["system-mcp-server"]["headers"]["Authorization"]
    assert old_header != new_header and old_state.read_bytes() == old_workspace
    assert json.loads(auth.read_text())["user_id"] == new_admin["user_id"]
    assert json.loads(new_state.read_text())["mcp"]["rag"] == {"enabled": True}
    async with app.mcp.session_manager.run(), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=URL) as client:
        assert (await client.post(URL, headers={"Authorization": old_header})).status_code == 401
        assert (await client.post(URL, headers={"Authorization": new_header})).status_code != 401


def test_rebind_conflict_and_write_failure_keep_tombstone(paths, tmp_path, monkeypatch):
    old_state, auth = paths
    apply(paths)
    preset.revoke(auth)
    tombstone = auth.read_bytes()
    new_state = tmp_path / "new-state.json"
    new_admin = ADMIN | {"username": "newadmin", "user_id": "36ad453b-3212-4349-bcec-c96aba20dd5a"}
    new_state.write_text(json.dumps({"version": 1, "mcp": {"system-mcp-server": {"url": "https://other/mcp"}}}))
    conflict = new_state.read_bytes()
    with pytest.raises(ValueError, match="existing connector"):
        preset.provision(new_state, auth, new_admin, URL, "rebind")
    assert new_state.read_bytes() == conflict and auth.read_bytes() == tombstone
    new_state.write_text(json.dumps({"version": 1, "mcp": {"rag": {"enabled": True}}}))
    before = new_state.read_bytes()
    save = preset.save

    def fail_auth(path, *args, **kwargs):
        if path == auth:
            raise OSError("disk full")
        save(path, *args, **kwargs)

    monkeypatch.setattr(preset, "save", fail_auth)
    with pytest.raises(OSError):
        preset.provision(new_state, auth, new_admin, URL, "rebind")
    assert json.loads(new_state.read_bytes()) == json.loads(before) and auth.read_bytes() == tombstone
    assert old_state.is_file()


@pytest.mark.parametrize("invalid", [{}, {"other": "value"}, {"username": "ops", "user_id": "bad", "url": URL}])
def test_rebind_rejects_missing_or_corrupt_tombstone(paths, invalid):
    state, auth = paths
    auth.write_text(json.dumps(invalid))
    before = state.read_bytes(), auth.read_bytes()
    with pytest.raises(ValueError):
        preset.provision(state, auth, ADMIN, URL, "rebind")
    assert (state.read_bytes(), auth.read_bytes()) == before


def test_rebind_uses_live_manager_discovery(automatic, monkeypatch):
    state, _, _ = automatic
    preset.auto_preset()
    preset.revoke(preset.AUTH)
    state.unlink()
    current = ADMIN | {"user_id": "36ad453b-3212-4349-bcec-c96aba20dd5a"}
    monkeypatch.setattr(preset, "discover_admin", lambda: current)
    args = preset.parse_args(["rebind"])
    preset.run_preset(args)
    assert json.loads(preset.AUTH.read_text())["user_id"] == current["user_id"]
    with pytest.raises(SystemExit):
        preset.parse_args(["rebind", "--admin-record", "admin.json"])


@pytest.mark.parametrize("url", ["https://appliance.example/mcp", "http://host/mcp?token=x", "http://user@host/mcp"])
def test_refuse_unsafe_endpoint(paths, url):
    with pytest.raises(ValueError):
        preset.provision(*paths, ADMIN, url, "install")
    assert not paths[1].exists()


def test_rotation_rollback(paths, monkeypatch):
    state, auth = paths
    apply(paths)
    before = (state.read_bytes(), auth.read_bytes())
    save = preset.save

    def fail_auth(path, *args, **kwargs):
        if path == auth:
            raise OSError("disk full")
        save(path, *args, **kwargs)

    monkeypatch.setattr(preset, "save", fail_auth)
    with pytest.raises(OSError):
        apply(paths, "rotate")
    assert (state.read_bytes(), auth.read_bytes()) == before


def test_module_lifecycle(tmp_path):
    # Run actual module hooks, isolating all targets and replacing system services.
    script = r"""set -euo pipefail
SCRIPT_DIR=$PWD/deploy
source deploy/system-mcp-server/module.sh
cd "$1"
_mcp_dir=$PWD/app
_mcp_conf=$PWD/conf
_mcp_unit=$PWD/mcp.service
_mcp_preset_unit=$PWD/preset.service
_mcp_legacy_unit=$PWD/legacy.service
_mcp_legacy_preset_unit=$PWD/legacy-preset.service
_mcp_legacy_auth=$PWD/legacy-auth.json
BIND_IP=__NODE_IP__
ADX_BUSINESS_PYTHON=/usr/bin/true
python3() { case "${!#}" in coordinator-ip) echo __NODE_IP__;; single-node) echo "${fixture_single:-1}";; esac; }
systemctl() { echo "$*" >> calls; if [[ $1 == show ]]; then echo "${unit_state:-exited}"; fi; }
getent() { return 0; }
id() { return 0; }
groupadd() { return 1; }
useradd() { return 1; }
install() { if [[ "$1 $2" == '-d -o' ]]; then mkdir -p "$_mcp_conf"; else command install "$@"; fi; }
curl() { echo 204; return "${curl_failure:-0}"; }
sleep() { :; }
warning() { :; }
_security_config_path() { echo config; }
system-mcp-server_install
system-mcp-server_install
test -f app/server.py && test -f app/preset-connector.py
fixture_single=0
BIND_IP=__OTHER_IP__ system-mcp-server_up
test ! -e calls
touch "$_mcp_legacy_auth"
if system-mcp-server_up; then exit 14; fi
test ! -e calls
rm "$_mcp_legacy_auth"
touch "$_mcp_legacy_unit"
if system-mcp-server_up; then exit 15; fi
test ! -e calls
rm "$_mcp_legacy_unit"
system-mcp-server_up
grep -q 'restart system-mcp-server.service' calls
grep -q '^Type=simple' preset.service
grep -q 'preset-connector.py auto$' preset.service
if grep -Eq 'LoadCredential=|platform-security-materialize|--ca-file' mcp.service preset.service; then exit 7; fi
grep -q '^enable system-mcp-server-preset.service$' calls
grep -q '^--no-block restart system-mcp-server-preset.service$' calls
system-mcp-server_status | grep -F 'system-mcp-server-preset|running|preset exited'
unit_state=running system-mcp-server_status | grep -F 'system-mcp-server-preset|n/a|preset running'
unit_state=failed system-mcp-server_status | grep -F 'system-mcp-server-preset|failed|preset failed'
system-mcp-server_down
test "$(tail -2 calls | head -1)" = 'disable --now system-mcp-server-preset.service'
test "$(tail -1 calls)" = 'disable --now system-mcp-server.service'
: > calls
if curl_failure=1 system-mcp-server_up; then exit 8; fi
if grep -q 'restart system-mcp-server-preset' calls; then exit 9; fi
system-mcp-server_up
: > calls
BIND_IP=__OTHER_IP__ system-mcp-server_up
grep -q 'disable --now system-mcp-server-preset.service' calls
if grep -q restart calls; then exit 10; fi
system-mcp-server_uninstall
system-mcp-server_uninstall
test ! -e mcp.service && test ! -e preset.service && test ! -e app/server.py
"""
    script = script.replace("__NODE_IP__", documentation_ip(1)).replace("__OTHER_IP__", documentation_ip(2))
    result = subprocess.run(["bash", "-c", script, "test", tmp_path.as_posix()], cwd=MODULE.parents[1],
                            capture_output=True, text=True, env={**os.environ, "BASH_ENV": ""})
    assert result.returncode == 0, result.stderr
    assert "|running|" in result.stdout


@pytest.mark.anyio
async def test_http_discovery(paths, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        preset.provision(*paths, ADMIN, url, "install")
        entry = json.loads(paths[0].read_text())["mcp"]["system-mcp-server"]
        service = uvicorn.Server(uvicorn.Config(server.create_app(paths[1], "127.0.0.1"),
                                 log_level="warning"))
        task = asyncio.create_task(service.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not service.started:
                    if task.done():
                        await task
                        pytest.fail("server exited before ready")
                    await asyncio.sleep(0.01)
            monkeypatch.setenv("NO_PROXY", "*")
            async with httpx.AsyncClient() as client:
                assert (await client.get(url.replace("/mcp", "/healthz"))).status_code == 204
                assert (await client.post(url)).status_code == 401
                client.headers.update(entry["headers"])
                async with streamable_http_client(entry["url"], http_client=client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        assert (await session.initialize()).serverInfo.name == "system-mcp-server"
                        await assert_ping(session)
        finally:
            service.should_exit = True
            await asyncio.wait_for(task, timeout=5)


def test_workspace_readiness(tmp_path, monkeypatch):
    data = {"username": "ops", "exists": True, "home": str(tmp_path), "workspace": {"exists": True},
            "config": {"exists": True}, "assets": {"preset_pending": {"mcp": ["rag"]}}}
    monkeypatch.setattr(preset, "trusted_record", lambda _: {"data": data})
    args = SimpleNamespace(workspace_record="snapshot")
    with pytest.raises(ValueError):
        preset.verify_workspace(args, "ops", tmp_path)
    data["assets"]["preset_pending"] = {}
    with pytest.raises(ValueError):
        preset.verify_workspace(args, "other", tmp_path)
    preset.verify_workspace(args, "ops", tmp_path)


@pytest.fixture
def appliance(tmp_path, monkeypatch):
    home = tmp_path / "ops"
    (home / "workspace").mkdir(parents=True)
    folder = home / ".jiuwenswarm/agent/workspace/mcp"
    folder.mkdir(parents=True)
    config = home / ".jiuwenswarm/config/config.yaml"
    config.parent.mkdir()
    config.write_text("{}")
    monkeypatch.setattr(preset, "AUTH", tmp_path / "auth.json")
    monkeypatch.setattr(preset, "HOME_BASE", tmp_path)
    monkeypatch.setattr(preset, "STORAGE", tmp_path / "storage")
    monkeypatch.setattr(preset, "IMPORTS", tmp_path / "imports")
    monkeypatch.setattr(preset, "discover_url", lambda: URL)
    monkeypatch.setattr(preset, "discover_admin", lambda: ADMIN.copy())
    status = {"username": "ops", "exists": True, "home": str(home), "workspace": {"exists": True},
              "config": {"exists": True}, "assets": {"preset_pending": {}}, "uid": home.stat().st_uid}
    monkeypatch.setattr(preset, "local_workspace", lambda user: status)
    monkeypatch.setattr(preset, "platform_query", lambda program, user: {
        "owner": user, "state": "ready", "node_id": "node-b", "node_ip": documentation_ip(11),
        "access_path": str(home), "uid": home.stat().st_uid})
    monkeypatch.setattr(preset, "mount_record", lambda target: ("nfs4", documentation_ip(11) + ":" + str(preset.STORAGE / "ops")))
    return folder / "state.json", status


def test_install_without_any_input_files(appliance):
    state, _ = appliance
    preset.run_preset(preset.parse_args(["install", "--check"]))
    assert not state.exists() and not preset.AUTH.exists()
    args = preset.parse_args(["install"])
    preset.run_preset(args)
    entry = json.loads(state.read_text())["mcp"]["system-mcp-server"]
    auth = preset.AUTH.read_bytes()
    assert entry["url"] == URL and entry["state"] == "connected"
    assert json.loads(auth)["user_id"] == ADMIN["user_id"]
    preset.run_preset(args)
    assert preset.AUTH.read_bytes() == auth
    preset.revoke(preset.AUTH)
    with pytest.raises(ValueError):
        preset.run_preset(args)
    assert "sha256" not in json.loads(preset.AUTH.read_bytes())


def test_auto_refuses_wrong_identity_or_pending_workspace(appliance, monkeypatch):
    state, status = appliance
    for key, value in [("username", "other"), ("assets", {"preset_pending": {"mcp": ["rag"]}}),
                       ("uid", status["uid"] + 1), ("home", str(state.parent))]:
        with monkeypatch.context() as patch:
            patch.setitem(status, key, value)
            with pytest.raises(ValueError):
                preset.run_preset(preset.parse_args(["install"]))
    monkeypatch.setattr(preset, "discover_admin", lambda: ADMIN | {"role": "user"})
    with pytest.raises(ValueError):
        preset.run_preset(preset.parse_args(["install"]))
    assert not state.exists() and not preset.AUTH.exists()


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0", "bad", str(ipaddress.IPv4Address(0xE0000001))])
def test_bad_automatic_address(host):
    with pytest.raises(ValueError):
        preset.endpoint_from_unit(f"ExecStart=/usr/bin/python3 -B /usr/local/lib/system-mcp-server/server.py --host {host} --port 9722")


def test_automatic_address():
    host = documentation_ip(10)
    unit = f"[Service]\nExecStart=/opt/venv/bin/python3.11 -B /usr/local/lib/system-mcp-server/server.py --host {host} --port 9722\n"
    assert preset.endpoint_from_unit(unit) == f"http://{host}:9722/mcp"


@pytest.mark.parametrize("containers", ["", "a" * 64 + "\n" + "b" * 64])
def test_manager_container_must_be_unique(monkeypatch, containers):
    calls = []

    def fake_query(argv, component, **options):
        calls.append(argv)
        return containers

    monkeypatch.setattr(preset, "query", fake_query)
    with pytest.raises(preset.DiscoveryError):
        preset.discover_admin()
    assert len(calls) == 1 and "ps" in calls[0]


def test_check_never_generates_credentials_or_creates_folders(appliance, monkeypatch):
    state, _ = appliance
    state.parent.rmdir()
    monkeypatch.setattr(preset.secrets, "token_urlsafe", lambda _: pytest.fail("credential generated"))
    preset.run_preset(preset.parse_args(["install", "--check"]))
    assert not state.parent.exists() and not preset.AUTH.exists()


def test_manual_inputs_still_work(appliance, monkeypatch):
    state, status = appliance
    records = {"admin.json": ADMIN, "workspace.json": {"data": status}}
    monkeypatch.setattr(preset, "trusted_record", lambda p: records[p.name])
    monkeypatch.setattr(preset, "discover_admin", lambda: pytest.fail("unexpected discovery"))
    monkeypatch.setattr(preset, "local_workspace", lambda _: pytest.fail("unexpected lookup"))
    preset.run_preset(preset.parse_args(["install", "--admin-record", "admin.json", "--url", URL,
                                         "--workspace-record", "workspace.json"]))
    assert json.loads(state.read_text())["mcp"]["system-mcp-server"]["url"] == URL


@pytest.mark.parametrize("field,value", [("owner", "other"), ("state", "offline"), ("node_id", ".."),
                                          ("access_path", "/tmp/other"), ("node_ip", documentation_ip(12))])
def test_wrong_mount_or_ownership_stops_install(appliance, monkeypatch, field, value):
    original = preset.platform_query
    monkeypatch.setattr(preset, "platform_query", lambda *a: original(*a) | {field: value})
    with pytest.raises(preset.DiscoveryError):
        preset.run_preset(preset.parse_args(["install"]))
    assert not appliance[0].exists() and not preset.AUTH.exists()


def test_afs_published_link(appliance, tmp_path, monkeypatch):
    state, status = appliance
    home = Path(status["home"])
    target = tmp_path / "imports/node-b/users/ops"
    target.parent.mkdir(parents=True)
    home.rename(target)
    try:
        home.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            pytest.skip("Windows requires symlink privileges")
        raise
    args = preset.parse_args(["install", "--afs-import-root", str(tmp_path / "imports")])
    monkeypatch.setattr(preset, "mount_record", lambda path: ("nfs4", documentation_ip(11) + ":" + str(preset.STORAGE)))
    preset.run_preset(args)
    assert state.is_file() and state.samefile(target / state.relative_to(home))
    args.afs_import_root = tmp_path / "different"
    with pytest.raises(preset.DiscoveryError):
        preset.run_preset(args)


def test_autofs_local_bind(appliance, tmp_path, monkeypatch):
    monkeypatch.setattr(preset, "mount_record", lambda path: ("ext4", "/dev/vda1"))
    monkeypatch.setattr(preset, "local_ip", lambda ip: True)
    args = preset.parse_args(["install", "--storage-root", str(tmp_path)])
    preset.run_preset(args)
    monkeypatch.setattr(preset, "local_ip", lambda ip: False)
    with pytest.raises(preset.DiscoveryError):
        preset.run_preset(args)


def test_disconnected_rag_remains_disconnected(appliance):
    state, status = appliance
    status["assets"]["preset_pending"] = {"mcp": ["rag"]}
    state.write_text(json.dumps({"mcp": {"rag": {"state": "disconnected"}}}))
    preset.run_preset(preset.parse_args(["install"]))
    assert json.loads(state.read_text())["mcp"]["rag"] == {"state": "disconnected"}


@pytest.mark.parametrize("fs,options", [("autofs", "rw"), ("nfs4", "ro"), ("ext4", "rw")])
def test_exact_mount_and_readonly(tmp_path, monkeypatch, fs, options):
    target = tmp_path / "ops"
    target.mkdir()
    lines = [f"121 1 8:1 / {tmp_path} rw - ext4 /dev/vda1 rw"]
    monkeypatch.setattr(Path, "read_text", lambda self: "\n".join(lines))
    with pytest.raises(preset.DiscoveryError):
        preset.mount_record(target)
    lines.append(f"122 121 8:1 / {target} rw - {fs} /dev/vda1 {options}")
    if fs == "ext4":
        assert preset.mount_record(target) == ("ext4", "/dev/vda1")
    else:
        with pytest.raises(preset.DiscoveryError):
            preset.mount_record(target)


@pytest.fixture
def automatic(appliance, monkeypatch):
    from contextlib import nullcontext
    state, status = appliance
    waits = []
    monkeypatch.setattr(preset, "preset_lock", nullcontext)
    monkeypatch.setattr(preset, "time", SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append))

    def ready(argv, name):
        assert "--cacert" not in argv
        assert argv[-1] == URL.replace("/mcp", "/healthz")
        return "204"

    monkeypatch.setattr(preset, "query", ready)
    return state, status, waits


def test_automatic_wait_then_verify_without_rewriting(automatic, monkeypatch):
    state, status, waits = automatic
    results = iter([preset.DiscoveryError("Manager starting"), ADMIN, ADMIN, ADMIN])

    def discover():
        item = next(results)
        if isinstance(item, Exception):
            raise item
        status["workspace"]["exists"] = len(waits) >= 2
        return item

    monkeypatch.setattr(preset, "discover_admin", discover)
    preset.auto_preset()
    assert waits == [10, 10]
    data = json.loads(state.read_text())
    data["mcp"]["system-mcp-server"]["state"] = "disconnected"
    state.write_text(json.dumps(data))
    before = (state.read_bytes(), preset.AUTH.read_bytes())
    monkeypatch.setattr(preset, "save", lambda *a, **kw: pytest.fail("unexpected rewrite"))
    preset.auto_preset()
    assert (state.read_bytes(), preset.AUTH.read_bytes()) == before


@pytest.mark.parametrize("fault", ["redirect", "pending", "ownership", "lock"])
def test_automatic_timeout_without_writes(automatic, fault, monkeypatch):
    state, status, waits = automatic
    if fault == "redirect":
        monkeypatch.setattr(preset, "query", lambda *a: "301")
    elif fault == "pending":
        status["assets"]["preset_pending"] = {"mcp": ["rag"]}
    elif fault == "ownership":
        status["uid"] += 1
    else:
        def busy():
            raise BlockingIOError()
        monkeypatch.setattr(preset, "preset_lock", busy)
    with pytest.raises(preset.DiscoveryError, match="timed out"):
        preset.auto_preset(timeout=23)
    assert waits == [10, 10, 3]
    assert not state.exists() and not preset.AUTH.exists()


@pytest.mark.parametrize("provisioned", [False, True])
def test_auto_never_restores_revoked_authorization(automatic, provisioned, monkeypatch):
    state, _, waits = automatic
    if provisioned:
        preset.auto_preset()
    preset.revoke(preset.AUTH)
    before = preset.AUTH.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(preset, "query", lambda *a: pytest.fail("revoked binding should short-circuit"))
        preset.auto_preset()
    assert not waits and preset.AUTH.read_bytes() == before
    assert "sha256" not in json.loads(before)
    assert state.exists() is provisioned
    preset.run_preset(preset.parse_args(["rotate"]))
    assert "sha256" in json.loads(preset.AUTH.read_bytes())


def test_auto_rejects_conflict_without_retries(automatic):
    state, _, waits = automatic
    state.write_text('{"mcp":{"system-mcp-server":{}}}')
    with pytest.raises(ValueError, match="conflicting"):
        preset.auto_preset()
    assert not waits and not preset.AUTH.exists()


def test_auto_does_not_clobber_concurrent_asset_change(automatic, monkeypatch):
    state, _, _ = automatic
    def change_state(_):
        state.write_text('{"mcp":{"external":{}}}')
        return "test-only"
    monkeypatch.setattr(preset.secrets, "token_urlsafe", change_state)
    with pytest.raises(preset.DiscoveryError, match="timed out"):
        preset.auto_preset(timeout=0)
    assert list(json.loads(state.read_text())["mcp"]) == ["external"]
    assert not preset.AUTH.exists()


def test_delayed_manager_and_early_revocation(automatic, monkeypatch):
    state, _, waits = automatic

    def discover():
        if sum(waits) < 720:
            raise preset.DiscoveryError("Manager not installed")
        return ADMIN

    monkeypatch.setattr(preset, "discover_admin", discover)
    preset.auto_preset(slow_interval=120)
    assert waits == [10] * 60 + [120]
    before = state.read_bytes(), preset.AUTH.read_bytes()
    preset.auto_preset(slow_interval=120)
    assert (state.read_bytes(), preset.AUTH.read_bytes()) == before
    waits.clear()

    def revoke_while_waiting(delay):
        waits.append(delay)
        if delay == 120:
            preset.revoke(preset.AUTH)

    monkeypatch.setattr(preset.time, "sleep", revoke_while_waiting)
    preset.auto_preset(slow_interval=120)
    assert waits == [10] * 60 + [120]
    assert "sha256" not in json.loads(preset.AUTH.read_bytes()) and state.read_bytes() == before[0]


def test_upgrade_identity_conflict_does_not_rebind(automatic, monkeypatch):
    state, _, waits = automatic
    preset.auto_preset(slow_interval=120)
    before = state.read_bytes(), preset.AUTH.read_bytes()
    monkeypatch.setattr(preset, "discover_admin", lambda: dict(ADMIN, user_id="36ad453b-3212-4349-bcec-c96aba20dd5a"))
    with pytest.raises(ValueError, match="Administrator changed"):
        preset.auto_preset(slow_interval=120)
    assert not waits and (state.read_bytes(), preset.AUTH.read_bytes()) == before
