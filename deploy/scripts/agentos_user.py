# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Install-only creation of the host account used by workspaces."""
import grp
import pwd
import subprocess
import sys
from pathlib import Path

from config import load_full_config

DEFAULT_UID = 2000


def creation_ids(config):
    options = config.get("agentos_user", {})
    if not isinstance(options, dict) or options.keys() - {"uid", "gid"}:
        raise ValueError("agentos_user must contain only uid and optional gid")
    if "gid" in options and "uid" not in options:
        raise ValueError("agentos_user.gid requires uid")
    uid = options.get("uid", DEFAULT_UID)
    gid = options.get("gid", uid)
    for key, value in (("uid", uid), ("gid", gid)):
        # The bundled YAML reader also returns numeric scalars as strings.
        if not str(value).isascii() or not str(value).isdigit() or not 0 < int(value) < 2**32 - 1:
            raise ValueError(f"invalid agentos_user.{key}: expected a positive numeric ID")
    return int(uid), int(gid)


def prepare_user(config_path):
    try:
        user = pwd.getpwnam("agentos")
    except KeyError:
        user = None

    if user is not None:
        try:
            group = grp.getgrnam("agentos")
        except KeyError:
            subprocess.run(["groupadd", "-g", str(user.pw_gid), "agentos"], check=True)
            return
        if user.pw_gid != group.gr_gid:
            raise ValueError(
                f"agentos primary GID {user.pw_gid} differs from agentos group GID {group.gr_gid}; "
                "run usermod -g agentos agentos"
            )
        return

    uid, gid = creation_ids(load_full_config(config_path))
    # Detect UID collisions before creating a group so a corrected UID can be retried.
    try:
        owner = pwd.getpwuid(uid)
    except KeyError:
        pass
    else:
        raise ValueError(f"UID {uid} is already used by {owner.pw_name}")
    try:
        group = grp.getgrnam("agentos")
    except KeyError:
        subprocess.run(["groupadd", "-g", str(gid), "agentos"], check=True)
    else:
        if group.gr_gid != gid:
            raise ValueError(f"agentos group already has GID {group.gr_gid}, requested {gid}")
    subprocess.run(["useradd", "-u", str(uid), "-g", "agentos", "agentos"], check=True)


if __name__ == "__main__":
    path = Path(__file__).resolve().parents[1] / "config.yaml"
    try:
        prepare_user(path)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Cannot prepare agentos account using {path}: {exc}")
