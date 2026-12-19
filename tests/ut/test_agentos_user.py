# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check account preparation and workspace identity without touching host accounts."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
sys.path[:0] = [str(DEPLOY / "scripts"), str(DEPLOY / "workspace-storage")]
try:
    import agentos_user as accounts
    import workspace_store as storage
finally:
    del sys.path[:2]


@pytest.mark.parametrize("options, expected", [
    ({}, (2000, 2000)),
    ({"uid": "2400"}, (2400, 2400)),
    ({"uid": 2400, "gid": 2500}, (2400, 2500)),
])
def test_creation_ids(options, expected):
    assert accounts.creation_ids({"agentos_user": options}) == expected


@pytest.mark.parametrize("options", [
    {"gid": 2400}, {"uid": 0}, {"uid": -1}, {"uid": 2**32 - 1},
    {"uid": True}, {"uid": "bad"}, {"uid": 2400, "gid": 0}, {"uuid": 2400},
])
def test_invalid_creation_ids(options):
    with pytest.raises(ValueError):
        accounts.creation_ids({"agentos_user": options})


@pytest.mark.parametrize("group_gid", [2500, 2600, None])
def test_existing_account_checks_primary_group_without_config(monkeypatch, tmp_path, group_gid):
    monkeypatch.setattr(accounts.pwd, "getpwnam", Mock(return_value=SimpleNamespace(pw_gid=2500)))
    lookup = Mock(return_value=SimpleNamespace(gr_gid=group_gid))
    if group_gid is None:
        lookup.side_effect = KeyError
    monkeypatch.setattr(accounts.grp, "getgrnam", lookup)
    run = Mock()
    monkeypatch.setattr(accounts.subprocess, "run", run)
    config = tmp_path / "absent.yaml"
    if group_gid == 2600:
        with pytest.raises(ValueError, match="usermod -g agentos agentos"):
            accounts.prepare_user(config)
    else:
        accounts.prepare_user(config)
    lookup.assert_called_once_with("agentos")
    if group_gid is None:
        run.assert_called_once_with(["groupadd", "-g", "2500", "agentos"], check=True)
    else:
        run.assert_not_called()


def test_uid_conflict_precedes_group_lookup(monkeypatch, tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("agentos_user:\n  uid: 2400\n")
    monkeypatch.setattr(accounts.pwd, "getpwnam", Mock(side_effect=KeyError))
    monkeypatch.setattr(accounts.pwd, "getpwuid", Mock(return_value=SimpleNamespace(pw_name="other")))
    lookup = Mock()
    monkeypatch.setattr(accounts.grp, "getgrnam", lookup)
    with pytest.raises(ValueError, match="UID 2400 is already used by other"):
        accounts.prepare_user(config)
    lookup.assert_not_called()


@pytest.mark.parametrize("failure", [None, "groupadd", "useradd"])
def test_create_account(monkeypatch, tmp_path, failure):
    config = tmp_path / "config.yaml"
    config.write_text("agentos_user:\n  uid: 2400\n  gid: 2500\n")
    for module, name in [(accounts.pwd, "getpwnam"), (accounts.pwd, "getpwuid"),
                         (accounts.grp, "getgrnam")]:
        monkeypatch.setattr(module, name, Mock(side_effect=KeyError))
    calls = []

    def run(args, check):
        assert check
        calls.append(args)
        if args[0] == failure:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(accounts.subprocess, "run", run)
    if failure:
        with pytest.raises(subprocess.CalledProcessError):
            accounts.prepare_user(config)
    else:
        accounts.prepare_user(config)
    expected = [["groupadd", "-g", "2500", "agentos"],
                ["useradd", "-u", "2400", "-g", "agentos", "agentos"]]
    assert calls == (expected[:1] if failure == "groupadd" else expected)


def test_runtime_account_disappears(monkeypatch, tmp_path):
    lookup = Mock(side_effect=[SimpleNamespace(pw_uid=2400, pw_gid=2500), KeyError])
    monkeypatch.setattr(storage.pwd, "getpwnam", lookup)
    assert storage.resolve_default_ids("agentos") == (2400, 2500)
    store = storage.WorkspaceStore(None, node_ip="127.0.0.1", storage_root=str(tmp_path))
    with pytest.raises(storage.OwnerNodeUnavailableError, match="agentos"):
        store.local_ensure("alice")
    assert not (tmp_path / "alice").exists()
    assert storage.resolve_default_ids("custom", 3000, 3100) == (3000, 3100)


@pytest.mark.parametrize("existing_gid", [2500, 2600])
def test_existing_group(monkeypatch, tmp_path, existing_gid):
    config = tmp_path / "config.yaml"
    config.write_text("agentos_user:\n  uid: 2400\n  gid: 2500\n")
    monkeypatch.setattr(accounts.pwd, "getpwnam", Mock(side_effect=KeyError))
    monkeypatch.setattr(accounts.pwd, "getpwuid", Mock(side_effect=KeyError))
    monkeypatch.setattr(accounts.grp, "getgrnam", Mock(return_value=SimpleNamespace(gr_gid=existing_gid)))
    run = Mock()
    monkeypatch.setattr(accounts.subprocess, "run", run)
    if existing_gid == 2500:
        accounts.prepare_user(config)
        run.assert_called_once_with(["useradd", "-u", "2400", "-g", "agentos", "agentos"], check=True)
    else:
        with pytest.raises(ValueError, match="GID 2600"):
            accounts.prepare_user(config)
        run.assert_not_called()


@pytest.mark.parametrize("uid, gid", [(2400, 2500), (2400, None), (None, 2500)])
def test_request_identity_lookup(monkeypatch, tmp_path, uid, gid):
    lookup = Mock(side_effect=KeyError)
    monkeypatch.setattr(storage.pwd, "getpwnam", lookup)
    store = storage.WorkspaceStore(None, node_ip="127.0.0.1", storage_root=str(tmp_path))
    if uid is None or gid is None:
        with pytest.raises(storage.OwnerNodeUnavailableError, match="agentos"):
            store.local_ensure("alice", uid, gid)
        assert not (tmp_path / "alice").exists()
    else:
        chown = Mock()
        monkeypatch.setattr(storage.os, "chown", chown)
        store.local_ensure("alice", uid, gid)
        chown.assert_called_once_with(str(tmp_path / "alice"), uid, gid)
        lookup.assert_not_called()
