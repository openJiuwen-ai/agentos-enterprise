#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# Bind prepared AgentOS configuration to the Swarm artifact's service handlers.

BUSINESS_PYTHON="${SWARM_PYTHON:-python3.11}"
SERVICE_SETTINGS="${SCRIPT_DIR}/../agent-runtime/configure.py"
SWARM_CRON_KEYS=(AGENTOS_WORKSPACE_AFFINITY AGENTOS_NODE_IP AGENTOS_WORKSPACE_API_PORT
    AGENTOS_WORKSPACE_API_TLS AGENTOS_WORKSPACE_API_TLS_CA AGENTOS_WORKSPACE_API_TLS_CERT
    AGENTOS_WORKSPACE_API_TLS_KEY)

swarm_service() {
    local -a args=("$@")
    [ -z "${SWARM_BINDINGS:-}" ] || args+=(--bindings "${SWARM_BINDINGS}")
    "${BUSINESS_PYTHON}" "${SERVICE_SETTINGS}" "${args[@]}"
}

get_local_ip() { echo "${BIND_IP:-127.0.0.1}"; }
check_cmds() { check_cmd "${BUSINESS_PYTHON}"; }
check_gateway_up_dependency() { check_cmds; }
check_web_up_dependency() { check_cmds; }
gateway_check_jiuwenswarm_home() { return 0; }
web_resolve_host() { get_local_ip; }

gateway_workspace_dir() {
    # 降权世代（7d9e4f4）Gateway 的 appliance 配置随运行用户家目录渲染：
    # configure.py 的 data_directory = effective_home = ADX_GATEWAY_HOME，与
    # DEPLOY_VARS[HOME] 同源。沿用 12-19 的 /root 硬编码会让服务读渲染目录
    # 之外、无人再刷新的存量 /root/.jiuwenswarm/config/config.yaml（迁移前
    # 旧 IP / 旧 scheme 永久残留，且与 zz-agentos.conf 按 https 渲染的 auth
    # TLS 变量冲突，Gateway fail-closed 直接 exit 70）。DEPLOY_VARS[HOME]
    # 缺席时回退 /root 保持旧语义。
    local instance_name="${DEPLOY_VARS["JIUWENSWARM_INSTANCE_NAME"]:-}"
    local home="${DEPLOY_VARS["HOME"]:-/root}"
    if [ -n "${instance_name}" ]; then
        echo "${home}/.jiuwenswarm-instances/${instance_name}"
    else
        echo "${home}/.jiuwenswarm"
    fi
}

swarm_registry_tls_enabled() {
    # agentos.sh derives this switch from strict mode when it is not explicit.
    local mode="${A2X_REGISTRY_TLS_ENABLED:-0}"
    case "${mode}" in
        1|true|yes|on) return 0 ;;
        0|false|no|off) return 1 ;;
        *)
            error "A2X_REGISTRY_TLS_ENABLED must be 0 or 1"
            return 1
            ;;
    esac
}

swarm_export_listener_client_auth() {
    local link="$1"
    local name="AGENT_GATEWAY_${link}_TLS_CLIENT_AUTH"
    local mode="${!name:-${DEPLOY_VARS[$name]:-optional}}"
    case "${mode}" in
        optional|required)
            if [ -z "${AGENTOS_CERT_CA:-}" ]; then
                error "${name}=${mode} requires AGENTOS_CERT_CA"
                return 1
            fi
            export "${name}=${mode}"
            export "AGENT_GATEWAY_${link}_TLS_CA_FILE=${AGENTOS_CERT_CA}"
            ;;
        off|none)
            export "${name}="
            export "AGENT_GATEWAY_${link}_TLS_CA_FILE="
            ;;
        *)
            error "${name} must be optional, required or off"
            return 1
            ;;
    esac
}

