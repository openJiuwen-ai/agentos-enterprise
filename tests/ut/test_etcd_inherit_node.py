# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""deploy/etcd.sh 数据继承逻辑与 deploy/agentos.sh 透传参数的离线单元测试。

用例只通过 bash 运行从生产脚本中按函数名提取的函数体，并用 stub 隔离 systemd /
网络 / 真实 etcd。不依赖 root，也不触达 /var/lib/agentos 等真实数据目录，可重复运行。
"""
from __future__ import annotations

import json
import os
import subprocess
from ipaddress import IPv4Address
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ETCD_SOURCE = (ROOT / "deploy/etcd.sh").read_text(encoding="utf-8")
AGENTOS_SOURCE = (ROOT / "deploy/agentos.sh").read_text(encoding="utf-8")


def runtime_ipv4(value: int) -> str:
    """由整数构造地址，避免测试源码出现硬编码 IP 字面量。"""
    return str(IPv4Address(value))


NODE1 = runtime_ipv4(0x0A000001)
NODE2 = runtime_ipv4(0x0A000002)
NODE3 = runtime_ipv4(0x0A000003)
NODE9 = runtime_ipv4(0x0A000009)
OTHER_NODE = runtime_ipv4(0x01020304)
ALT_NODE = runtime_ipv4(0x05060708)
NODES_12 = f"{NODE1} {NODE2}"
NODES_123 = f"{NODES_12} {NODE3}"
PEER1 = f"http://{NODE1}:32380"
PEER2 = f"http://{NODE2}:32380"
PEER3 = f"http://{NODE3}:32380"
PEER9 = f"http://{NODE9}:32380"
CLIENT1 = f"http://{NODE1}:32379"
CLIENT2 = f"http://{NODE2}:32379"
CLUSTER_12 = f"etcd0={PEER1},etcd1={PEER2}"
CLUSTER_123 = f"{CLUSTER_12},etcd2={PEER3}"


def function(source: str, name: str) -> str:
    """与 test_agentos_command_parsing.py 相同：按 `name() {` 到行首 `}` 提取函数体。"""
    start = source.index(name + "() {")
    return source[start:source.index("\n}", start) + 2]


def etcd_fn(name: str) -> str:
    return function(ETCD_SOURCE, name)


def agentos_fn(name: str) -> str:
    return function(AGENTOS_SOURCE, name)


def run_script(
    body: str,
    args: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    merged = dict(os.environ)
    if env:
        merged.update(env)
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + body, "harness", *args],
        capture_output=True,
        text=True,
        check=False,
        env=merged,
    )


def fake_curl_env(tmp_path: Path) -> dict[str, str]:
    """把临时目录前置到 PATH，确保 command -v curl 成功（发现逻辑本身已被 stub）。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    curl.chmod(0o755)
    return {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}


ERROR_STUB = 'error() { echo "$*" >&2; exit 1; }\n'


# ---------------------------------------------------------------------------
# 1. _etcd_parse_up_args
# ---------------------------------------------------------------------------


def parse_up_args(args: tuple[str, ...]) -> subprocess.CompletedProcess:
    body = (
        ERROR_STUB
        + "_etcd_up_usage() { :; }\n"
        + "ETCD_INHERIT_NODE=''\n"
        + etcd_fn("_etcd_parse_up_args")
        + '\n_etcd_parse_up_args "$@"\nprintf "%s\\n" "${ETCD_INHERIT_NODE}"\n'
    )
    return run_script(body, args)


@pytest.mark.parametrize(
    "args",
    [
        ("--etcd-inherit-node", OTHER_NODE),
        (f"--etcd-inherit-node={OTHER_NODE}",),
    ],
)
def test_parse_up_args_accepts_both_forms(args):
    result = parse_up_args(args)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == OTHER_NODE


def test_parse_up_args_rejects_missing_value():
    result = parse_up_args(("--etcd-inherit-node",))
    assert result.returncode != 0
    assert "requires a value" in result.stderr
    assert result.stdout.strip() == ""


