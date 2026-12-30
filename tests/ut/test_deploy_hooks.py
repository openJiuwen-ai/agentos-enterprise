"""Exercise the real hook dispatcher with failures inside sourced functions."""
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / 'deploy/agentos.sh').read_text()
WS_SOURCE = (ROOT / 'deploy/workspace-storage/deploy.sh').read_text()


def function(name):
    start = SOURCE.index(name + '() {')
    return SOURCE[start:SOURCE.index('\n}', start) + 2]


def ws_function(name):
    start = WS_SOURCE.index(name + '() {')
    return WS_SOURCE[start:WS_SOURCE.index('\n}', start) + 2]


@pytest.mark.parametrize('hook', ['up', 'install', 'down', 'uninstall'])
@pytest.mark.parametrize('failure', ['false', 'false | cat'])
def test_hook_failure_is_reported_with_the_original_lifecycle_semantics(hook, failure):
    script = '''set -euo pipefail
EXTRA_ARGS=(--fixture)
HOOK_FAILED_MODULES=()
modules_for_hook() { echo 'first second'; }
info() { :; }
success() { echo "SUCCESS:$*"; }
error() { echo "ERROR:$*"; exit 1; }
error_noexit() { echo "ERROR:$*"; }
''' + function('run_hooks') + '\n' + function('_print_summary') + f'''
first_{hook}() {{ test "$1" = --fixture; {failure}; echo UNREACHABLE; }}
second_{hook}() {{ echo SECOND_OK; }}
run_hooks {hook}
echo AFTER_HOOKS
_print_summary {hook}
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode != 0
    assert 'UNREACHABLE' not in result.stdout
    assert f'SUCCESS:first {hook}' not in result.stdout
    assert f'first {hook} FAILED' in result.stdout
    if hook in ('down', 'uninstall'):
        assert 'SECOND_OK' in result.stdout
        assert 'AFTER_HOOKS' in result.stdout
        assert f'Full {hook} FAILED (modules: first)' in result.stdout
    else:
        assert 'SECOND_OK' not in result.stdout
        assert 'AFTER_HOOKS' not in result.stdout


def test_uninstall_summary_reports_data_cleanup_failure():
    script = '''set -euo pipefail
HOOK_FAILED_MODULES=()
CLEANUP_FAILED=1
success() { echo "SUCCESS:$*"; }
error() { echo "ERROR:$*"; exit 1; }
''' + function('_print_summary') + '\n_print_summary uninstall\n'
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode != 0
    assert 'Full uninstall FAILED (modules: data-cleanup)' in result.stdout


def test_uninstall_clean_stops_and_purges_etcd_redis_and_storage(tmp_path):
    calls = tmp_path / 'calls.log'
    etcd_sh = tmp_path / 'etcd.sh'
    etcd_sh.write_text(
        '#!/usr/bin/env bash\n'
        'echo "etcd $*" >> "${LOG_FILE}"\n',
        encoding='utf-8',
    )
    redis_sh = tmp_path / 'redis.sh'
    redis_sh.write_text(
        '#!/usr/bin/env bash\n'
        'echo "redis $*" >> "${LOG_FILE}"\n',
        encoding='utf-8',
    )
    afs_dir = tmp_path / 'afs'
    afs_dir.mkdir()
    afs_sh = afs_dir / 'afs_deploy.sh'
    afs_sh.write_text(
        '#!/usr/bin/env bash\n'
        'echo "afs $* force=${AFS_FORCE:-}" >> "${LOG_FILE}"\n',
        encoding='utf-8',
    )
    script = f'''set -euo pipefail