swarm_export_auth_service_tls_environment() {
    # The auth endpoint keeps the same explicit scheme contract as etcd:
    # HTTP clears all TLS material, HTTPS requires the AgentOS CA and reuses the
    # internal client identity when it is prepared. Gateway itself remains
    # fail-closed when material and URL scheme disagree.
    # DEPLOY_VARS wins because configure.py variables overwrites it with the
    # endpoint the Gateway actually loads; an exported value that survived from
    # .env.custom or check_handler could otherwise disagree with the config.
    local url="${DEPLOY_VARS[AGENTOS_AUTH_SERVICE_URL]:-${AGENTOS_AUTH_SERVICE_URL:-}}"
    # This is one URL, not a comma-separated list, so the scheme is anchored at
    # the start; a substring match would read "http://host/?next=https://x" as
    # a secure endpoint and make Gateway reject its own plaintext URL.
    case "${url}" in
        [Hh][Tt][Tt][Pp][Ss]://*)
            if [ -z "${AGENTOS_CERT_CA:-}" ]; then
                error "auth service HTTPS requires AGENTOS_CERT_CA"
                return 1
            fi
            if [ -n "${AGENTOS_CERT_INTERNAL_CERT:-}" ] \
                && [ -z "${AGENTOS_CERT_INTERNAL_KEY:-}" ]; then
                error "auth service TLS requires AGENTOS_CERT_INTERNAL_KEY with AGENTOS_CERT_INTERNAL_CERT"
                return 1
            fi
            if [ -z "${AGENTOS_CERT_INTERNAL_CERT:-}" ] \
                && [ -n "${AGENTOS_CERT_INTERNAL_KEY:-}" ]; then
                error "auth service TLS requires AGENTOS_CERT_INTERNAL_CERT with AGENTOS_CERT_INTERNAL_KEY"
                return 1
            fi
            export AGENT_GATEWAY_AUTH_SERVICE_TLS_CA_FILE="${AGENTOS_CERT_CA}"
            export AGENT_GATEWAY_AUTH_SERVICE_TLS_CERT_FILE="${AGENTOS_CERT_INTERNAL_CERT:-}"
            export AGENT_GATEWAY_AUTH_SERVICE_TLS_KEY_FILE="${AGENTOS_CERT_INTERNAL_KEY:-}"
            ;;
        *)
            export AGENT_GATEWAY_AUTH_SERVICE_TLS_CA_FILE=""
            export AGENT_GATEWAY_AUTH_SERVICE_TLS_CERT_FILE=""
            export AGENT_GATEWAY_AUTH_SERVICE_TLS_KEY_FILE=""
            ;;
    esac
}

swarm_export_gateway_tls_environment() {
    # Gateway 19000 uses the public serverAuth certificate. GATEWAY_PORT 19001
    # is not part of the appliance TLS surface. Export the variables even when
    # empty so the systemd drop-in can read them under set -u.
    export AGENT_GATEWAY_WEB_TLS_CERT_FILE="${AGENTOS_CERT_PUBLIC_CERT:-}"
    export AGENT_GATEWAY_WEB_TLS_KEY_FILE="${AGENTOS_CERT_PUBLIC_KEY:-}"
    if [ -n "${AGENTOS_CERT_PUBLIC_CERT:-}" ]; then
        # Optional mTLS is the appliance default: clients without a certificate
        # keep working, while clients that present one are verified by Gateway.
        swarm_export_listener_client_auth WEB || return 1
    else
        export AGENT_GATEWAY_WEB_TLS_CA_FILE=""
        export AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH=""
    fi

    if swarm_registry_tls_enabled; then
        if [ -z "${AGENTOS_CERT_INTERNAL_CERT:-}" ] \
            || [ -z "${AGENTOS_CERT_INTERNAL_KEY:-}" ] \
            || [ -z "${AGENTOS_CERT_CA:-}" ]; then
            error "Registry TLS requires AGENTOS_CERT_INTERNAL_CERT/KEY and AGENTOS_CERT_CA"
            return 1
        fi
        export AGENT_GATEWAY_REGISTRY_TLS_CA_FILE="${AGENTOS_CERT_CA}"
        export AGENT_GATEWAY_REGISTRY_TLS_CERT_FILE="${AGENTOS_CERT_INTERNAL_CERT}"
        export AGENT_GATEWAY_REGISTRY_TLS_KEY_FILE="${AGENTOS_CERT_INTERNAL_KEY}"
    else
        export AGENT_GATEWAY_REGISTRY_TLS_CA_FILE=""
        export AGENT_GATEWAY_REGISTRY_TLS_CERT_FILE=""
        export AGENT_GATEWAY_REGISTRY_TLS_KEY_FILE=""
    fi

    # etcd is mapped only when the configured endpoints actually use HTTPS;
    # an http:// endpoint with TLS material would make the Gateway fail closed.
    # URL schemes are case-insensitive; match HTTPS without relying on the
    # spelling used by an operator-provided endpoint.
    case ",${ETCD_ENDPOINTS:-${DEPLOY_VARS[ETCD_ENDPOINTS]:-}}," in
        *,[Hh][Tt][Tt][Pp][Ss]://*)
            export AGENT_GATEWAY_ETCD_TLS_CA_FILE="${AGENTOS_CERT_CA:-}"
            export AGENT_GATEWAY_ETCD_TLS_CERT_FILE="${AGENTOS_CERT_COMMON_CERT:-}"
            export AGENT_GATEWAY_ETCD_TLS_KEY_FILE="${AGENTOS_CERT_COMMON_KEY:-}"
            ;;
        *)
            export AGENT_GATEWAY_ETCD_TLS_CA_FILE=""
            export AGENT_GATEWAY_ETCD_TLS_CERT_FILE=""
            export AGENT_GATEWAY_ETCD_TLS_KEY_FILE=""
            ;;
    esac
    swarm_export_auth_service_tls_environment || return 1
    # ADX remains on its existing transport. Registry and auth are mapped only
    # for their configured secure endpoints; plaintext endpoints deliberately
    # export empty TLS variables so Gateway does not fail closed on stale data.
}