def test_parse_up_args_rejects_duplicate():
    result = parse_up_args(
        ("--etcd-inherit-node", OTHER_NODE, f"--etcd-inherit-node={ALT_NODE}")
    )
    assert result.returncode != 0
    assert "more than once" in result.stderr


def test_parse_up_args_rejects_unknown_option():
    result = parse_up_args(("--bogus",))
    assert result.returncode != 0
    assert "Unknown option" in result.stderr


# ---------------------------------------------------------------------------
# 2. _etcd_resolve_inherit_member
# ---------------------------------------------------------------------------


def resolve_inherit_member(target: str, nodes: str = NODES_123) -> subprocess.CompletedProcess:
    body = (
        ERROR_STUB
        + f'_yr_cfg() {{ [ "$1" = etcd-nodes ] && echo "{nodes}" || true; }}\n'
        + etcd_fn("_etcd_resolve_inherit_member")
        + f'\n_etcd_resolve_inherit_member "{target}"\n'
    )
    return run_script(body)


def test_resolve_inherit_member_maps_second_node_to_etcd1():
    result = resolve_inherit_member(NODE2)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "etcd1"


def test_resolve_inherit_member_maps_first_node_to_etcd0():
    result = resolve_inherit_member(NODE1)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "etcd0"


def test_resolve_inherit_member_rejects_unknown_ip():
    result = resolve_inherit_member(NODE9)
    assert result.returncode != 0
    assert "not in etcd_nodes" in result.stderr
    assert NODES_123 in result.stderr


def test_resolve_inherit_member_single_wildcard_node():
    result = resolve_inherit_member("127.0.0.1", nodes="127.0.0.1")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "etcd0"


# ---------------------------------------------------------------------------
# 3. _etcd_members_summary
# ---------------------------------------------------------------------------


def write_members(tmp_path: Path, members: list[dict]) -> Path:
    path = tmp_path / "members.json"
    path.write_text(json.dumps({"members": members}), encoding="utf-8")
    return path


def write_members_peer_array(tmp_path: Path, members: list[dict]) -> Path:
    """peer 端口的 /members 返回 v2 裸数组（无 clientURLs）。"""
    path = tmp_path / "members-peer.json"
    path.write_text(json.dumps(members), encoding="utf-8")
    return path


def members_summary(
    path: Path,
    self_name: str = "etcd1",
    expected_peer: str = PEER2,
    nodes: str = NODES_123,
) -> subprocess.CompletedProcess:
    body = (
        "_yr_python() { echo python3; }\n"
        + etcd_fn("_etcd_members_summary")
        + f'\n_etcd_members_summary "{path}" "{self_name}" "{expected_peer}" "{nodes}"\n'
    )
    return run_script(body)


def summary_dict(stdout: str) -> dict[str, str]:
    summary = {}
    for line in stdout.splitlines():
        key, _, value = line.partition("=")
        summary[key] = value
    return summary


def test_members_summary_three_members_including_self(tmp_path):
    path = write_members(
        tmp_path,
        [
            {
                "name": "etcd0",
                "peerURLs": [PEER1],
                "clientURLs": [CLIENT1],
            },
            {
                "name": "etcd1",
                "peerURLs": [PEER2],
                "clientURLs": [CLIENT2],
            },
            {"name": "etcd2", "peerURLs": [PEER3], "clientURLs": []},
        ],
    )
    result = members_summary(path)
    assert result.returncode == 0, result.stderr
    summary = summary_dict(result.stdout)
    assert summary["initial_cluster"] == (
        CLUSTER_123
    )
    assert summary["member_count"] == "3"
    assert summary["self_present"] == "1"
    assert summary["self_peer_urls"] == PEER2
    assert summary["self_client_urls"] == CLIENT2
    assert summary["first_client_url"]
    assert summary["first_peer_url"]


def test_members_summary_self_absent(tmp_path):
    path = write_members(
        tmp_path,
        [
            {
                "name": "etcd0",
                "peerURLs": [PEER1],
                "clientURLs": [CLIENT1],
            },
        ],
    )
    result = members_summary(path, self_name="etcd9")
    assert result.returncode == 0, result.stderr
    summary = summary_dict(result.stdout)
    assert summary["self_present"] == "0"
    assert summary["self_peer_urls"] == ""
    assert summary["self_client_urls"] == ""