SCRIPT_DIR={tmp_path}
ETCD_SH={etcd_sh}
REDIS_SH={redis_sh}
AGENTOS_STORAGE_BACKEND=afs
LOG_FILE={calls}
export LOG_FILE
warning() {{ echo "WARN:$*" >&2; }}
systemctl() {{ return 1; }}
pgrep() {{ return 1; }}
''' + function('_cleanup_target_running') + '\n' + function('_uninstall_clean_data') + '\n_uninstall_clean_data\n'
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert calls.read_text(encoding='utf-8').splitlines() == [
        'etcd down',
        'etcd clean --yes',
        'redis down',
        'redis clean --yes',
        'afs clean force=yes',
    ]


def test_uninstall_clean_uses_workspace_storage_clean_for_autofs_nfs(tmp_path):
    calls = tmp_path / 'calls.log'
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    for name in ('etcd.sh', 'redis.sh'):
        (scripts / name).write_text(
            '#!/usr/bin/env bash\n'
            f'echo "{name} $*" >> "${{LOG_FILE}}"\n',
            encoding='utf-8',
        )
    ws_dir = scripts / 'workspace-storage'
    ws_dir.mkdir()
    (ws_dir / 'deploy.sh').write_text(
        '#!/usr/bin/env bash\n'
        'echo "workspace-storage $*" >> "${LOG_FILE}"\n',
        encoding='utf-8',
    )
    script = f'''set -euo pipefail
SCRIPT_DIR={scripts}
ETCD_SH={scripts / 'etcd.sh'}
REDIS_SH={scripts / 'redis.sh'}
AGENTOS_STORAGE_BACKEND=autofs-nfs
LOG_FILE={calls}
export LOG_FILE
warning() {{ echo "WARN:$*" >&2; }}
systemctl() {{ return 1; }}
pgrep() {{ return 1; }}
''' + function('_cleanup_target_running') + '\n' + function('_uninstall_clean_data') + '\n_uninstall_clean_data\n'
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'workspace-storage clean --yes' in calls.read_text(encoding='utf-8').splitlines()
    assert not any('afs ' in line for line in calls.read_text(encoding='utf-8').splitlines())


def test_uninstall_clean_option_and_noninteractive_guard():
    parse_body = function('parse_args')
    assert '--clean)' in parse_body and 'UNINSTALL_CLEAN=1' in parse_body
    assert '-y|--yes)' in parse_body and 'UNINSTALL_ASSUME_YES=1' in parse_body
    assert 'UNINSTALL_CLEAN' in function('deploy_uninstall')
    assert "--clean is only supported by 'uninstall'" in SOURCE
    assert "--yes requires 'uninstall --clean'" in SOURCE


def test_uninstall_clean_noninteractive_guard_rejects_before_any_change():
    """非交互未带 --yes 时守卫必须真实执行：退出码非零且不触发 uninstall hooks。"""
    script = '''set -euo pipefail
UNINSTALL_CLEAN=1
UNINSTALL_ASSUME_YES=0
AGENTOS_STORAGE_BACKEND=afs
warning() { echo "WARN:$*" >&2; }
info() { echo "INFO:$*"; }
error() { echo "ERROR:$*" >&2; exit 1; }
run_hooks() { echo "HOOK:$*"; }
''' + function('deploy_uninstall') + '\ndeploy_uninstall\n'
    result = subprocess.run(
        ['bash', '-c', script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert 'requires confirmation' in result.stderr
    assert 'HOOK:' not in result.stdout


def test_uninstall_clean_refuses_when_process_alive_after_unit_removed(tmp_path):
    """down 删除 unit 后 is-active 不可靠，仍存活的进程必须阻止数据删除。"""
    calls = tmp_path / 'calls.log'
    etcd_sh = tmp_path / 'etcd.sh'
    etcd_sh.write_text('#!/usr/bin/env bash\necho "etcd $*" >> "${LOG_FILE}"\n', encoding='utf-8')
    redis_sh = tmp_path / 'redis.sh'
    redis_sh.write_text('#!/usr/bin/env bash\necho "redis $*" >> "${LOG_FILE}"\n', encoding='utf-8')
    afs_dir = tmp_path / 'afs'
    afs_dir.mkdir()
    (afs_dir / 'afs_deploy.sh').write_text(
        '#!/usr/bin/env bash\necho "afs $* force=${AFS_FORCE:-}" >> "${LOG_FILE}"\n', encoding='utf-8'
    )
    script = f'''set -euo pipefail
