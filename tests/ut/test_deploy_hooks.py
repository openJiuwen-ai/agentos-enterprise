"""Exercise the real hook dispatcher with failures inside sourced functions."""
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / 'deploy/agentos.sh').read_text()


def function(name):
    start = SOURCE.index(name + '() {')
    return SOURCE[start:SOURCE.index('\n}', start) + 2]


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


def test_certificate_consumers_include_registry_and_gateway_instances():
    body = function('_security_cert_consumers_running')
    assert 'agent-registry' in body
    # Gateway/Web unit names carry an optional instance suffix, so the guard
    # probes every active jiuwenswarm-* unit instead of fixed service names.
    assert 'jiuwenswarm-*' in body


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


def test_registry_tls_switch_is_exported_from_business_env(tmp_path):
    env_file = tmp_path / '.env.custom'
    env_file.write_text('A2X_REGISTRY_TLS_ENABLED="1"\n', encoding='utf-8')
    script = f'''set -euo pipefail
SCRIPT_DIR={tmp_path.as_posix()}
HOME={tmp_path.as_posix()}
ADX_BUSINESS_ENV_FILE={env_file.as_posix()}
''' + function('_agentos_business_env_value') + '\n' + function('_agentos_export_registry_tls_switch') + '''
_agentos_export_registry_tls_switch
printf 'PARENT=%s\\n' "$A2X_REGISTRY_TLS_ENABLED"
bash -c 'printf "CHILD=%s\\n" "$A2X_REGISTRY_TLS_ENABLED"'
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'PARENT=1' in result.stdout
    assert 'CHILD=1' in result.stdout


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
