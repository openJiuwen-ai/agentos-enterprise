#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# ============================================================
# 模块: agent-memory (共享 Agent Memory HTTP 服务，可选模块)
# 优先使用 systemd 托管；无 systemd 时回退到 nohup 后台进程。
# 钩子函数:
#   agent-memory_install / agent-memory_up / agent-memory_down /
#   agent-memory_uninstall / agent-memory_status / agent-memory_restart_preflight
# ============================================================

AGENT_MEMORY_BIND="${AGENT_MEMORY_BIND:-127.0.0.1}"
AGENT_MEMORY_PORT="${AGENT_MEMORY_PORT:-8137}"
# 默认严格认证模式（required）；禁止默认 dev 模式。
AGENT_MEMORY_AUTH_MODE="${AGENT_MEMORY_AUTH_MODE:-required}"
AGENT_MEMORY_INGRESS_GATED="${AGENT_MEMORY_INGRESS_GATED:-0}"
# JiuwenMemory http_server 为纯 HTTP（无原生 TLS），默认仅允许回环绑定（前接 TLS 反代）。
# 仅在非严格证书模式且受控私有网络测试时，方可显式设 AGENT_MEMORY_ALLOW_PLAIN_HTTP_BIND=1。
AGENT_MEMORY_ALLOW_PLAIN_HTTP_BIND="${AGENT_MEMORY_ALLOW_PLAIN_HTTP_BIND:-0}"

AGENT_MEMORY_CONFIG_DIR="${AGENT_MEMORY_CONFIG_DIR:-/etc/agentos/agent-memory}"
AGENT_MEMORY_CONFIG_FILE="${AGENT_MEMORY_CONFIG_FILE:-${AGENT_MEMORY_CONFIG_DIR}/config.yaml}"
AGENT_MEMORY_ENV_FILE="${AGENT_MEMORY_ENV_FILE:-${AGENT_MEMORY_CONFIG_DIR}/env}"
AGENT_MEMORY_DATA_DIR="${AGENT_MEMORY_DATA_DIR:-/var/lib/agentos/agent-memory}"
AGENT_MEMORY_RUN_DIR="${AGENT_MEMORY_RUN_DIR:-/var/run/agentos}"
AGENT_MEMORY_LOG_DIR="${AGENT_MEMORY_LOG_DIR:-/var/log/agentos}"
AGENT_MEMORY_PID_FILE="${AGENT_MEMORY_PID_FILE:-${AGENT_MEMORY_RUN_DIR}/agent-memory.pid}"
AGENT_MEMORY_LOG="${AGENT_MEMORY_LOG:-${AGENT_MEMORY_LOG_DIR}/agent-memory.log}"

AGENT_MEMORY_HEALTH_RETRIES="${AGENT_MEMORY_HEALTH_RETRIES:-15}"
AGENT_MEMORY_STOP_RETRIES="${AGENT_MEMORY_STOP_RETRIES:-10}"

AGENT_MEMORY_SVC="agent-memory"
AGENT_MEMORY_SYSTEMD_DIR="${AGENT_MEMORY_SYSTEMD_DIR:-/etc/systemd/system}"
AGENT_MEMORY_UNIT="${AGENT_MEMORY_SYSTEMD_DIR}/${AGENT_MEMORY_SVC}.service"
AGENT_MEMORY_DROPIN_DIR="${AGENT_MEMORY_SYSTEMD_DIR}/${AGENT_MEMORY_SVC}.service.d"
AGENT_MEMORY_DROPIN="${AGENT_MEMORY_DROPIN_DIR}/env.conf"
AGENT_MEMORY_INGRESS_CHECK="${AGENT_MEMORY_INGRESS_CHECK:-/usr/local/bin/agentos-check-ingress-master}"

_agent_memory_python() {
    echo "${ADX_BUSINESS_PYTHON:-python${PYTHON_VERSION:-3.11}}"
}

_agent_memory_has_systemd() {
    case "${AGENT_MEMORY_USE_SYSTEMD:-auto}" in
        1|true|yes) return 0 ;;
        0|false|no) return 1 ;;
    esac
    command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]
}

_agent_memory_is_loopback() {
    case "$1" in
        127.0.0.1|localhost|::1) return 0 ;;
        *) return 1 ;;
    esac
}

_agent_memory_probe_host() {
    case "$1" in
        0.0.0.0) echo "127.0.0.1" ;;
        ::)      echo "[::1]" ;;
        *:*)     echo "[$1]" ;;
        *)       echo "$1" ;;
    esac
}

