#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# ============================================================
# 模块: jiuwenswarm (ADX Python Gateway + Web)
# 钩子函数: jiuwenswarm_up / jiuwenswarm_down / jiuwenswarm_install / jiuwenswarm_uninstall / jiuwenswarm_status
# ============================================================

# 模块部署入口与 deploy.sh 同目录。
JIUWENSWARM_DEPLOY_DIR="${SCRIPT_DIR}/jiuwenswarm"
JIUWENSWARM_UNIT_DIR="/etc/systemd/system"
JIUWENSWARM_SERVICE_PREFLIGHT="/usr/local/bin/agentos-check-ingress-master"

jiuwenswarm_up() {
    jiuwenswarm_run_deploy up "$@"
}

jiuwenswarm_down() {
    jiuwenswarm_run_deploy down "$@"
}

jiuwenswarm_install() {
    local -a core swarm gateway
    shopt -s nullglob
    core=("${AGENTOS_ROOT}"/openjiuwen-*.whl)
    swarm=("${AGENTOS_ROOT}"/jiuwenswarm-*-py3-none-any.whl)
    # 拆仓适配：gateway 代码独立为 openjiuwen-agent-gateway 包（0.1.1 起发行名，wheel 实名
    # openjiuwen_agent_gateway-*.whl，与 PyPI 制品一致），swarm whl 的 jiuwenswarm-gateway
    # 入口转发 agent_gateway.app_gateway:main。企业 --no-deps 离线安装不解析该依赖，
    # 发布包必须显式携带该 wheel；占位期旧名 agent_gateway-*.whl 留兼容；
    # 旧版（gateway 内嵌）发布包无此 wheel，留空兼容。
    gateway=("${AGENTOS_ROOT}"/openjiuwen_agent_gateway-*-py3-none-any.whl "${AGENTOS_ROOT}"/agent_gateway-*-py3-none-any.whl)
    shopt -u nullglob
    [ "${#core[@]}" -le 1 ] || { error "release must contain at most one matching Core wheel"; return 1; }
    if [ "${#core[@]}" -eq 0 ]; then
        local expected_core installed_core
        expected_core=$(sed -nE 's/^[[:space:]]*openjiuwen[[:space:]]*==[[:space:]]*([^[:space:]#]+).*/\1/p' "${SCRIPT_DIR}/requirements.txt")
        installed_core=$("${ADX_BUSINESS_PYTHON:-python3.11}" -c \
            "from importlib.metadata import version; print(version('openjiuwen'))" 2>/dev/null) || installed_core=""
        [ -n "${expected_core}" ] && [ "${installed_core}" = "${expected_core}" ] || {
            error "Core wheel is not bundled; preinstall openjiuwen==${expected_core} before installing Swarm"
            return 1
        }
    fi
    [ "${#swarm[@]}" -eq 1 ] || { error "release must contain exactly one Swarm wheel"; return 1; }
    [ "${#gateway[@]}" -le 1 ] || { error "release must contain at most one agent-gateway wheel"; return 1; }
    local wheelhouse="${AGENTOS_ROOT}/wheels/a4p"
    local -a wheels=("${wheelhouse}"/a4p-*.whl)
    if [ "${#wheels[@]}" -ne 1 ] || [ ! -f "${wheels[0]}" ]; then
        error "AgentOS server package must contain one A4P wheel under wheels/a4p"
        return 1
    fi
    (umask 022; "${ADX_BUSINESS_PYTHON:-python3.11}" -m pip install --no-index \
        --find-links "${wheelhouse}" "${wheels[0]}") || return 1
    local -a install_wheels=("${core[@]}" "${swarm[0]}")
    [ "${#gateway[@]}" -eq 1 ] && install_wheels+=("${gateway[0]}")
    (umask 022; "${ADX_BUSINESS_PYTHON:-python3.11}" -m pip install --no-index --no-deps --force-reinstall \
        "${install_wheels[@]}") || return 1
    jiuwenswarm_verify_gateway_split "${#gateway[@]}"
    "${ADX_BUSINESS_PYTHON:-python3.11}" "${SCRIPT_DIR}/agent-runtime/configure.py" components
}