SCRIPT_DIR={tmp_path}
ETCD_SH={etcd_sh}
REDIS_SH={redis_sh}
AGENTOS_STORAGE_BACKEND=afs
LOG_FILE={calls}
export LOG_FILE
warning() {{ echo "WARN:$*" >&2; }}
systemctl() {{ return 1; }}
pgrep() {{ return 0; }}
''' + function('_cleanup_target_running') + '\n' + function('_uninstall_clean_data') + '\n_uninstall_clean_data\n'
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode != 0
    lines = calls.read_text(encoding='utf-8').splitlines()
    assert 'etcd down' in lines and 'etcd clean --yes' not in lines
    assert 'redis down' in lines and 'redis clean --yes' not in lines
    assert 'agentos-etcd is still active; refusing to delete etcd data' in result.stderr
    assert 'agentos-redis is still active; refusing to delete redis data' in result.stderr


def test_workspace_clean_skips_when_disabled_and_requires_confirmation(tmp_path):
    root = tmp_path / 'users'
    workspace = root / 'alice'
    workspace.mkdir(parents=True)
    (workspace / 'file.txt').write_text('data', encoding='utf-8')
    cache = tmp_path / 'cache'

    def run(clean_setup: str, stdin_text: str | None = None):
        script = f'''set -euo pipefail
WORKSPACE_STORAGE_ROOT={root}
WORKSPACE_CACHE_FILE={cache}
WORKSPACE_STORAGE_FORCE=
info() {{ echo "INFO:$*"; }}
warning() {{ echo "WARN:$*"; }}
success() {{ echo "SUCCESS:$*"; }}
deploy_ws_uninstall() {{ echo "UNINSTALL"; }}
{clean_setup}
''' + ws_function('deploy_ws_clean') + '\ndeploy_ws_clean\n'
        return subprocess.run(
            ['bash', '-c', script],
            input=stdin_text,
            capture_output=True,
            text=True,
        )

    result = run('_ws_should_skip() { return 0; }\nASSUME_YES=0')
    assert result.returncode == 0, result.stderr
    assert 'UNINSTALL' not in result.stdout
    assert (workspace / 'file.txt').is_file(), "disabled 时 clean 不应删除数据"

    result = run('_ws_should_skip() { return 1; }\nASSUME_YES=0', stdin_text='no\n')
    assert result.returncode == 0, result.stderr
    assert 'UNINSTALL' not in result.stdout
    assert 'Clean aborted' in result.stdout
    assert (workspace / 'file.txt').is_file(), "未确认时 clean 不应删除数据"

    result = run('_ws_should_skip() { return 1; }\nASSUME_YES=1')
    assert result.returncode == 0, result.stderr
    assert 'UNINSTALL' in result.stdout
    assert root.is_dir() and list(root.iterdir()) == []
    assert '--yes' in WS_SOURCE and 'WORKSPACE_STORAGE_FORCE' in WS_SOURCE


def test_certificate_consumers_include_registry_and_gateway_instances():
    body = function('_security_cert_consumers_running')
    assert 'agent-registry' in body
    # Gateway/Web unit names carry an optional instance suffix, so the guard
    # probes every active jiuwenswarm-* unit instead of fixed service names.
    assert 'jiuwenswarm-*' in body


def test_certificate_prepare_units_discover_gateway_instances(tmp_path):
    (tmp_path / 'jiuwenswarm-gateway.service').write_text('', encoding='utf-8')
    (tmp_path / 'jiuwenswarm-gateway@team-a.service').write_text('', encoding='utf-8')
    (tmp_path / 'jiuwenswarm-gateway-team-b.service').write_text('', encoding='utf-8')
    body = function('_security_cert_prepare_units')
    script = f'''set -euo pipefail
{body}
_security_cert_prepare_units {tmp_path.as_posix()}
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    units = result.stdout.split()
    assert 'jiuwenswarm-gateway' in units
    assert 'jiuwenswarm-gateway@team-a' in units
    assert 'jiuwenswarm-gateway-team-b' in units
    assert units.count('jiuwenswarm-gateway') == 1