_agent_memory_validate_port() {
    local port="$1"
    case "${port}" in
        ''|*[!0-9]*)
            error "AGENT_MEMORY_PORT must be an integer in 1..65535 (got: '${port}')"
            return 1
            ;;
    esac
    if [ "${port}" -lt 1 ] || [ "${port}" -gt 65535 ]; then
        error "AGENT_MEMORY_PORT must be in 1..65535 (got: ${port})"
        return 1
    fi
}

_agent_memory_bool_flag() {
    local name="$1" val="$2"
    case "${val}" in
        1|true|yes|on) return 0 ;;
        0|false|no|off|'') return 1 ;;
        *)
            error "${name} must be 0 or 1"
            return 2
            ;;
    esac
}

_agent_memory_ingress_gated() {
    _agent_memory_bool_flag "AGENT_MEMORY_INGRESS_GATED" "${AGENT_MEMORY_INGRESS_GATED:-0}"
}

_agent_memory_allow_plain_bind() {
    _agent_memory_bool_flag "AGENT_MEMORY_ALLOW_PLAIN_HTTP_BIND" "${AGENT_MEMORY_ALLOW_PLAIN_HTTP_BIND:-0}"
}

_agent_memory_strict_mode_enabled() {
    [ -n "${AGENTOS_CERT_CA:-}" ] && return 0
    if declare -f _security_config_path >/dev/null 2>&1 \
        && declare -f _security_certificate_path >/dev/null 2>&1; then
        local cfg cert_path
        cfg=$(_security_config_path 2>/dev/null) || return 1
        cert_path=$(_security_certificate_path "${cfg}" 2>/dev/null) || return 1
        [ -n "${cert_path}" ] && return 0
    fi
    return 1
}

# 校验并导出纯 KEY=VALUE 密钥环境文件（不 source 执行 shell 代码），供 nohup 子进程使用。
_agent_memory_validate_env_file() {
    local env_file="${AGENT_MEMORY_ENV_FILE}"
    [ -e "${env_file}" ] || [ -L "${env_file}" ] || return 0
    if [ -L "${env_file}" ] || [ ! -f "${env_file}" ]; then
        error "AGENT_MEMORY_ENV_FILE must be a regular non-symlink file: ${env_file}"
        return 1
    fi
    local owner mode
    owner=$(stat -c %u "${env_file}" 2>/dev/null || echo -1)
    if [ "${owner}" != "${EUID}" ]; then
        error "AGENT_MEMORY_ENV_FILE must be owned by current user (${EUID}): ${env_file}"
        return 1
    fi
    mode=$(stat -c %a "${env_file}" 2>/dev/null || echo "")
    case "${mode}" in
        400|600) ;;
        *)
            error "AGENT_MEMORY_ENV_FILE must have 0600 or 0400 permissions (got ${mode:-unknown}): ${env_file}"
            return 1
            ;;
    esac
}