# 拆仓校验：安装后探测已装 swarm 的 jiuwenswarm-gateway 入口——指向 agent_gateway 时
# 要求包可完整导入（wheel 缺失/运行期依赖不全在 install 期报错，而非 up 期才暴露）；
# 仍指向包内实现则视为旧版内嵌 gateway，跳过校验保持兼容。
jiuwenswarm_verify_gateway_split() {
    local gateway_count="$1"
    local py="${ADX_BUSINESS_PYTHON:-python3.11}"
    local entry=""
    entry=$("${py}" -c '
from importlib.metadata import distribution
for ep in distribution("jiuwenswarm").entry_points:
    if ep.name == "jiuwenswarm-gateway":
        print(ep.value)
        break
' 2>/dev/null) || entry=""
    case "${entry}" in
        *agent_gateway*)
            "${py}" -c "import agent_gateway.app_gateway" >/dev/null 2>&1 || {
                if [ "${gateway_count}" -eq 0 ]; then
                    error "Swarm wheel's gateway entry targets the split agent-gateway package, but the release contains no openjiuwen-agent-gateway wheel; rebuild the release with the gateway wheel"
                else
                    error "openjiuwen-agent-gateway wheel installed but import failed; its runtime dependencies are missing from the business Python environment"
                fi
                return 1
            }
            ;;
        "")
            warning "jiuwenswarm-gateway entry not found; skipping split-gateway verification"
            ;;
        *)
            if [ "${gateway_count}" -eq 1 ]; then
                warning "Swarm wheel keeps the embedded gateway (${entry}); the bundled agent-gateway wheel is not required by this Swarm release"
            else
                info "Swarm wheel keeps the embedded gateway (${entry}); separate agent-gateway wheel not required"
            fi
            ;;
    esac
}

jiuwenswarm_systemd_available() {
    command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]
}

jiuwenswarm_node_role() {
    local config="${ADX_CLUSTER_CONFIG:-${HOME:-/root}/.agentos/deploy/config.yaml}"
    local node_ip="${BIND_IP:-}" output
    [ -f "${config}" ] || config="${SCRIPT_DIR}/config.yaml"
    if [ -z "${node_ip}" ]; then
        node_ip=$(_select_configured_node_ip "${config}") || return 1
    fi
    output=$("${ADX_BUSINESS_PYTHON:-python3.11}" "${SCRIPT_DIR}/scripts/config.py" \
        --config "${config}" --ip "${node_ip}" swarm-role) || return 1
    case "${output}" in
        worker) printf 'worker\n'; return 0 ;;
        master|mixed-master) ;;
        *) return 1 ;;
    esac
    [ -x "${JIUWENSWARM_SERVICE_PREFLIGHT}" ] || {
        error "Enterprise ingress preflight is missing; run install first"
        return 1
    }
    if "${JIUWENSWARM_SERVICE_PREFLIGHT}" >/dev/null 2>&1; then
        printf 'master\n'
    elif [ "$?" -ne 1 ]; then
        return 1
    elif [ "${output}" = mixed-master ]; then
        printf 'worker\n'
    else
        printf 'standby\n'
    fi
}

jiuwenswarm_restore_standby_gateway() {
    local unit=jiuwenswarm-gateway.service temporary
    local dropin="${JIUWENSWARM_UNIT_DIR}/${unit}.d/zz-agentos.conf"
    jiuwenswarm_systemd_available && [ -f "${dropin}" ] || return 0
    if grep -Eq '^(ExecStartPre=$|Environment="AGENTOS_WORKSPACE_AFFINITY=)' "${dropin}"; then
        if [ -f "${JIUWENSWARM_UNIT_DIR}/${unit}" ]; then
            systemctl stop "${unit}" || return 1
        fi
        temporary=$(mktemp "${dropin}.XXXXXX") || return 1
        if ! sed -E '/^ExecStartPre=$|^Environment="AGENTOS_(NODE_IP|WORKSPACE_AFFINITY|WORKSPACE_API_[A-Z_]+)=/d' \
            "${dropin}" > "${temporary}" || ! mv -f "${temporary}" "${dropin}"; then
            rm -f "${temporary}"
            return 1
        fi
    fi
    systemctl daemon-reload
}