swarm_export_environment() {
    export HOME="${DEPLOY_VARS[HOME]}" JIUWENSWARM_HOME="${DEPLOY_VARS[HOME]}"
    export JIUWENSWARM_DATA_DIR="$(gateway_workspace_dir)"
    export JIUWENSWARM_GATEWAY_CONFIG_DIR="${JIUWENSWARM_DATA_DIR}/config"
    export JIUWENSWARM_RUNTIME_PROFILE="${DEPLOY_VARS[RUNTIME_PROFILE]:-agentos}"
    export GATEWAY_HOST="${DEPLOY_VARS[GATEWAY_HOST]}" GATEWAY_PORT="${DEPLOY_VARS[GATEWAY_PORT]}"
    export WEB_HOST="${DEPLOY_VARS[WEB_HOST]}" WEB_PORT="${DEPLOY_VARS[WEB_PORT]}"
    unset AGENT_GATEWAY_WEB_PLAINTEXT_HOST
    # Propagate explicitly: the framework's error() exits today, but a TLS
    # mapping that returns non-zero must never reach the drop-in writer.
    swarm_export_gateway_tls_environment || return 1
    local executable key
    for key in "${SWARM_CRON_KEYS[@]}"; do
        unset "${key}"
        if [ "${DEPLOY_VARS[AGENTOS_WORKSPACE_AFFINITY]:-}" = true ]; then
            export "${key}=${DEPLOY_VARS[${key}]:-}"
        fi
    done
    executable=$(command -v "${BUSINESS_PYTHON}") || return
    export PATH="$(dirname "${executable}"):${PATH}"
}

# Whether the current invocation explicitly selected a module (MODULES is
# already resolved by args_handler.sh).
swarm_module_selected() {
    local module
    for module in "${MODULES[@]}"; do
        [ "${module}" = "$1" ] && return 0
    done
    return 1
}