@pytest.mark.parametrize('source', ['python_bin_env', 'path'])
def test_certificate_prepare_unit_pins_python_interpreter(tmp_path, source):
    deployer_bin = tmp_path / 'deployer-bin'
    deployer_bin.mkdir()
    python311 = deployer_bin / 'python3.11'
    python311.write_text('#!/bin/bash\necho PY311\n', encoding='utf-8')
    python311.chmod(0o755)
    system_bin = tmp_path / 'system-bin'
    system_bin.mkdir()
    python39 = system_bin / 'python3'
    python39.write_text('#!/bin/bash\necho PY39 >&2\nexit 1\n', encoding='utf-8')
    python39.chmod(0o755)
    home = tmp_path / 'home'
    deploy = home / '.agentos' / 'deploy'
    deploy.mkdir(parents=True)
    (deploy / 'agentos.sh').write_text('', encoding='utf-8')
    unit_dir = tmp_path / 'systemd'
    unit_dir.mkdir()
    prepare_script = tmp_path / 'libexec' / 'agentos-certs-prepare.sh'
    install_path = (
        f'{deployer_bin}:{system_bin}:/usr/bin:/bin'
        if source == 'path'
        else f'{system_bin}:/usr/bin:/bin'
    )
    python_bin_line = f'PYTHON_BIN={python311}' if source == 'python_bin_env' else 'unset PYTHON_BIN'
    script = f'''set -euo pipefail
HOME={home}
PYTHON_VERSION=3.11
MODULES=(agent-runtime etcd)
BIND_IP=
AGENTOS_CERT_RUNTIME_DIR={tmp_path / 'run'}
error() {{ echo "ERROR:$*" >&2; exit 1; }}
warning() {{ echo "WARN:$*" >&2; }}
_security_config_path() {{ echo "{tmp_path / 'config.yaml'}"; }}
_security_certificate_path() {{ echo "/external/certs"; }}
_get_local_ips() {{ echo "127.0.0.1"; }}
_security_cert_prepare_units() {{ printf '%s\\n' agentos-etcd; }}
systemctl() {{ return 0; }}
{python_bin_line}
PATH={install_path}
''' + function('_security_cert_python_bin') + '\n' + function('_install_security_prepare_unit') + f'''
_install_security_prepare_unit "{unit_dir}" "{prepare_script}"
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    wrapper = prepare_script.read_text(encoding='utf-8')
    assert str(python311) in wrapper
    unit_file = unit_dir / 'agentos-certs-prepare.service'
    assert f'ExecStart={prepare_script}' in unit_file.read_text(encoding='utf-8')
    run = subprocess.run(
        [str(prepare_script)],
        env={'PATH': str(system_bin), 'HOME': str(home)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == 'PY311'
    assert 'PY39' not in run.stderr


def test_certificate_prepare_unit_weakly_depends_on_platform_materialize(tmp_path):
    deployer_bin = tmp_path / 'deployer-bin'
    deployer_bin.mkdir()
    python311 = deployer_bin / 'python3.11'
    python311.write_text('#!/bin/bash\necho PY311\n', encoding='utf-8')
    python311.chmod(0o755)
    home = tmp_path / 'home'
    deploy = home / '.agentos' / 'deploy'
    deploy.mkdir(parents=True)
    (deploy / 'agentos.sh').write_text('', encoding='utf-8')
    unit_dir = tmp_path / 'systemd'
    unit_dir.mkdir()
    prepare_script = tmp_path / 'libexec' / 'agentos-certs-prepare.sh'
    script = f'''set -euo pipefail