jiuwenswarm_run_deploy() {
    local action="$1"
    shift
    local entry="${JIUWENSWARM_DEPLOY_DIR}/deploy.sh"
    [ -f "${entry}" ] || error "Swarm archive is missing the application deploy.sh entrypoint; rebuild the release with an ADX-capable Swarm artifact"
    # AgentOS 前端由管理面提供，未显式选择 web 模块时清掉旧部署遗留的静态 Web。
    # up 在主备判定之前执行，因此 standby 节点同样会被清理。
    local module web_selected=0
    for module in "$@"; do
        if [ "${module}" = web ]; then web_selected=1; fi
    done
    if [ "${web_selected}" -eq 0 ]; then
        jiuwenswarm_retire_web_service
    fi
    export SWARM_PYTHON="${ADX_BUSINESS_PYTHON:-python3.11}"
    # Existing Swarm archives select the AgentOS handlers with this nonempty marker.
    export SWARM_SETTINGS=agentos
    # configure/ready 直接调用 configure.py，不经 Swarm 的 agentos_handler.sh；
    # 这里补上与 handler 相同的 profile 默认值，确保配置写入 AgentOS 的
    # domain/infra 布局，避免与 personal 布局冲突。
    export JIUWENSWARM_RUNTIME_PROFILE="${JIUWENSWARM_RUNTIME_PROFILE:-agentos}"
    export SWARM_BINDINGS="${ADX_CONFIG_DIR:-/opt/adx/config}/deployment.env"
    # Enterprise owns the default application service identity, even before up.
    export SWARM_HOME="${HOME:-/root}"
    export SWARM_INSTANCE_NAME=""
    export SWARM_SERVICE_PREFLIGHT="${JIUWENSWARM_SERVICE_PREFLIGHT}"
    if [ "${action}" = up ]; then
        local node_role
        node_role=$(jiuwenswarm_node_role) || {
            error "Cannot determine the jiuwenswarm node role"
            return 1
        }
        local -x SWARM_NODE_ROLE="${node_role/standby/master}"
        "${SWARM_PYTHON}" "${SCRIPT_DIR}/agent-runtime/configure.py" configure \
            --bindings "${SWARM_BINDINGS}" \
            --workspace-application-config /etc/agentos/workspace-storage/application.json || return 1
        if [ "${node_role}" = standby ]; then
            jiuwenswarm_restore_standby_gateway || return 1
            info "This node is on standby for Gateway/Web"
            return 0
        fi
        "${SWARM_PYTHON}" "${SCRIPT_DIR}/agent-runtime/adx_integration.py" gateway-ready --environment-file "${SWARM_BINDINGS}" || return 1
        "${SWARM_PYTHON}" "${SCRIPT_DIR}/agent-runtime/configure.py" ready \
            --bindings "${SWARM_BINDINGS}" || return 1
    fi
    (
        cd "${JIUWENSWARM_DEPLOY_DIR}"
        BIND_IP="${BIND_IP:-}" bash ./deploy.sh "${action}" "$@"
    )
}

# 停用并删除指定 systemd unit 的 unit 文件、drop-in 与开机自启链接（本机）。
# 返回非零表示 disable 失败，调用方可据此提示自启残留风险。
jiuwenswarm_disable_unit() {
    local svc_name="$1" disabled=0
    if systemctl disable --now "${svc_name}" >/dev/null 2>&1; then
        disabled=1
    fi
    systemctl reset-failed "${svc_name}" 2>/dev/null || true
    rm -rf "/etc/systemd/system/${svc_name}.service" \
        "/etc/systemd/system/${svc_name}.service.d" \
        "/etc/systemd/system/multi-user.target.wants/${svc_name}.service"
    [ "${disabled}" -eq 1 ]
}

# 停用并禁用 jiuwenswarm-gateway 和 jiuwenswarm-web 的 systemd 服务（本机），清理 unit 文件与 drop-in
# uninstall 是本机操作（与 install 对称），故仅处理本机 systemd 服务；
jiuwenswarm_disable_systemd() {
    command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] || return 0
    local unit_file found=0
    # 枚举 gateway 和 web 两类 unit
    for unit_file in /etc/systemd/system/jiuwenswarm-gateway*.service /etc/systemd/system/jiuwenswarm-web*.service; do
        [ -f "${unit_file}" ] || continue
        found=1
        local svc_name
        svc_name=$(basename "${unit_file}" .service)
        info "Disabling systemd service ${svc_name}..."
        jiuwenswarm_disable_unit "${svc_name}" || true
    done

    systemctl daemon-reload 2>/dev/null || true
    if [ "${found}" -eq 1 ]; then
        success "jiuwenswarm systemd services disabled and cleaned up"
    else
        info "No jiuwenswarm systemd unit found, skipping"
    fi
}

# 清理旧部署遗留的 Swarm 静态 Web 服务（jiuwenswarm-web，5173）。
# AgentOS 前端由管理面提供，该服务无消费方；显式选择 web 模块（调试入口）时不清理。
jiuwenswarm_retire_web_service() {
    local unit_file svc_name pidfile pid cmdline
    if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
        for unit_file in /etc/systemd/system/jiuwenswarm-web*.service; do
            [ -f "${unit_file}" ] || continue
            svc_name=$(basename "${unit_file}" .service)
            info "Retiring ${svc_name}; AgentOS does not use the Swarm static web UI"
            # disable 失败时仍删除 unit，由下面的进程清理兜底，避免 5173 继续监听。
            jiuwenswarm_disable_unit "${svc_name}" \
                || warning "Failed to disable ${svc_name}; falling back to process cleanup"
        done
        systemctl daemon-reload 2>/dev/null || true
    fi
    # 停止 nohup 模式（或 systemd 停止失败）遗留的进程。/tmp 下的 pidfile 可被任意
    # 本地用户创建、替换或仿冒：只接受属主为当前用户的普通文件，且 /proc/<pid>/cmdline
    # 确认是 jiuwenswarm-web 时才结束该 PID；其余情况只删除文件本身。
    for pidfile in /tmp/jiuwenswarm-web*.pid; do
        [ -e "${pidfile}" ] || [ -L "${pidfile}" ] || continue
        if [ ! -L "${pidfile}" ] && [ -f "${pidfile}" ] \
            && [ "$(stat -c %u "${pidfile}" 2>/dev/null)" = "${EUID}" ]; then
            pid=$(head -c 32 "${pidfile}" 2>/dev/null | tr -d '[:space:]') || pid=""
            case "${pid}" in
                ''|*[!0-9]*) ;;
                *)
                    cmdline=$(tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null) || cmdline=""
                    case "${cmdline}" in
                        *jiuwenswarm-web*) kill "${pid}" 2>/dev/null || true ;;
                    esac
                    ;;
            esac
        fi
        rm -f "${pidfile}"
    done
    pkill -f '[j]iuwenswarm-web' >/dev/null 2>&1 || true
    if pgrep -f '[j]iuwenswarm-web' >/dev/null 2>&1; then
        warning "jiuwenswarm-web is still running; stop it manually (port 5173)"
    fi
    return 0
}