def test_members_summary_accepts_peer_v2_array(tmp_path):
    """真实 peer /members 是裸数组且不含 clientURLs，仍应能解析并判定成员已存在。"""
    path = write_members_peer_array(
        tmp_path,
        [
            {"id": 1, "name": "etcd0", "peerURLs": [PEER1]},
            {"id": 2, "name": "etcd1", "peerURLs": [PEER2]},
            {"id": 3, "name": "etcd2", "peerURLs": [PEER3]},
        ],
    )
    result = members_summary(path)
    assert result.returncode == 0, result.stderr
    summary = summary_dict(result.stdout)
    assert summary["member_count"] == "3"
    assert summary["self_present"] == "1"
    assert summary["self_peer_urls"] == PEER2
    assert summary["self_client_urls"] == ""
    assert summary["first_peer_url"] == PEER1
    assert summary["first_client_url"] == ""


def test_members_summary_maps_unnamed_added_member_to_self(tmp_path):
    """member add 之后、新成员启动之前，成员表中该成员 name 为空，需按 peerURL 识别本机。"""
    path = write_members_peer_array(
        tmp_path,
        [
            {"id": 1, "name": "etcd0", "peerURLs": [PEER1]},
            {"id": 2, "name": "", "peerURLs": [PEER2]},
        ],
    )
    result = members_summary(path)
    assert result.returncode == 0, result.stderr
    summary = summary_dict(result.stdout)
    assert summary["initial_cluster"] == (
        CLUSTER_12
    )
    assert summary["self_present"] == "1"
    assert summary["self_peer_urls"] == PEER2


def test_members_summary_tolerates_other_unnamed_added_member(tmp_path):
    """并发扩容：其他新成员刚 add、name 也为空时，按 etcd_nodes 下标回填名字。"""
    path = write_members_peer_array(
        tmp_path,
        [
            {"id": 1, "name": "etcd0", "peerURLs": [PEER1]},
            {"id": 2, "name": "", "peerURLs": [PEER2]},
            {"id": 3, "name": "", "peerURLs": [PEER3]},
        ],
    )
    result = members_summary(path)
    assert result.returncode == 0, result.stderr
    summary = summary_dict(result.stdout)
    assert summary["initial_cluster"] == (
        CLUSTER_123
    )
    assert summary["member_count"] == "3"
    assert summary["self_present"] == "1"


@pytest.mark.parametrize(
    "member",
    [
        {"name": "", "peerURLs": [PEER9], "clientURLs": []},
        {"name": "etcd0", "peerURLs": [], "clientURLs": []},
    ],
)
def test_members_summary_rejects_invalid_member(tmp_path, member):
    path = write_members(tmp_path, [member])
    result = members_summary(path, self_name="etcd0")
    assert result.returncode != 0
    assert "invalid etcd member" in result.stderr


# ---------------------------------------------------------------------------
# 3b. _etcd_cluster_version_decided
# ---------------------------------------------------------------------------


def cluster_version_decided(body_text: str, curl_ok: bool = True) -> subprocess.CompletedProcess:
    stub = (
        'curl() { [ "${STUB_CURL_OK:-1}" = "1" ] || return 7; printf \'%s\\n\' "${STUB_BODY:-}"; }\n'
        "sleep() { :; }\n"
    )
    script = (
        ERROR_STUB
        + "_etcd_peer_scheme() { echo http; }\n"
        + "_ETCD_CTL_ARGS=()\n"
        + etcd_fn("_etcd_cluster_version_decided")
        + "\n"
        + stub
        + f"\n_etcd_cluster_version_decided {NODE1}\n"
    )
    return run_script(
        script,
        env={"STUB_BODY": body_text, "STUB_CURL_OK": "1" if curl_ok else "0"},
    )