_agent_memory_load_env_file() {
    local env_file="${AGENT_MEMORY_ENV_FILE}"
    [ -f "${env_file}" ] || return 0
    _agent_memory_validate_env_file || return 1
    local raw line key val
    while IFS= read -r raw || [ -n "${raw}" ]; do
        line="${raw%$'\r'}"
        case "${line}" in
            ''|'#'*) continue ;;
        esac
        # 跳过纯空白或前导空白注释行
        if [[ "${line}" =~ ^[[:space:]]*(#.*)?$ ]]; then
            continue
        fi
        if [[ ! "${line}" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            error "Invalid KEY=VALUE line in ${env_file}"
            return 1
        fi
        key="${BASH_REMATCH[1]}"
        val="${BASH_REMATCH[2]}"
        # 去掉成对包裹引号（对齐 systemd EnvironmentFile 语义）
        if [ "${#val}" -ge 2 ]; then
            if [ "${val:0:1}" = '"' ] && [ "${val: -1}" = '"' ]; then
                val="${val:1:${#val}-2}"
            elif [ "${val:0:1}" = "'" ] && [ "${val: -1}" = "'" ]; then
                val="${val:1:${#val}-2}"
            fi
        fi
        export "${key}=${val}"
    done < "${env_file}"
}

_agent_memory_read_verified_pid() {
    local pidfile="${AGENT_MEMORY_PID_FILE}" pid="" cmdline=""
    [ ! -L "${pidfile}" ] && [ -f "${pidfile}" ] || return 1
    [ "$(stat -c %u "${pidfile}" 2>/dev/null || echo -1)" = "${EUID}" ] || return 2
    pid=$(head -c 32 "${pidfile}" 2>/dev/null | tr -d '[:space:]') || pid=""
    case "${pid}" in
        ''|*[!0-9]*) return 3 ;;
    esac
    kill -0 "${pid}" 2>/dev/null || return 4
    if [ -d /proc ]; then
        if [ ! -r "/proc/${pid}/cmdline" ]; then
            return 5
        fi
        cmdline=$(tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null) || cmdline=""
        case "${cmdline}" in
            *jiuwen_memory_entry.http_server*|*agent-memory*) ;;
            *) return 5 ;;
        esac
    fi
    echo "${pid}"
    return 0
}

_agent_memory_stop_pidfile() {
    local pidfile="${AGENT_MEMORY_PID_FILE}" pid="" rc=0 i
    if [ ! -e "${pidfile}" ] && [ ! -L "${pidfile}" ]; then
        warning "agent-memory not running"
        return 0
    fi
    if [ -L "${pidfile}" ] || [ ! -f "${pidfile}" ]; then
        warning "Ignoring non-regular pidfile: ${pidfile}"
        rm -f "${pidfile}"
        return 0
    fi
    pid=$(_agent_memory_read_verified_pid) || rc=$?
    case "${rc}" in
        0) ;;
        2)
            warning "Refusing to trust pidfile not owned by current user: ${pidfile}"
            return 1
            ;;
        3)
            rm -f "${pidfile}"
            warning "agent-memory pidfile invalid; removed"
            return 0
            ;;
        4)
            rm -f "${pidfile}"
            warning "agent-memory not running (removed stale pidfile)"
            return 0
            ;;
        5)
            warning "PID in ${pidfile} does not match agent-memory process; leaving untouched"
            rm -f "${pidfile}"
            return 0
            ;;
        *)
            rm -f "${pidfile}"
            warning "agent-memory not running"
            return 0
            ;;
    esac
    kill "${pid}" 2>/dev/null || true
    for i in $(seq 1 "${AGENT_MEMORY_STOP_RETRIES}"); do
        kill -0 "${pid}" 2>/dev/null || break
        sleep 1
    done
    if kill -0 "${pid}" 2>/dev/null; then
        warning "agent-memory did not exit on SIGTERM, sending SIGKILL"
        kill -9 "${pid}" 2>/dev/null || true
    fi
    rm -f "${pidfile}"
    success "agent-memory stopped (pid ${pid})"
}

_agent_memory_config_needs_argon2() {
    local cfg="$1"
    [ -r "${cfg}" ] || return 1
    grep -qE '^[[:space:]]*target:[[:space:]]*(api_key|trusted)([[:space:]]|#|$)' "${cfg}"
}

