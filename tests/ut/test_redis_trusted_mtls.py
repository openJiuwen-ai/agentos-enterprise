# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Passwordless Redis keeps mTLS client identity and certificate reloads."""

from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[2]


def test_passwordless_mtls_cli_and_restart(tmp_path):
    script = (ROOT / "deploy/redis.sh").read_text().rsplit('main "$@"', 1)[0]
    script += r'''
AGENT_RUNTIME_CONFIG_PY="$PWD/config.py"
AGENT_RUNTIME_REDIS_ETC_DIR="$PWD"
AGENT_RUNTIME_REDIS_CONF="$PWD/redis.conf"
AGENT_RUNTIME_REDIS_UNIT="$PWD/redis.service"
AGENT_RUNTIME_REDIS_DATA_DIR="$PWD/data"
AGENT_RUNTIME_REDIS_LEGACY_DATA_DIR="$PWD/legacy"
touch "$AGENT_RUNTIME_CONFIG_PY" "$PWD/redis-cli"
chmod +x "$PWD/redis-cli"
printf 'fixture CA\n' > "$PWD/ca.crt"
printf 'fixture certificate\n' > "$PWD/server.crt"
printf 'fixture key\n' > "$PWD/server.key"
_yr_has_systemd() { return 0; }
_yr_cfg() { return 0; }
_redis_bin_path() { printf '%s/redis-server\n' "$PWD"; }
_redis_stage_tls_material() { return 0; }
_redis_ensure_bin_label() { return 0; }
_redis_bind_ip() { REDIS_BIND_IP=master.test; REDIS_BIND_ADDRS=master.test; }
_redis_tls_material() {
    REDIS_TLS_ENABLED=1
    REDIS_TLS_CA="$PWD/ca.crt"
    REDIS_TLS_CERT="$PWD/server.crt"
    REDIS_TLS_KEY="$PWD/server.key"
    REDIS_CLIENT_TLS_CERT=/run/agentos/certs/internal/server.crt
    REDIS_CLIENT_TLS_KEY=/run/agentos/certs/internal/server.key
}
systemctl() { printf '%s\n' "$*" >> "$PWD/systemctl.log"; }
timeout() {
    printf '%s\n' "$@" > "$PWD/cli-args"
    printf 'PONG\n'
}

redis_up
grep -Fxq 'disable agentos-redis' systemctl.log
! grep -q '^enable ' systemctl.log
grep -Fxq 'restart agentos-redis' systemctl.log
grep -Fxq 'tls-auth-clients yes' redis.conf
! grep -q '^requirepass' redis.conf
grep -Fxq -- '--cert' cli-args
grep -Fxq /run/agentos/certs/internal/server.crt cli-args
grep -Fxq -- '--key' cli-args
grep -Fxq /run/agentos/certs/internal/server.key cli-args
! grep -Fxq -- '-a' cli-args

# An unchanged deployment keeps Redis running; in-place certificate rotation reloads it.
: > systemctl.log
redis_up
grep -Fxq 'start agentos-redis' systemctl.log
! grep -q '^restart ' systemctl.log
printf 'rotated certificate\n' > server.crt
: > systemctl.log
redis_up
grep -Fxq 'restart agentos-redis' systemctl.log
'''
    path = tmp_path / "redis-test.sh"
    path.write_text(script)
    result = subprocess.run(["bash", str(path)], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