def test_cluster_version_decided_true():
    result = cluster_version_decided('{"etcdserver":"3.5.21","etcdcluster":"3.5.0"}')
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "body",
    [
        '{"etcdserver":"3.5.21","etcdcluster":"not_decided"}',
        '{"etcdserver":"3.5.21"}',
    ],
)
def test_cluster_version_decided_false_for_fresh_bootstrap(body):
    # 全新 bootstrap 未凑齐 quorum：不能按 existing 加入。
    result = cluster_version_decided(body)
    assert result.returncode == 1, result.stderr


def test_cluster_version_decided_unknown_when_unreachable():
    result = cluster_version_decided("", curl_ok=False)
    assert result.returncode == 2, result.stderr


# ---------------------------------------------------------------------------
# 4. _etcd_member_action
# ---------------------------------------------------------------------------


def member_action(expected_peer, self_present, self_peer_urls, self_client_urls, self_name="etcd1"):
    body = (
        ERROR_STUB
        + etcd_fn("_etcd_member_action")
        + f'\n_etcd_member_action "{expected_peer}" "{self_present}" '
        f'"{self_peer_urls}" "{self_client_urls}" "{self_name}"\n'
    )
    return run_script(body)


def test_member_action_add_when_absent():
    result = member_action(PEER2, "0", "", "", "etcd1")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "add"