# ===== restart_preflight / 启动前校验（不修改服务状态） =====
agent-memory_restart_preflight() {
    local bind="${AGENT_MEMORY_BIND}"
    local port="${AGENT_MEMORY_PORT}"
    local auth_mode="${AGENT_MEMORY_AUTH_MODE}"
    local cfg="${AGENT_MEMORY_CONFIG_FILE}"
    local gated_rc=0 allow_plain_rc=0

    [ -n "${bind}" ] || { error "AGENT_MEMORY_BIND must not be empty"; return 1; }
    case "${bind}" in
        *[[:space:]]*)
            error "AGENT_MEMORY_BIND must not contain whitespace: '${bind}'"
            return 1
            ;;
    esac
    _agent_memory_validate_port "${port}" || return 1

    _agent_memory_ingress_gated || gated_rc=$?
    [ "${gated_rc}" -eq 2 ] && return 1
    if [ "${gated_rc}" -eq 0 ] && [ ! -x "${AGENT_MEMORY_INGRESS_CHECK}" ]; then
        error "AGENT_MEMORY_INGRESS_GATED=1 requires executable ${AGENT_MEMORY_INGRESS_CHECK} (install agent-gateway first)"
        return 1
    fi

    _agent_memory_allow_plain_bind || allow_plain_rc=$?
    [ "${allow_plain_rc}" -eq 2 ] && return 1

    case "${auth_mode}" in
        required)
            if ! _agent_memory_is_loopback "${bind}"; then
                if _agent_memory_strict_mode_enabled; then
                    error "AGENT_MEMORY_BIND=${bind} is forbidden in strict mode because JiuwenMemory http_server serves plain HTTP; bind 127.0.0.1 behind a TLS reverse proxy"
                    return 1
                fi
                if [ "${allow_plain_rc}" -ne 0 ]; then
                    error "Non-loopback plain HTTP AGENT_MEMORY_BIND=${bind} is forbidden by default; bind 127.0.0.1 behind a TLS reverse proxy or explicitly set AGENT_MEMORY_ALLOW_PLAIN_HTTP_BIND=1 in isolated networks"
                    return 1
                fi
            fi
            ;;
        dev)
            if ! _agent_memory_is_loopback "${bind}"; then
                error "AGENT_MEMORY_AUTH_MODE=dev is forbidden on non-loopback bind (${bind}); use required"
                return 1
            fi
            if _agent_memory_strict_mode_enabled; then
                error "AGENT_MEMORY_AUTH_MODE=dev is forbidden when security.certificate_path strict mode is enabled"
                return 1
            fi
            ;;
        *)
            error "AGENT_MEMORY_AUTH_MODE must be 'required' or 'dev' (got: '${auth_mode}')"
            return 1
            ;;
    esac

    if [ -L "${cfg}" ] || [ ! -f "${cfg}" ] || [ ! -r "${cfg}" ]; then
        error "agent-memory config not readable regular file: ${cfg} (run install first)"
        return 1
    fi
    _agent_memory_validate_env_file || return 1
}