swarm_prepare_service_environment() {
    local host service temporary directory key value
    local -a cron_keys
    local -a services=("$(gateway_service_name)")
    host=$(get_local_ip)
    gateway_has_systemd "${host}" || return 0
    # AgentOS serves the frontend through the management plane, so the static
    # web service is not part of the default deployment; its drop-in is only
    # prepared when the web module is explicitly selected.
    swarm_module_selected web && services+=("$(web_service_name)")
    for service in "${services[@]}"; do
        cron_keys=()
        if [ "${service}" = "$(gateway_service_name)" ] && [ "${AGENTOS_WORKSPACE_AFFINITY:-}" = true ]; then
            cron_keys=("${SWARM_CRON_KEYS[@]}")
        fi
        directory="/etc/systemd/system/${service}.service.d"
        temporary=$(mktemp)
        {
            printf '[Service]\n'
            for key in HOME JIUWENSWARM_HOME JIUWENSWARM_DATA_DIR \
                JIUWENSWARM_GATEWAY_CONFIG_DIR \
                JIUWENSWARM_RUNTIME_PROFILE GATEWAY_HOST GATEWAY_PORT WEB_HOST WEB_PORT \
                AGENT_GATEWAY_WEB_TLS_CERT_FILE AGENT_GATEWAY_WEB_TLS_KEY_FILE \
                AGENT_GATEWAY_WEB_TLS_CA_FILE AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH \
                AGENT_GATEWAY_ETCD_TLS_CA_FILE AGENT_GATEWAY_ETCD_TLS_CERT_FILE \
                AGENT_GATEWAY_ETCD_TLS_KEY_FILE \
                AGENT_GATEWAY_REGISTRY_TLS_CA_FILE AGENT_GATEWAY_REGISTRY_TLS_CERT_FILE \
                AGENT_GATEWAY_REGISTRY_TLS_KEY_FILE \
                AGENT_GATEWAY_AUTH_SERVICE_TLS_CA_FILE \
                AGENT_GATEWAY_AUTH_SERVICE_TLS_CERT_FILE \
                AGENT_GATEWAY_AUTH_SERVICE_TLS_KEY_FILE "${cron_keys[@]}"; do
                value="${!key:-}"
                value="${value//\\/\\\\}"
                value="${value//\"/\\\"}"
                printf 'Environment="%s=%s"\n' "${key}" "${value}"
            done
            if [ "${service}" = "$(gateway_service_name)" ] && [ "${SWARM_NODE_ROLE:-master}" = worker ]; then
                printf 'ExecStartPre=\n'
            fi
            if [ "${service}" = "$(web_service_name)" ] && [ -n "${SWARM_SERVICE_PREFLIGHT:-}" ]; then
                printf 'ExecStartPre=%s\n' "${SWARM_SERVICE_PREFLIGHT}"
            fi
        } > "${temporary}"
        exec_on_host "${host}" "mkdir -p '${directory}'"
        copy_to_host "${host}" "${temporary}" "${directory}/zz-agentos.conf"
        rm -f "${temporary}"
    done
}

gateway_load_config() {
    local bindings
    bindings=$(swarm_service variables) || return
    eval "${bindings}"
    swarm_export_environment
    swarm_prepare_service_environment
    # Only the Web proxy uses loopback; the listener keeps the exported WEB_HOST.
    case "${DEPLOY_VARS[WEB_HOST]}" in
        0.0.0.0) DEPLOY_VARS[WEB_HOST]=127.0.0.1 ;;
        ::) DEPLOY_VARS[WEB_HOST]='[::1]' ;;
    esac
}

gateway_deploy_process() {
    local host service
    host=$(get_local_ip)
    service=$(gateway_service_name)
    if gateway_has_systemd "${host}" && exec_on_host "${host}" "systemctl is-active --quiet ${service}"; then
        warning "${service} already running; run 'down' first to redeploy"
        return 0
    fi
    if exec_on_host "${host}" "pgrep -f '[j]iuwenswarm-gateway' >/dev/null 2>&1"; then
        warning "Gateway process already running; run 'down' first to redeploy"
        return 0
    fi
    # agent-runtime has already prepared the configuration. Reuse Swarm startup
    # and health checks without initializing or overwriting the workspace again.
    if gateway_has_systemd "${host}"; then
        gateway_start_systemd "${host}" 0
    else
        gateway_start_nohup "${host}" ""
    fi
}

gateway_undeploy_process() {
    local host
    host=$(get_local_ip) || return 1
    if gateway_has_systemd "${host}"; then
        gateway_stop_systemd "${host}"
    else
        gateway_stop_nohup "${host}"
    fi
}

main() {
    local explicit=0 argument identity
    for argument in "$@"; do
        case "${argument}" in gateway|web|jiuwenswarm) explicit=1 ;; esac
    done
    # AgentOS serves the frontend through the management plane, so the Swarm
    # static web service is not started by default; `up web` remains available
    # for explicit debugging.
    if [ "${explicit}" -eq 0 ]; then set -- "$@" gateway; fi
    parse_args "$@"
    check_dependency
    case "${CMD}" in
        down|restart)
            identity=$(swarm_service identity) || return
            eval "${identity}"
            process_down
            ;;
    esac
    case "${CMD}" in
        up|restart) gateway_load_config; process_up ;;
    esac
}