jiuwenswarm_uninstall() {
    local local_host
    local_host="${BIND_IP:-$(hostname -I 2>/dev/null | awk '{print $1}')}"
    [ -z "${local_host}" ] && local_host="127.0.0.1"

    # 先停用 systemd 服务，再卸载 pip 包，避免卸载后残留 unit 文件
    jiuwenswarm_disable_systemd

    # agent-gateway：拆仓后的独立 Gateway 包一并卸载（0.1.1 起发行名 openjiuwen-agent-gateway，
    # 兼容占位期旧名 agent-gateway）；未安装的包 pip 跳过（不影响退出码）
    if "${ADX_BUSINESS_PYTHON:-python3.11}" -m pip uninstall -y jiuwenswarm openjiuwen-agent-gateway agent-gateway openjiuwen; then
        success "jiuwenswarm, agent-gateway and openjiuwen uninstalled on ${local_host}"
    else
        warning "jiuwenswarm/agent-gateway/openjiuwen not installed or failed to uninstall on ${local_host}"
    fi
}

# 只读探测本机 jiuwenswarm 运行状态
# 只检测 jiuwenswarm-gateway；静态 Web(jiuwenswarm-web) 不参与 AgentOS 服务编排
# 输出格式: jiuwenswarm|<service>|<state>|<detail>|<version>
jiuwenswarm_status() {
    local rc=0

    # 探测 jiuwenswarm 版本号：importlib.metadata 比 pip show 快约 30 倍
    local jwsw_ver="-"
    local pkg_ver
    pkg_ver=$("${ADX_BUSINESS_PYTHON:-python3.11}" -c "from importlib.metadata import version; print(version('jiuwenswarm'))" 2>/dev/null || true)
    [ -n "${pkg_ver}" ] && jwsw_ver="${pkg_ver}"

    # systemd 模式：枚举 gateway unit
    if jiuwenswarm_systemd_available; then
        local unit_file found=0
        local node_role
        node_role="$(jiuwenswarm_node_role 2>/dev/null)" || node_role=""
        for unit_file in "${JIUWENSWARM_UNIT_DIR}"/jiuwenswarm-gateway*.service; do
            [ -f "${unit_file}" ] || continue
            found=1
            local svc_name
            svc_name=$(basename "${unit_file}" .service)

            if [ "${node_role}" = standby ]; then
                echo "jiuwenswarm|${svc_name}|n/a|not ingress master"
                continue
            fi

            local state detail
            if systemctl is-active --quiet "${svc_name}" 2>/dev/null; then
                state="running"
                detail="active"
            elif systemctl is-failed --quiet "${svc_name}" 2>/dev/null; then
                state="failed"
                detail="failed"
                rc=1
            else
                state="stopped"
                detail="inactive"
            fi
            echo "jiuwenswarm|${svc_name}|${state}|${detail}|${jwsw_ver}"
        done
        if [ "${found}" -eq 1 ]; then
            return ${rc}
        fi
        # 无 unit 文件，落入进程模式
    fi

    # 进程模式：pgrep 检测 jiuwenswarm-gateway
    local gw_alive=0
    if command -v pgrep >/dev/null 2>&1; then
        if pgrep -f 'jiuwenswarm-gateway' >/dev/null 2>&1; then gw_alive=1; fi
    elif ps -ef 2>/dev/null | grep 'jiuwenswarm-gateway' | grep -v grep >/dev/null 2>&1; then
        gw_alive=1
    fi

    # gateway 状态
    if [ "${gw_alive}" -eq 1 ]; then
        echo "jiuwenswarm|jiuwenswarm-gateway|running|active|${jwsw_ver}"
    else
        echo "jiuwenswarm|jiuwenswarm-gateway|stopped|no process|${jwsw_ver}"
    fi

    return ${rc}
}