# ===== install: 安装 JiuwenMemory whl，初始化配置与 systemd unit =====
agent-memory_install() {
    local py py_bin py_bindir py_libdir template gated_rc=0
    local -a wheels=()
    py=$(_agent_memory_python)
    command -v "${py}" >/dev/null 2>&1 || { error "Python interpreter not found: ${py}"; return 1; }

    shopt -s nullglob
    wheels=("${AGENTOS_ROOT}"/JiuwenMemory-*.whl "${AGENTOS_ROOT}"/jiuwenmemory-*.whl)
    shopt -u nullglob
    [ "${#wheels[@]}" -le 1 ] || { error "release must contain at most one JiuwenMemory wheel"; return 1; }

    if [ "${#wheels[@]}" -eq 1 ]; then
        info "Installing JiuwenMemory wheel: $(basename "${wheels[0]}")"
        local wheelhouse="${AGENTOS_ROOT}/wheels/agent-memory"
        if [ -d "${wheelhouse}" ]; then
            (umask 022; "${py}" -m pip install --no-index --find-links "${wheelhouse}" \
                --force-reinstall "${wheels[0]}[security]") || { error "Failed to install JiuwenMemory wheel"; return 1; }
        else
            (umask 022; "${py}" -m pip install --no-index --no-deps \
                --force-reinstall "${wheels[0]}") || { error "Failed to install JiuwenMemory wheel"; return 1; }
        fi
    fi

    if ! "${py}" -c "from importlib.metadata import version; print(version('JiuwenMemory'))" >/dev/null 2>&1; then
        error "JiuwenMemory wheel not bundled in ${AGENTOS_ROOT} and package is not preinstalled in ${py}"
        return 1
    fi
    success "JiuwenMemory package verified in ${py}"

    for dir_path in "${AGENT_MEMORY_CONFIG_DIR}" "${AGENT_MEMORY_DATA_DIR}"; do
        [ ! -L "${dir_path}" ] || { error "Refusing symlink directory: ${dir_path}"; return 1; }
        (umask 077; mkdir -p "${dir_path}")
        chmod 0700 "${dir_path}"
    done
    mkdir -p "${AGENT_MEMORY_RUN_DIR}" "${AGENT_MEMORY_LOG_DIR}"

    template="${SCRIPT_DIR}/agent-memory/config.yaml.template"
    [ ! -L "${AGENT_MEMORY_CONFIG_FILE}" ] || { error "Refusing symlink config file: ${AGENT_MEMORY_CONFIG_FILE}"; return 1; }
    if [ ! -f "${AGENT_MEMORY_CONFIG_FILE}" ]; then
        [ -f "${template}" ] || { error "Missing agent-memory config template: ${template}"; return 1; }
        install -m 0600 "${template}" "${AGENT_MEMORY_CONFIG_FILE}"
        info "Installed default agent-memory config: ${AGENT_MEMORY_CONFIG_FILE}"
    else
        info "Preserving existing operator agent-memory config: ${AGENT_MEMORY_CONFIG_FILE}"
    fi

    if _agent_memory_config_needs_argon2 "${AGENT_MEMORY_CONFIG_FILE}"; then
        if ! "${py}" -c "import argon2" >/dev/null 2>&1; then
            error "argon2-cffi is required by api_key/trusted key_store in ${AGENT_MEMORY_CONFIG_FILE}; install JiuwenMemory[security] or bundle wheels/agent-memory/"
            return 1
        fi
    fi

    if _agent_memory_has_systemd; then
        py_bin=$(command -v "${py}")
        py_bindir=$(dirname "${py_bin}")
        py_libdir=$(dirname "${py_bin}")/lib
        local exec_start_pre=""
        _agent_memory_ingress_gated || gated_rc=$?
        [ "${gated_rc}" -eq 2 ] && return 1
        if [ "${gated_rc}" -eq 0 ]; then
            [ -x "${AGENT_MEMORY_INGRESS_CHECK}" ] \
                || { error "Ingress master check script missing: ${AGENT_MEMORY_INGRESS_CHECK} (install agent-gateway first)"; return 1; }
            exec_start_pre="ExecStartPre=${AGENT_MEMORY_INGRESS_CHECK}
"
        fi
        mkdir -p "${AGENT_MEMORY_SYSTEMD_DIR}"
        cat > "${AGENT_MEMORY_UNIT}" <<EOF
[Unit]
Description=AgentOS Shared Agent Memory HTTP Service
After=network.target
StartLimitIntervalSec=60
StartLimitBurst=5
[Service]
${exec_start_pre}ExecStart=${py_bin} -m jiuwen_memory_entry.http_server --host \${AGENT_MEMORY_BIND} --port \${AGENT_MEMORY_PORT} --auth-mode \${AGENT_MEMORY_AUTH_MODE} \${AGENT_MEMORY_CONFIG_FILE}
EnvironmentFile=-${AGENT_MEMORY_ENV_FILE}
Environment=PATH=${py_bindir}:${PATH}
Environment=LD_LIBRARY_PATH=${py_libdir}:${LD_LIBRARY_PATH:-}
Environment=HOME=${HOME:-/root}
Environment=AGENT_MEMORY_BIND=${AGENT_MEMORY_BIND}
Environment=AGENT_MEMORY_PORT=${AGENT_MEMORY_PORT}
Environment=AGENT_MEMORY_AUTH_MODE=${AGENT_MEMORY_AUTH_MODE}
Environment=AGENT_MEMORY_CONFIG_FILE=${AGENT_MEMORY_CONFIG_FILE}
Environment=AGENT_MEMORY_DATA_DIR=${AGENT_MEMORY_DATA_DIR}
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
        systemctl daemon-reload
    else
        info "systemd not available, using nohup mode for agent-memory"
    fi

    success "agent-memory installed"
}