HOME={home}
PYTHON_VERSION=3.11
MODULES=(etcd redis)
BIND_IP=
AGENTOS_CERT_RUNTIME_DIR={tmp_path / 'run'}
error() {{ echo "ERROR:$*" >&2; exit 1; }}
warning() {{ echo "WARN:$*" >&2; }}
_security_config_path() {{ echo "{tmp_path / 'config.yaml'}"; }}
_security_certificate_path() {{ echo "/run/agentos/cert-source"; }}
_get_local_ips() {{ echo "127.0.0.1"; }}
_security_cert_prepare_units() {{ printf '%s\\n' agentos-etcd agentos-redis; }}
systemctl() {{ return 0; }}
PYTHON_BIN={python311}
PATH={deployer_bin}:/usr/bin:/bin
''' + function('_security_cert_python_bin') + '\n' + function('_install_security_prepare_unit') + f'''
_install_security_prepare_unit "{unit_dir}" "{prepare_script}"
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    unit = (unit_dir / 'agentos-certs-prepare.service').read_text(encoding='utf-8')
    assert 'Wants=platform-security-materialize.service' in unit
    assert 'After=platform-security-materialize.service' in unit
    assert 'Requires=platform-security-materialize.service' not in unit
    assert 'Before=agentos-etcd.service agentos-redis.service' in unit
    for consumer in ('agentos-etcd', 'agentos-redis'):
        dropin = (
            unit_dir / f'{consumer}.service.d' / '10-certs-prepare.conf'
        ).read_text(encoding='utf-8')
        assert 'Requires=agentos-certs-prepare.service' in dropin
        assert 'After=agentos-certs-prepare.service' in dropin


def _prepare_certs_script(tmp_path, with_unit, systemctl_rc=0):
    """Run _prepare_security_certs with the direct-prepare path stubbed.

    降权竞态修复的直接物化路径：消费单元 drop-in 的 Requires= 只在 unit 非
    active 时重跑物化，其 up-to-date 判定按 mode 精确相等，重跑会把 up 路径
    的组读授权（root:agentos 0750/0640）判成漂移抹回 root-only。修复要求
    直接 prepare 成功后 start certs-prepare unit 置 active(exited)。
    """
    unit_path = (tmp_path / 'agentos-certs-prepare.service').as_posix()
    if with_unit:
        (tmp_path / 'agentos-certs-prepare.service').write_text('', encoding='utf-8')
    body = function('_prepare_security_certs').replace(
        '/etc/systemd/system/agentos-certs-prepare.service', unit_path
    )
    return f'''set -euo pipefail
MODULES=(etcd)
BIND_IP=
CALL_LOG={(tmp_path / 'calls.log').as_posix()}
error() {{ echo "ERROR:$*" >&2; exit 1; }}
warning() {{ echo "WARN:$*" >&2; }}
info() {{ :; }}
_security_config_path() {{ echo "{(tmp_path / 'config.yaml').as_posix()}"; }}
_security_certificate_path() {{ echo "/external/certs"; }}
_agentos_export_registry_tls_switch() {{ return 0; }}
_remove_security_prepare_unit() {{ :; }}
_install_security_prepare_unit() {{ :; }}
_get_local_ips() {{ echo "127.0.0.1"; }}
_security_cert_helper() {{ echo "HELPER:$1" >> "$CALL_LOG"; return 0; }}
_security_export_material() {{ :; }}
_security_warn_etcd_tls_gaps() {{ :; }}
systemctl() {{ echo "SYSTEMCTL:$*" >> "$CALL_LOG"; return {systemctl_rc}; }}
{body}
_prepare_security_certs
'''


def test_certificate_prepare_starts_prepare_unit_after_direct_prepare(tmp_path):
    script = _prepare_certs_script(tmp_path, with_unit=True)
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / 'calls.log').read_text(encoding='utf-8').splitlines()
    start_call = 'SYSTEMCTL:start agentos-certs-prepare.service'
    assert start_call in calls
    # start 必须发生在直接物化成功之后：晚于物化才谈得上把 unit 置 active。
    assert calls.index('HELPER:prepare') < calls.index(start_call)