def test_member_action_reuse_when_peer_matches_and_client_urls_empty():
    result = member_action(
        PEER2, "1", PEER2, "", "etcd1"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "reuse"


def test_member_action_rejects_changed_peer_url():
    result = member_action(
        PEER2, "1", PEER9, "", "etcd1"
    )
    assert result.returncode != 0
    assert "order changed" in result.stderr


def test_member_action_rejects_member_with_client_urls():
    result = member_action(
        PEER2,
        "1",
        PEER2,
        CLIENT2,
        "etcd1",
    )
    assert result.returncode != 0
    assert "data is empty" in result.stderr


# ---------------------------------------------------------------------------
# 5/6. _etcd_check_cluster_ids / _etcd_no_cluster_action / _etcd_client_endpoint_from_peer
# ---------------------------------------------------------------------------


def check_cluster_ids(ids: tuple[str, ...]) -> subprocess.CompletedProcess:
    body = ERROR_STUB + etcd_fn("_etcd_check_cluster_ids") + '\n_etcd_check_cluster_ids "$@"\n'
    return run_script(body, ids)


def test_check_cluster_ids_single_value():
    result = check_cluster_ids(("abcdef",))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "abcdef"


def test_check_cluster_ids_deduplicates_same_value():
    result = check_cluster_ids(("abcdef", "abcdef"))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "abcdef"


def test_check_cluster_ids_rejects_two_clusters():
    result = check_cluster_ids(("aaaa", "bbbb"))
    assert result.returncode != 0
    assert "aaaa" in result.stderr
    assert "bbbb" in result.stderr


@pytest.mark.parametrize(("flag", "expected"), [("1", "new"), ("0", "wait")])
def test_no_cluster_action(flag, expected):
    body = etcd_fn("_etcd_no_cluster_action") + f'\n_etcd_no_cluster_action "{flag}"\n'
    result = run_script(body)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.parametrize(
    ("peer_url", "expected"),
    [
        (PEER1, CLIENT1),
        ("https://h:32380", "https://h:32379"),
    ],
)
def test_client_endpoint_from_peer(peer_url, expected):
    body = (
        "YR_ETCD_CLIENT_PORT=32379\n"
        + etcd_fn("_etcd_client_endpoint_from_peer")
        + f'\n_etcd_client_endpoint_from_peer "{peer_url}"\n'
    )
    result = run_script(body)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


# ---------------------------------------------------------------------------
# 7. _etcd_discover_cluster
# ---------------------------------------------------------------------------


def discover_cluster(tmp_path: Path, peer_ids: dict[str, str]) -> tuple[subprocess.CompletedProcess, list[str]]:
    calls = tmp_path / "calls.txt"
    bodies = {}
    cases = []
    for ip, cid in peer_ids.items():
        body_file = tmp_path / f"members-{ip}.json"
        body_file.write_text('{"members": []}', encoding="utf-8")
        bodies[ip] = str(body_file)
        cases.append(f'{ip}) printf "{cid}\\n%s\\n" "{body_file}" ;;')
    body = (
        ERROR_STUB
        + f'_yr_cfg() {{ case "$1" in etcd-advertise-ip) echo {NODE1} ;; '
        f'etcd-nodes) echo "{NODES_123}" ;; esac; }}\n'
        + '_etcd_concrete_address() { echo "$1"; }\n'
        + '_etcd_fetch_peer_members() { printf "%s\\n" "$1" >> "${UT_CALLS}"; '
        'case "$1" in ' + " ".join(cases) + " esac; }\n"
        + etcd_fn("_etcd_check_cluster_ids")
        + "\n"
        + etcd_fn("_etcd_discover_cluster")
        + """
tmp=$(mktemp -d)
rc=0
if _etcd_discover_cluster "${tmp}"; then rc=0; else rc=$?; fi
printf 'rc=%s\\n' "${rc}"
printf 'cid=%s\\n' "${ETCD_DISCOVERED_CLUSTER_ID:-}"
printf 'file=%s\\n' "${ETCD_DISCOVERED_MEMBERS_FILE:-}"
rm -rf "${tmp}"
"""
    )
    result = run_script(body, env={"UT_CALLS": str(calls)})
    probed = calls.read_text(encoding="utf-8").split() if calls.exists() else []
    return result, probed


def test_discover_cluster_skips_self_and_sets_members_file(tmp_path):
    result, probed = discover_cluster(
        tmp_path, {NODE2: "cid-abc", NODE3: "cid-abc"}
    )
    assert result.returncode == 0, result.stderr
    assert probed == [NODE2, NODE3]
    assert NODE1 not in probed
    assert "cid=cid-abc" in result.stdout
    assert f"file={tmp_path}/members-{NODE2}.json" in result.stdout


def test_discover_cluster_rejects_different_cluster_ids(tmp_path):
    result, _ = discover_cluster(
        tmp_path, {NODE2: "cid-aaa", NODE3: "cid-bbb"}
    )
    assert result.returncode == 0
    assert "rc=2" in result.stdout
    assert "different clusters" in result.stderr
    assert "cid=" in result.stdout


# ---------------------------------------------------------------------------
# 8. _etcd_prepare_startup
# ---------------------------------------------------------------------------


def run_prepare_startup(
    tmp_path: Path,
    *,
    inherit_node: str,
    self_name: str,
    with_member_data: bool = False,
) -> tuple[subprocess.CompletedProcess, Path, Path]:
    data_dir = tmp_path / "etcd-data"
    data_dir.mkdir()
    if with_member_data:
        (data_dir / "member").mkdir()
    discover_marker = tmp_path / "discover-called"
    resolve_marker = tmp_path / "resolve-called"
    body = (
        ERROR_STUB
        + "info() { :; }\n"
        + "warning() { :; }\n"
        + f"""_yr_cfg() {{
    case "$1" in
        etcd-name) echo "{self_name}" ;;
        etcd-advertise-ip) echo {NODE1} ;;
        etcd-nodes) echo "{NODES_12}" ;;
    esac
}}
_etcd_concrete_address() {{ echo "$1"; }}
_etcd_peer_scheme() {{ echo http; }}
_etcd_resolve_inherit_member() {{ : > "{resolve_marker}"; echo etcd0; }}
_etcd_discover_cluster() {{ : > "{discover_marker}"; return 1; }}
ETCD_INHERIT_NODE="${{UT_INHERIT}}"
ETCD_STARTUP_STATE_OVERRIDE=""
AGENT_RUNTIME_ETCD_DATA_DIR="{data_dir}"
ETCD_INHERIT_WAIT_SECONDS=0
ETCD_JOIN_WAIT_SECONDS=0
ETCD_JOIN_RETRY_SECONDS=1
"""
        + etcd_fn("_etcd_no_cluster_action")
        + "\n"
        + etcd_fn("_etcd_prepare_startup")
        + """
_etcd_prepare_startup
printf 'state=%s\\n' "${ETCD_STARTUP_STATE_OVERRIDE}"
"""
    )
    result = run_script(body, env={**fake_curl_env(tmp_path), "UT_INHERIT": inherit_node})
    return result, discover_marker, resolve_marker


def test_prepare_startup_inherit_node_bootstraps_new_without_cluster(tmp_path):
    result, discover_marker, _ = run_prepare_startup(
        tmp_path, inherit_node=NODE1, self_name="etcd0"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "state=new"
    assert discover_marker.exists()


def test_prepare_startup_non_inherit_node_must_wait(tmp_path):
    result, discover_marker, _ = run_prepare_startup(
        tmp_path, inherit_node=NODE1, self_name="etcd1"
    )
    assert result.returncode != 0
    assert "start the inherit node" in result.stderr
    assert "new" not in result.stdout
    assert "state=" not in result.stdout
    assert discover_marker.exists()


def test_prepare_startup_existing_data_skips_discovery(tmp_path):
    result, discover_marker, _ = run_prepare_startup(
        tmp_path, inherit_node=NODE1, self_name="etcd0", with_member_data=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "state="
    assert not discover_marker.exists()


def test_prepare_startup_without_inherit_node_is_noop(tmp_path):
    result, discover_marker, resolve_marker = run_prepare_startup(
        tmp_path, inherit_node="", self_name="etcd0"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "state="
    assert not discover_marker.exists()
    assert not resolve_marker.exists()


# ---------------------------------------------------------------------------
# 9. _yr_generate_etcd_unit（override 分支）
# ---------------------------------------------------------------------------


def generate_etcd_unit(tmp_path: Path, *, state_override: str, cluster_override: str = "") -> str:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    unit = tmp_path / "agentos-etcd.service"
    body = (
        ERROR_STUB
        + "info() { :; }\n"
        + "warning() { :; }\n"
        + """_yr_etcd_bin_path() { echo /usr/bin/etcd; }
_etcd_concrete_address() { echo "$1"; }
"""
        + f"""_yr_cfg() {{
    case "$1" in
        etcd-name) echo etcd1 ;;
        initial-cluster) echo "{CLUSTER_12}" ;;
        etcd-advertise-ip) echo {NODE2} ;;
        single-node) echo 0 ;;
        etcd-nodes) echo "{NODES_12}" ;;
    esac
}}
"""
        + """
AGENT_RUNTIME_ETCD_DATA_DIR="${UT_DATA}"
AGENT_RUNTIME_ETCD_UNIT="${UT_UNIT}"
AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE="${UT_SCHEME}"
AGENT_RUNTIME_ETCD_SVC=agentos-etcd
YR_ETCD_CLIENT_PORT=32379
ETCD_TLS_ENABLED=0
ETCD_STARTUP_STATE_OVERRIDE="${UT_STATE}"
ETCD_STARTUP_INITIAL_CLUSTER_OVERRIDE="${UT_CLUSTER}"
"""
        + etcd_fn("_yr_generate_etcd_unit")
        + "\n_yr_generate_etcd_unit\n"
    )
    result = run_script(
        body,
        env={
            "UT_DATA": str(data_dir),
            "UT_UNIT": str(unit),
            "UT_SCHEME": str(tmp_path / "scheme"),
            "UT_STATE": state_override,
            "UT_CLUSTER": cluster_override,
        },
    )
    assert result.returncode == 0, result.stderr
    return unit.read_text(encoding="utf-8")


def test_generate_etcd_unit_uses_existing_override(tmp_path):
    cluster = CLUSTER_12
    unit = generate_etcd_unit(tmp_path, state_override="existing", cluster_override=cluster)
    assert "--initial-cluster-state existing" in unit
    assert f"--initial-cluster {cluster}" in unit
    # 降权（84620f2）：etcd unit 以 agentos 用户运行
    assert "User=agentos" in unit


def test_generate_etcd_unit_uses_new_override(tmp_path):
    unit = generate_etcd_unit(tmp_path, state_override="new")
    assert "--initial-cluster-state new" in unit
    assert (
        f"--initial-cluster {CLUSTER_12}"
        in unit
    )
    # 降权（84620f2）：etcd unit 以 agentos 用户运行
    assert "User=agentos" in unit


# ---------------------------------------------------------------------------
# 10. agentos.sh 透传
# ---------------------------------------------------------------------------


def parse_main_args(args: tuple[str, ...]) -> subprocess.CompletedProcess:
    body = (
        "CMD=''\n"
        "EXTRA_ARGS=()\n"
        "ETCD_INHERIT_NODE=''\n"
        "BIND_IP=''\n"
        "print_help() { :; }\n"
        + ERROR_STUB
        + "_validate_bind_ip() { :; }\n"
        "_validate_check_bind_ip() { :; }\n"
        + agentos_fn("_take_command")
        + "\n"
        + agentos_fn("parse_args")
        + """
parse_args "$@"
printf '%s|%s\\n' "${CMD}" "${ETCD_INHERIT_NODE}"
"""
    )
    return run_script(body, args)


@pytest.mark.parametrize(
    "args",
    [
        ("--etcd-inherit-node", OTHER_NODE, "init"),
        ("init", f"--etcd-inherit-node={OTHER_NODE}"),
    ],
)
def test_agentos_parse_args_passes_inherit_node(args):
    result = parse_main_args(args)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"init|{OTHER_NODE}"


def test_agentos_parse_args_requires_inherit_node_value():
    result = parse_main_args(("init", "--etcd-inherit-node"))
    assert result.returncode != 0
    assert "requires a value" in result.stderr


def test_agentos_parse_args_rejects_duplicate_inherit_node():
    result = parse_main_args(
        ("--etcd-inherit-node", OTHER_NODE, f"--etcd-inherit-node={ALT_NODE}", "init")
    )
    assert result.returncode != 0
    assert "more than once" in result.stderr
    assert "--etcd-inherit-node <IP>" in result.stderr


def test_agentos_parse_args_rejects_inherit_node_typo():
    result = parse_main_args(("init", "--etcd-inherit-nod", OTHER_NODE))
    assert result.returncode != 0
    assert "Unrecognized etcd inheritance option" in result.stderr
    assert "--etcd-inherit-node <IP>" in result.stderr


def deploy_init_harness(tmp_path: Path, inherit_node: str) -> list[str]:
    record = tmp_path / "record.txt"
    for name in ("etcd-fake.sh", "redis-fake.sh"):
        script = tmp_path / name
        script.write_text(
            '#!/bin/sh\nprintf "%s %s\\n" "$(basename "$0")" "$*" >> "${RECORD}"\n',
            encoding="utf-8",
        )
        script.chmod(0o755)
    body = (
        ERROR_STUB
        + "info() { :; }\n"
        + "success() { :; }\n"
        + "_prepare_node_config() { :; }\n"
        + "_prepare_security_certs() { :; }\n"
        + 'ETCD_SH="${UT_ETCD}"\n'
        + 'REDIS_SH="${UT_REDIS}"\n'
        + 'ETCD_INHERIT_NODE="${UT_INHERIT}"\n'
        + agentos_fn("deploy_init")
        + "\ndeploy_init\n"
    )
    result = run_script(
        body,
        env={
            "UT_ETCD": str(tmp_path / "etcd-fake.sh"),
            "UT_REDIS": str(tmp_path / "redis-fake.sh"),
            "UT_INHERIT": inherit_node,
            "RECORD": str(record),
        },
    )
    assert result.returncode == 0, result.stderr
    return record.read_text(encoding="utf-8").splitlines()


def test_deploy_init_forwards_inherit_node_to_etcd(tmp_path):
    lines = deploy_init_harness(tmp_path, OTHER_NODE)
    assert f"etcd-fake.sh up --etcd-inherit-node {OTHER_NODE}" in lines
    assert "redis-fake.sh up" in lines


def test_deploy_init_without_inherit_node_calls_plain_up(tmp_path):
    lines = deploy_init_harness(tmp_path, "")
    assert "etcd-fake.sh up" in lines
    assert all("--etcd-inherit-node" not in line for line in lines)