# ===== up: 校验配置，拉起 agent-memory 并做 /healthz 探活 =====
agent-memory_up() {
    agent-memory_restart_preflight || return 1

    local gated_rc=0
    _agent_memory_ingress_gated || gated_rc=$?
    [ "${gated_rc}" -eq 2 ] && return 1
    if [ "${gated_rc}" -eq 0 ] && ! "${AGENT_MEMORY_INGRESS_CHECK}" >/dev/null 2>&1; then
        info "Ingress vip not found on local host, agent-memory will not start"
        return 0
    fi

    local bind="${AGENT_MEMORY_BIND}"
    local port="${AGENT_MEMORY_PORT}"
    local auth_mode="${AGENT_MEMORY_AUTH_MODE}"
    local cfg="${AGENT_MEMORY_CONFIG_FILE}"
    local probe_host i py py_bin py_bindir py_libdir
    probe_host=$(_agent_memory_probe_host "${bind}")

    command -v curl >/dev/null 2>&1 || { error "curl not found (required for agent-memory health check)"; return 1; }

    if _agent_memory_has_systemd; then
        if systemctl is-active --quiet "${AGENT_MEMORY_SVC}"; then
            warning "agent-memory already running; run 'down' first to restart"
            return 0
        fi
        mkdir -p "${AGENT_MEMORY_DROPIN_DIR}"
        cat > "${AGENT_MEMORY_DROPIN}" <<EOF
[Service]
Environment=AGENT_MEMORY_BIND=${bind}
Environment=AGENT_MEMORY_PORT=${port}
Environment=AGENT_MEMORY_AUTH_MODE=${auth_mode}
Environment=AGENT_MEMORY_CONFIG_FILE=${cfg}
Environment=AGENT_MEMORY_DATA_DIR=${AGENT_MEMORY_DATA_DIR}
EOF
        systemctl daemon-reload
        systemctl enable "${AGENT_MEMORY_SVC}" 2>/dev/null || true
        systemctl start "${AGENT_MEMORY_SVC}" 2>/dev/null || true

        for i in $(seq 1 "${AGENT_MEMORY_HEALTH_RETRIES}"); do
            if systemctl is-active --quiet "${AGENT_MEMORY_SVC}"; then
                curl -sf --noproxy '*' -o /dev/null "http://${probe_host}:${port}/healthz" \
                    && { success "agent-memory up on http://${bind}:${port}"; return 0; }
            fi
            sleep 1
        done

        if [ "${gated_rc}" -eq 0 ] \
            && ! "${AGENT_MEMORY_INGRESS_CHECK}" >/dev/null 2>&1; then
            info "Ingress vip not found on local host, agent-memory will not start"
            return 0
        fi
        error "agent-memory failed to start, see: journalctl -u ${AGENT_MEMORY_SVC}"
        return 1
    else
        [ ! -L "${AGENT_MEMORY_PID_FILE}" ] || { error "Refusing symlink pidfile: ${AGENT_MEMORY_PID_FILE}"; return 1; }
        if _agent_memory_read_verified_pid >/dev/null 2>&1; then
            warning "agent-memory already running; run 'down' first to restart"
            return 0
        fi
        py=$(_agent_memory_python)
        py_bin=$(command -v "${py}") || { error "Python interpreter not found: ${py}"; return 1; }
        py_bindir=$(dirname "${py_bin}")
        py_libdir=$(dirname "${py_bin}")/lib
        mkdir -p "${AGENT_MEMORY_RUN_DIR}" "${AGENT_MEMORY_LOG_DIR}"

        info "Starting agent-memory on http://${bind}:${port} (auth=${auth_mode})..."
        local started_pid=""
        # 在独立子壳层按纯 KEY=VALUE 导入 0600 env 文件并启动进程，避免密钥泄露到父壳层或命令行参数。
        local tmp_pid
        tmp_pid=$(mktemp "${AGENT_MEMORY_RUN_DIR}/.agent-memory.pid.XXXXXX")
        chmod 0600 "${tmp_pid}"
        (
            _agent_memory_load_env_file || exit 1
            export PATH="${py_bindir}:${PATH}"
            export LD_LIBRARY_PATH="${py_libdir}:${LD_LIBRARY_PATH:-}"
            export AGENT_MEMORY_DATA_DIR="${AGENT_MEMORY_DATA_DIR}"
            nohup "${py_bin}" -m jiuwen_memory_entry.http_server \
                --host "${bind}" --port "${port}" --auth-mode "${auth_mode}" "${cfg}" \
                >>"${AGENT_MEMORY_LOG}" 2>&1 &
            echo "$!" > "${tmp_pid}"
        ) || { rm -f "${tmp_pid}"; return 1; }
        started_pid=$(head -c 32 "${tmp_pid}" 2>/dev/null | tr -d '[:space:]') || started_pid=""
        mv -f "${tmp_pid}" "${AGENT_MEMORY_PID_FILE}"
        if [ -z "${started_pid}" ]; then
            rm -f "${AGENT_MEMORY_PID_FILE}"
            error "Failed to capture agent-memory PID"
            return 1
        fi

        for i in $(seq 1 "${AGENT_MEMORY_HEALTH_RETRIES}"); do
            if ! kill -0 "${started_pid}" 2>/dev/null; then
                rm -f "${AGENT_MEMORY_PID_FILE}"
                error "agent-memory exited during startup, see: ${AGENT_MEMORY_LOG}"
                return 1
            fi
            curl -sf --noproxy '*' -o /dev/null "http://${probe_host}:${port}/healthz" \
                && { success "agent-memory up on http://${bind}:${port}"; return 0; }
            sleep 1
        done
        error "agent-memory not healthy in ${AGENT_MEMORY_HEALTH_RETRIES}s, see: ${AGENT_MEMORY_LOG}"
        return 1
    fi
}