def test_certificate_prepare_fails_closed_when_unit_start_fails(tmp_path):
    script = _prepare_certs_script(tmp_path, with_unit=True, systemctl_rc=1)
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    # start 失败必须显式报错退出：静默继续会让 Requires 重物化的竞态窗口重新打开。
    assert result.returncode != 0
    assert 'Failed to start agentos-certs-prepare.service' in result.stderr
    calls = (tmp_path / 'calls.log').read_text(encoding='utf-8').splitlines()
    assert 'HELPER:prepare' in calls


def test_certificate_prepare_skips_unit_start_when_unit_file_missing(tmp_path):
    script = _prepare_certs_script(tmp_path, with_unit=False)
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / 'calls.log').read_text(encoding='utf-8').splitlines()
    # 物化照常完成，但 unit 文件不存在（未安装 systemd unit）时不得调用 start。
    assert 'HELPER:prepare' in calls
    assert not [line for line in calls if line.startswith('SYSTEMCTL:')]


@pytest.mark.parametrize('wait_rc', [1, 0])
def test_trimmed_up_waits_for_etcd_migration_before_business_hooks(tmp_path, wait_rc):
    etcd_sh = tmp_path / 'etcd.sh'
    etcd_sh.write_text(
        '#!/usr/bin/env bash\n'
        'if [ "$1" = wait-migration ]; then echo WAIT_MIGRATION; exit "${WAIT_RC:-0}"; fi\n'
        'exit 1\n',
        encoding='utf-8',
    )
    erofs_sh = tmp_path / 'erofs.sh'
    erofs_sh.write_text('#!/usr/bin/env bash\nexit 0\n', encoding='utf-8')
    script = f'''set -euo pipefail
MODULES=(agent-runtime)
BIND_IP=test-node
ETCD_SH={etcd_sh}
EROFS_SH={erofs_sh}
REDIS_SH={erofs_sh}
export WAIT_RC={wait_rc}
info() {{ :; }}
success() {{ :; }}
warning() {{ :; }}
error() {{ echo "ERROR:$*" >&2; exit 1; }}
ensure_agentos_user() {{ :; }}
_prepare_node_config() {{ BIND_IP=test-node; }}
_prepare_security_certs() {{ :; }}
ensure_etcd_ready() {{ echo ETCD_READY; }}
ensure_redis_ready() {{ echo REDIS_READY; }}
_reset_failed_cert_consumers() {{ :; }}
modules_include() {{ [ "$2" = agent-runtime ]; }}
modules_for_hook() {{ echo agent-runtime; }}
run_hooks() {{ echo "BUSINESS_HOOK:$*"; }}
_install_security_prepare_unit() {{ :; }}
_print_summary() {{ :; }}
''' + function('deploy_up') + '\ndeploy_up\n'
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert 'WAIT_MIGRATION' in result.stdout
    if wait_rc:
        assert result.returncode != 0
        assert 'BUSINESS_HOOK' not in result.stdout
        assert 'REDIS_READY' not in result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.index('WAIT_MIGRATION') < result.stdout.index('BUSINESS_HOOK:up')


def test_running_named_gateway_instance_blocks_certificate_cleanup():
    script = '''
systemctl() {
    if [ "$1" = is-active ]; then
        return 1
    fi
    if [ "$1" = list-units ]; then
        printf 'jiuwenswarm-gateway@team-a.service loaded active running Gateway\n'
        return 0
    fi
    return 1
}
''' + function('_security_cert_consumers_running') + '''
if _security_cert_consumers_running; then
    echo BLOCKED
else
    echo CLEANUP_ALLOWED
fi
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'BLOCKED' in result.stdout
    assert 'CLEANUP_ALLOWED' not in result.stdout


def test_no_running_certificate_consumers_allows_cleanup():
    script = '''
systemctl() { return 1; }
''' + function('_security_cert_consumers_running') + '''
if _security_cert_consumers_running; then
    echo BLOCKED
else
    echo CLEANUP_ALLOWED
