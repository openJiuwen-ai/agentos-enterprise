# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Jiuwenswarm Gateway placement and status across master and worker nodes."""
import ipaddress
import os
from pathlib import Path
import subprocess
import sys

import pytest


DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
TEST_NETWORK = ipaddress.IPv4Network((0xC0000200, 24))
MASTER = str(TEST_NETWORK[10])
WORKER = str(TEST_NETWORK[11])
STANDBY = str(TEST_NETWORK[12])
VIP = str(TEST_NETWORK[100])


@pytest.fixture
def run_hook(tmp_path):
    (tmp_path / "scripts").symlink_to(DEPLOY / "scripts")
    swarm = tmp_path / "jiuwenswarm"
    swarm.mkdir()
    (swarm / "deploy.sh").write_text('echo "deploy:$1:$SWARM_NODE_ROLE:$BIND_IP"\n')
    (tmp_path / "jiuwenswarm-gateway.service").touch()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"cluster:\n  etcd_nodes: [{MASTER}]\n  master_nodes: [{MASTER}]\n"
        f"  cluster_nodes: [{MASTER}, {WORKER}]\n  ingress_virtual_ip: {VIP}\n"
    )
    python = tmp_path / "business-python"
    python.write_text('''#!/bin/sh
case "$1" in
    */scripts/config.py) exec "$TEST_PYTHON" "$@" ;;
    */agent-runtime/*) echo "$2:$SWARM_NODE_ROLE" ;;
esac
''')
    python.chmod(0o755)
    preflight = tmp_path / "vip-check"
    preflight.write_text('#!/bin/sh\ntouch "$HOME/checked-vip"\nexit "$VIP_RC"\n')
    preflight.chmod(0o755)

    def run(action, node=WORKER, vip_rc=1, state="active"):
        env = dict(os.environ, HOME=str(tmp_path), SCRIPT_DIR=str(tmp_path), TEST_PYTHON=sys.executable,
                   MODULE=str(DEPLOY / "jiuwenswarm/module.sh"), ADX_BUSINESS_PYTHON=str(python),
                   ADX_CLUSTER_CONFIG=str(config), ADX_CONFIG_DIR=str(tmp_path), BIND_IP=node,
                   VIP_RC=str(vip_rc), STATE=state, ACTION=action)
        return subprocess.run(["bash", "-c", '''
set -eu
source "$MODULE"
JIUWENSWARM_SERVICE_PREFLIGHT="$HOME/vip-check"
JIUWENSWARM_UNIT_DIR="$HOME"
jiuwenswarm_systemd_available() { return 0; }
jiuwenswarm_retire_web_service() { :; }
systemctl() {
    case "$1" in
        stop|daemon-reload) echo "$*" >> "$HOME/systemctl.log"; [ "$STATE" != "fail-$1" ] ;;
        *) [ "$1" = "is-$STATE" ] ;;
    esac
}
error() { echo "$*" >&2; exit 1; }
info() { echo "$*"; }
"jiuwenswarm_$ACTION"
'''], env=env, text=True, capture_output=True)

    return run


def test_worker_up_runs_readiness_checks_without_vip(run_hook, tmp_path):
    result = run_hook("up")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "configure:worker", "gateway-ready:worker", "ready:worker", f"deploy:up:worker:{WORKER}",
    ]
    assert not (tmp_path / "checked-vip").exists()


@pytest.mark.parametrize("vip_rc", [0, 1])
def test_master_up_still_requires_vip(run_hook, tmp_path, vip_rc):
    result = run_hook("up", MASTER, vip_rc)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "checked-vip").exists()
    assert (f"deploy:up:master:{MASTER}" in result.stdout) == (vip_rc == 0)
    assert ("gateway-ready" in result.stdout) == (vip_rc == 0)