# ===== down: 停止服务，保留持久数据 =====
agent-memory_down() {
    if _agent_memory_has_systemd; then
        systemctl stop "${AGENT_MEMORY_SVC}" 2>/dev/null \
            && success "agent-memory stopped" || warning "agent-memory not running"
    else
        _agent_memory_stop_pidfile
    fi
}

# ===== uninstall: 停服务、删 unit 并卸载包（保留持久化数据目录与运维配置） =====
agent-memory_uninstall() {
    local py
    py=$(_agent_memory_python)
    if _agent_memory_has_systemd; then
        systemctl disable --now "${AGENT_MEMORY_SVC}" 2>/dev/null || true
        rm -rf "${AGENT_MEMORY_UNIT}" "${AGENT_MEMORY_DROPIN_DIR}"
        systemctl reset-failed "${AGENT_MEMORY_SVC}" 2>/dev/null || true
        systemctl daemon-reload
    else
        _agent_memory_stop_pidfile || true
    fi
    if command -v "${py}" >/dev/null 2>&1; then
        "${py}" -m pip uninstall -y JiuwenMemory >/dev/null 2>&1 || true
    fi
    info "Data preserved under ${AGENT_MEMORY_DATA_DIR} and config under ${AGENT_MEMORY_CONFIG_DIR}"
    success "agent-memory uninstalled"
}

# ===== status: 只读探测 agent-memory 进程态与 /healthz =====
# 输出格式: agent-memory|agent-memory.service|<state>|<detail>|<version>
agent-memory_status() {
    local svc="${AGENT_MEMORY_SVC}.service"
    local py mem_ver="-" pkg_ver="" gated_rc=0
    py=$(_agent_memory_python)
    pkg_ver=$("${py}" -c "from importlib.metadata import version; print(version('JiuwenMemory'))" 2>/dev/null || true)
    [ -n "${pkg_ver}" ] && mem_ver="${pkg_ver}"

    _agent_memory_ingress_gated || gated_rc=$?
    if [ "${gated_rc}" -eq 0 ]; then
        if ! [ -x "${AGENT_MEMORY_INGRESS_CHECK}" ] \
            || ! "${AGENT_MEMORY_INGRESS_CHECK}" >/dev/null 2>&1; then
            echo "agent-memory|${svc}|n/a|not ingress master|${mem_ver}"
            return 0
        fi
    fi

    local bind="${AGENT_MEMORY_BIND}"
    local port="${AGENT_MEMORY_PORT}"
    local probe_host proc_alive=false unit_state
    probe_host=$(_agent_memory_probe_host "${bind}")

    if _agent_memory_has_systemd; then
        if [ ! -f "${AGENT_MEMORY_UNIT}" ]; then
            echo "agent-memory|${svc}|stopped|unit not found|${mem_ver}"
            return 0
        fi
        if systemctl is-failed --quiet "${AGENT_MEMORY_SVC}" 2>/dev/null; then
            echo "agent-memory|${svc}|failed|unit failed|${mem_ver}"
            return 1
        fi
        unit_state=$(systemctl is-active "${AGENT_MEMORY_SVC}" 2>/dev/null || true)
        [ "${unit_state}" = "active" ] && proc_alive=true
    else
        if _agent_memory_read_verified_pid >/dev/null 2>&1; then
            proc_alive=true
        fi
    fi

    if ${proc_alive}; then
        if command -v curl >/dev/null 2>&1; then
            if curl -sf --noproxy '*' --connect-timeout 2 --max-time 3 \
                -o /dev/null "http://${probe_host}:${port}/healthz" 2>/dev/null; then
                echo "agent-memory|${svc}|running|http://${bind}:${port}|${mem_ver}"
                return 0
            else
                echo "agent-memory|${svc}|failed|process alive, healthz check failed|${mem_ver}"
                return 1
            fi
        else
            echo "agent-memory|${svc}|running|process alive, healthz check skipped|${mem_ver}"
            return 0
        fi
    fi

    if _agent_memory_has_systemd; then
        echo "agent-memory|${svc}|stopped|unit inactive|${mem_ver}"
    elif [ -f "${AGENT_MEMORY_PID_FILE}" ] || [ -L "${AGENT_MEMORY_PID_FILE}" ]; then
        echo "agent-memory|${svc}|stopped|stale pidfile|${mem_ver}"
    else
        echo "agent-memory|${svc}|stopped|no pidfile|${mem_ver}"
    fi
    return 0
}