fi
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'CLEANUP_ALLOWED' in result.stdout
    assert 'BLOCKED' not in result.stdout


def test_trimmed_deployment_keeps_workspace_storage_without_explicit_storage_switch(tmp_path):
    marker = tmp_path / 'agentos-workspace.service'
    marker.write_text('', encoding='utf-8')
    (tmp_path / 'workspace-storage').mkdir()
    (tmp_path / 'workspace-storage' / 'module.sh').write_text('', encoding='utf-8')
    body = function('_has_workspace_storage_residue').replace(
        '/etc/systemd/system/agentos-workspace.service', str(marker)
    )
    script = f'''set -euo pipefail
SCRIPT_DIR={tmp_path}
MODULES=(agent-runtime)
modules_include() {{ return 1; }}
{body}
unset AGENTOS_STORAGE_BACKEND
if _has_workspace_storage_residue; then echo RESIDUE; else echo KEEP; fi
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'KEEP'
    switched = script.replace('unset AGENTOS_STORAGE_BACKEND', 'AGENTOS_STORAGE_BACKEND=afs')
    result = subprocess.run(['bash', '-c', switched], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'RESIDUE'


def _registry_switch_script(tmp_path, env_value='', strict=''):
    env_file = tmp_path / '.env.custom'
    env_file.write_text(f'A2X_REGISTRY_TLS_ENABLED="{env_value}"\n', encoding='utf-8')
    return f'''set -euo pipefail
SCRIPT_DIR={tmp_path.as_posix()}
HOME={tmp_path.as_posix()}
ADX_BUSINESS_ENV_FILE={env_file.as_posix()}
error() {{ echo "ERROR:$*"; exit 1; }}
''' + function('_agentos_business_env_value') + '\n' + function('_agentos_export_registry_tls_switch') + f'''
_agentos_export_registry_tls_switch "{strict}"
printf 'PARENT=%s\\n' "$A2X_REGISTRY_TLS_ENABLED"
bash -c 'printf "CHILD=%s\\n" "$A2X_REGISTRY_TLS_ENABLED"'
'''


def _run_registry_switch(tmp_path, env_value='', strict='', process_env=None):
    environment = dict(os.environ)
    environment.pop('A2X_REGISTRY_TLS_ENABLED', None)
    if process_env is not None:
        environment['A2X_REGISTRY_TLS_ENABLED'] = process_env
    return subprocess.run(
        ['bash', '-c', _registry_switch_script(tmp_path, env_value, strict)],
        capture_output=True, text=True, env=environment,
    )


@pytest.mark.parametrize(('env_value', 'strict', 'expected'), [
    ('', '', '0'),
    ('', '/opt/agentos/deploy/external', '1'),
])
def test_registry_tls_switch_follows_strict_mode_when_unset(tmp_path, env_value, strict, expected):
    result = _run_registry_switch(tmp_path, env_value, strict)
    assert result.returncode == 0, result.stderr
    assert f'PARENT={expected}' in result.stdout
    assert f'CHILD={expected}' in result.stdout


@pytest.mark.parametrize('env_value', ['1', 'true', 'TRUE', 'yes', 'Yes', 'on', 'ON'])
def test_registry_tls_enable_aliases_are_canonicalized(tmp_path, env_value):
    result = _run_registry_switch(tmp_path, env_value)
    assert result.returncode == 0, result.stderr
    assert 'PARENT=1' in result.stdout
    assert 'CHILD=1' in result.stdout


@pytest.mark.parametrize('env_value', ['0', 'false', 'FALSE', 'no', 'No', 'off', 'OFF'])
def test_registry_tls_disable_aliases_are_canonicalized(tmp_path, env_value):
    result = _run_registry_switch(tmp_path, env_value)
    assert result.returncode == 0, result.stderr
    assert 'PARENT=0' in result.stdout
    assert 'CHILD=0' in result.stdout


@pytest.mark.parametrize('env_value', ['0', 'false', 'FALSE', 'no', 'No', 'off', 'OFF'])
def test_strict_mode_rejects_explicit_registry_tls_disable(tmp_path, env_value):
    result = _run_registry_switch(tmp_path, env_value, '/opt/agentos/deploy/external')
    assert result.returncode != 0
    assert 'cannot disable Registry TLS' in result.stdout


@pytest.mark.parametrize('env_value', ['auto', '2', 'maybe'])
def test_registry_tls_switch_rejects_invalid_values(tmp_path, env_value):
    result = _run_registry_switch(tmp_path, env_value)
    assert result.returncode != 0
    assert 'must be 0 or 1' in result.stdout


@pytest.mark.parametrize(('process_env', 'expected'), [(' ON ', '1'), (' off ', '0')])
def test_registry_tls_environment_value_is_trimmed(tmp_path, process_env, expected):
    result = _run_registry_switch(tmp_path, process_env=process_env)
    assert result.returncode == 0, result.stderr
    assert f'PARENT={expected}' in result.stdout


def test_registry_tls_switch_ignores_inherited_environment(tmp_path, monkeypatch):
    monkeypatch.setenv('A2X_REGISTRY_TLS_ENABLED', '1')
    result = _run_registry_switch(tmp_path)
    assert result.returncode == 0, result.stderr
    assert 'PARENT=0' in result.stdout


@pytest.mark.parametrize('hook', ['up', 'install', 'down', 'uninstall'])
def test_successful_hooks_run_in_order(hook):
    script = '''set -euo pipefail