@pytest.mark.parametrize("with_worker", [False, True])
def test_gateway_roles_follow_vip_switch(run_hook, tmp_path, with_worker):
    nodes = [MASTER, STANDBY] + ([WORKER] if with_worker else [])
    (tmp_path / "config.yaml").write_text(
        f"cluster:\n  etcd_nodes: [{MASTER}]\n  master_nodes: [{MASTER}, {STANDBY}]\n"
        f"  cluster_nodes: [{', '.join(nodes)}]\n  ingress_virtual_ip: {VIP}\n"
    )
    for active in (MASTER, STANDBY):
        for node in nodes:
            vip_rc = int(node != active)
            result = run_hook("up", node, vip_rc)
            assert result.returncode == 0, result.stderr
            expected = "master" if node == active else "worker"
            runs_gateway = with_worker or node == active
            if runs_gateway:
                assert f"configure:{expected}" in result.stdout
                assert f"deploy:up:{expected}:{node}" in result.stdout
            else:
                assert "deploy:up" not in result.stdout
            status = run_hook("status", node, vip_rc, state="failed")
            assert status.returncode == int(runs_gateway), status.stderr
            assert ("|failed|" if runs_gateway else "|n/a|") in status.stdout


def test_standby_clears_previous_worker_overrides(run_hook, tmp_path):
    (tmp_path / "config.yaml").write_text(
        f"cluster:\n  etcd_nodes: [{MASTER}]\n  master_nodes: [{MASTER}, {STANDBY}]\n"
        f"  cluster_nodes: [{MASTER}, {STANDBY}]\n  ingress_virtual_ip: {VIP}\n"
    )
    dropin = tmp_path / "jiuwenswarm-gateway.service.d/zz-agentos.conf"
    dropin.parent.mkdir()
    retained = '[Service]\nEnvironment="AGENT_GATEWAY_WEB_TLS_CERT_FILE=/cert"\n'
    stale = (retained + 'ExecStartPre=\nEnvironment="AGENTOS_WORKSPACE_AFFINITY=true"\n'
             f'Environment="AGENTOS_NODE_IP={STANDBY}"\nEnvironment="AGENTOS_WORKSPACE_API_TLS_KEY=/key"\n')
    dropin.write_text(stale)
    assert run_hook("up", STANDBY, state="fail-stop").returncode != 0
    assert dropin.read_text() == stale
    assert run_hook("up", STANDBY, state="fail-daemon-reload").returncode != 0
    for _ in range(2):
        result = run_hook("up", STANDBY)
        assert result.returncode == 0, result.stderr
        assert "deploy:up" not in result.stdout
        assert dropin.read_text() == retained
    calls = (tmp_path / "systemctl.log").read_text().splitlines()
    assert "stop jiuwenswarm-gateway.service" in calls
    assert calls.count("daemon-reload") >= 2


def test_invalid_topology_does_not_start_worker(run_hook, tmp_path):
    (tmp_path / "config.yaml").write_text("cluster: {}\n")
    result = run_hook("up")
    assert result.returncode != 0
    assert "deploy:up" not in result.stdout


@pytest.mark.parametrize(("node", "state", "status", "rc"), [
    (WORKER, "active", "running", 0), (WORKER, "failed", "failed", 1),
    (WORKER, "inactive", "stopped", 0), (MASTER, "failed", "n/a", 0),
])
def test_gateway_status(run_hook, node, state, status, rc):
    result = run_hook("status", node, state=state)
    assert result.returncode == rc, result.stderr
    assert f"jiuwenswarm|jiuwenswarm-gateway|{status}|" in result.stdout


@pytest.mark.parametrize("backend", ["systemd", "nohup"])
def test_worker_down_stops_local_gateway(run_hook, tmp_path, backend):
    (tmp_path / "jiuwenswarm/deploy.sh").write_text(f'''
source "${{MODULE%/*}}/agentos_handler.sh"
gateway_has_systemd() {{ [ "{backend}" = systemd ]; }}
gateway_stop_systemd() {{ echo "systemd:$1"; }}
gateway_stop_nohup() {{ echo "nohup:$1"; }}
info() {{ :; }}
success() {{ :; }}
[ "$1" = down ] && gateway_undeploy_process
''')
    result = run_hook("down")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"{backend}:{WORKER}"
