#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare the local compatibility value for trusted AgentOS clients."""
import argparse
import os
from pathlib import Path


def provision(secrets_dir, redis_password_file):
    directory = Path(secrets_dir)
    directory.mkdir(parents=True, exist_ok=True)
    placeholder = directory / "agentos-client-placeholder"
    if placeholder.is_symlink():
        raise ValueError("client placeholder must not be a symlink")
    placeholder.write_text("agentos-noauth-placeholder-00001\n")
    placeholder.chmod(0o600)
    for name in ("agentos-tenant-key", "admin-key"):
        (directory / name).unlink(missing_ok=True)
    if not os.environ.get("ADX_REDIS_URL", "").strip():
        (directory / "redis-password").unlink(missing_ok=True)
        Path(redis_password_file).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--secrets-dir", required=True)
    parser.add_argument("--redis-password-file", default="/etc/agentos/redis-password")
    args = parser.parse_args()
    provision(args.secrets_dir, args.redis_password_file)