EXTRA_ARGS=()
HOOK_FAILED_MODULES=()
modules_for_hook() { echo 'first second'; }
info() { :; }
success() { echo "SUCCESS:$*"; }
error() { exit 1; }
error_noexit() { exit 1; }
''' + function('run_hooks') + f'''
first_{hook}() {{ echo FIRST_OK; }}
second_{hook}() {{ echo SECOND_OK; }}
run_hooks {hook}
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.index('FIRST_OK') < result.stdout.index('SECOND_OK')


def test_restart_preflight_runs_before_global_restart_stop():
    body = function('deploy_restart')
    assert body.index('run_restart_preflight_hooks') < body.index('deploy_down')


def test_global_restart_does_not_stop_services_when_preflight_fails():
    script = '''set -euo pipefail
_prepare_node_config() { echo PREPARE_NODE; }
_prepare_security_certs() { echo PREPARE_CERTS; }
run_restart_preflight_hooks() { echo PREFLIGHT_FAILED; return 1; }
deploy_down() { echo DOWN; }
deploy_up() { echo UP; }
''' + function('deploy_restart') + '''
deploy_restart
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode != 0
    assert 'PREFLIGHT_FAILED' in result.stdout
    assert 'DOWN' not in result.stdout
    assert 'UP' not in result.stdout


def test_restart_preflight_runs_only_modules_that_define_it():
    script = '''set -euo pipefail
EXTRA_ARGS=()
modules_for_hook() { echo 'first second'; }
info() { echo "INFO:$*"; }
error() { echo "ERROR:$*"; exit 1; }
''' + function('run_restart_preflight_hooks') + '''
first_restart_preflight() { echo FIRST_PREFLIGHT; }
run_restart_preflight_hooks
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'FIRST_PREFLIGHT' in result.stdout
    assert 'second' not in result.stdout


def test_restart_preflight_failure_prevents_service_stop():
    script = '''set -euo pipefail
EXTRA_ARGS=()
modules_for_hook() { echo 'first second'; }
info() { :; }
error() { echo "ERROR:$*"; exit 1; }
''' + function('run_restart_preflight_hooks') + '''
first_restart_preflight() { return 1; }
second_restart_preflight() { echo SECOND_PREFLIGHT; }
run_restart_preflight_hooks
echo UNREACHABLE
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode != 0
    assert 'restart preflight FAILED' in result.stdout
    assert 'SECOND_PREFLIGHT' not in result.stdout
    assert 'UNREACHABLE' not in result.stdout
