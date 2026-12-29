#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# ============================================================
# 模块: skillscan (security_skill_scan REST service)
# 优先使用 systemd 托管；无 systemd 时回退到 nohup 后台进程。
# 钩子函数: skillscan_up / skillscan_down / skillscan_install / skillscan_uninstall / skillscan_status
# CLI: bash module.sh {up|down|install|uninstall|status}
#
# 运行配置:
#   SKILLSCAN_HOME        持久化目录（默认 ~/.agentos/skillscan）
#   SKILLSCAN_ENV_FILE    运行环境文件（默认 $SKILLSCAN_HOME/skillscan.env）
#   SKILLSCAN_LLM_CONFIG  LLM 配置（默认 $SKILLSCAN_HOME/llm_config.yaml）
#   SKILLSCAN_SRC         可选源码目录；为空时使用已安装的 security_skill_scan
#   SKILLSCAN_PYTHON      可选 Python 解释器；默认源码 .venv 或 python$PYTHON_VERSION
#   SKILLSCAN_HOST/PORT   监听地址（默认 127.0.0.1:8000；需要对外时在 env 中显式修改）
#
# 依赖: deploy/requirements.txt 中的 openjiuwen-security==0.0.3a1
#       或通过 SKILLSCAN_SRC 指向包含 src/security_skill_scan 的仓库根目录。
# ============================================================

# 直接执行 module.sh（不经 agentos.sh）时也需要这两个路径。
SCRIPT_DIR="${SCRIPT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
AGENTOS_ROOT="${AGENTOS_ROOT:-$(cd "${SCRIPT_DIR}/.." && pwd)}"

SKILLSCAN_HOME="${SKILLSCAN_HOME:-${HOME:-/root}/.agentos/skillscan}"
SKILLSCAN_ENV_FILE="${SKILLSCAN_ENV_FILE:-${SKILLSCAN_HOME}/skillscan.env}"
SKILLSCAN_LLM_CONFIG="${SKILLSCAN_LLM_CONFIG:-${SKILLSCAN_HOME}/llm_config.yaml}"
SKILLSCAN_SRC="${SKILLSCAN_SRC:-}"
SKILLSCAN_PYTHON="${SKILLSCAN_PYTHON:-}"
SKILLSCAN_HOST="${SKILLSCAN_HOST:-127.0.0.1}"
SKILLSCAN_PORT="${SKILLSCAN_PORT:-8000}"
SKILLSCAN_HEALTH_RETRIES="${SKILLSCAN_HEALTH_RETRIES:-15}"
SKILLSCAN_STOP_WAIT_RETRIES="${SKILLSCAN_STOP_WAIT_RETRIES:-10}"

SKILLSCAN_SVC="agentos-skillscan"
SKILLSCAN_UNIT="/etc/systemd/system/${SKILLSCAN_SVC}.service"
SKILLSCAN_RUN_DIR="${SKILLSCAN_RUN_DIR:-/var/run/agentos}"
SKILLSCAN_LOG_DIR="${SKILLSCAN_LOG_DIR:-/var/log/agentos}"
SKILLSCAN_PID_FILE="${SKILLSCAN_RUN_DIR}/skillscan.pid"
SKILLSCAN_LOG="${SKILLSCAN_LOG_DIR}/skillscan.log"

# ===== 日志函数兜底（agentos.sh source 时已定义，直接执行 module.sh 时需要）=====
if ! declare -F info >/dev/null 2>&1; then
    info()    { echo -e "\033[36m=== $* ===\033[0m"; }
fi
if ! declare -F success >/dev/null 2>&1; then
    success() { echo -e "\033[32m✅ $*\033[0m"; }
fi
if ! declare -F warning >/dev/null 2>&1; then
    warning() { echo -e "\033[33m⚠️  $*\033[0m"; }
fi
if ! declare -F error >/dev/null 2>&1; then
    error()   { echo -e "\033[31m❌ $*\033[0m"; exit 1; }
fi

# ===== systemd 探测 =====
_skillscan_has_systemd() {
    # 与其它模块保持一致：只判断 systemd 是否可作为 init 使用；
    # 不额外判断 /etc 可写，否则非 root 的 status/down 会误走 nohup 分支。
    command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]
}

# ===== 加载运行环境文件（可能含 API_BASE/API_KEY/MODEL_NAME）=====
# skillscan 是节点级服务，模型配置只认自己的 skillscan.env。
_skillscan_load_env() {
    # 只认 skillscan.env 中的节点级 LLM 配置；清除调用方可能残留的
    # API_*，避免误继承 jiuwenswarm 某个用户实例的模型配置。
    unset API_BASE API_KEY MODEL_NAME
    if [ -f "${SKILLSCAN_ENV_FILE}" ]; then
        # shellcheck disable=SC1090
        set -a
        . "${SKILLSCAN_ENV_FILE}"
        set +a
    fi
    # 监听地址以 skillscan.env 为准；默认只绑回环，避免默认暴露到节点网络。
    # 不使用 agentos.sh 全局推导的 BIND_IP（它在 up/init/restart 时总会设置，
    # 会让默认配置意外监听节点 IP）。
    SKILLSCAN_HOST="${SKILLSCAN_HOST:-127.0.0.1}"
    # 环境文件可以覆盖目录，派生路径需在加载后重算
    SKILLSCAN_RUN_DIR="${SKILLSCAN_RUN_DIR:-/var/run/agentos}"
    SKILLSCAN_LOG_DIR="${SKILLSCAN_LOG_DIR:-/var/log/agentos}"
    SKILLSCAN_PID_FILE="${SKILLSCAN_RUN_DIR}/skillscan.pid"
    SKILLSCAN_LOG="${SKILLSCAN_LOG_DIR}/skillscan.log"
}

# ===== 解析 Python 解释器 =====
_skillscan_python() {
    if [ -n "${SKILLSCAN_PYTHON}" ]; then
        if [ -x "${SKILLSCAN_PYTHON}" ]; then
            echo "${SKILLSCAN_PYTHON}"
            return 0
        fi
        if command -v "${SKILLSCAN_PYTHON}" >/dev/null 2>&1; then
            command -v "${SKILLSCAN_PYTHON}"
            return 0
        fi
        return 1
    fi
    if [ -n "${SKILLSCAN_SRC}" ] && [ -x "${SKILLSCAN_SRC}/.venv/bin/python" ]; then
        echo "${SKILLSCAN_SRC}/.venv/bin/python"
        return 0
    fi
    command -v "python${PYTHON_VERSION:-3.11}" 2>/dev/null \
        || command -v python3 2>/dev/null \
        || return 1
}

# ===== 源码模式的 PYTHONPATH =====
# 无源码时输出空串并显式返回 0：调用点常是裸赋值，不能让
# 命令替换的非零返回码在 agentos.sh 的 set -e 子 shell 中触发退出。
_skillscan_pythonpath() {
    if [ -n "${SKILLSCAN_SRC}" ]; then
        echo "${SKILLSCAN_SRC}/src"
    fi
    return 0
}

# ===== 健康检查地址：0.0.0.0/:: 时探测回环，IPv6 字面量加方括号 =====
_skillscan_health_host() {
    local host="${SKILLSCAN_HOST}"
    case "${host}" in
        0.0.0.0|::|"[::]") host="127.0.0.1" ;;
        \[*\]) ;;
        *:*) host="[${host}]" ;;
    esac
    echo "${host}"
}

# ===== 模型连通性探测（只告警，不阻断）=====
# skillscan 的 LLM 阶段把调用失败降级为 warning，扫描仍会返回 completed/none；
# 端点/密钥/模型名写错时上层会误以为“扫描通过”。启动时探一次，尽早暴露配置错误。
_skillscan_check_llm() {
    [ -n "${API_BASE:-}" ] || return 0
    local url="${API_BASE%/}" code
    local key="${API_KEY:-}" model="${MODEL_NAME:-}"
    case "${url}" in
        */chat/completions) ;;
        *) url="${url}/chat/completions" ;;
    esac
    command -v curl >/dev/null 2>&1 || return 0
    # 密钥经 curl 配置文件走 stdin（-K -），避免出现在进程 argv 里被 ps 读取。
    # 传输失败（拒绝/超时/DNS/TLS）的退出码非 0，用 || code=000 保证 set -e 下
    # 只走告警分支，不会把已经 healthy 的 up 变成失败。
    key="${key//\\/\\\\}"
    key="${key//\"/\\\"}"
    model="${model//\\/\\\\}"
    model="${model//\"/\\\"}"
    code=$(curl -s -o /dev/null -w '%{http_code}' --noproxy '*' -m 10 -K - "${url}" 2>/dev/null <<EOF
header = "Content-Type: application/json"
header = "Authorization: Bearer ${key}"
data = "{\"model\":\"${model}\",\"messages\":[{\"role\":\"user\",\"content\":\"ping\"}],\"max_tokens\":1}"
EOF
) || code="000"
    code="${code:-000}"
    case "${code}" in
        2*) ;;
        *)
            warning "LLM endpoint ${url} returned HTTP ${code}; skillscan degrades LLM-stage failures to warnings, so scans will report completed/none — check API_BASE/API_KEY/MODEL_NAME"
            ;;
    esac
    return 0
}

# ===== 监听非回环时提示无认证风险 =====
# 该 REST 服务没有内置认证（SCANNER_AGENTOS_AUTH_TOKEN 仅是调用方约定，服务端不校验），
# 绑定 docker 网桥/0.0.0.0 后同宿主机任意容器都能调用 /scans 消耗节点模型额度。
_skillscan_warn_if_exposed() {
    case "${SKILLSCAN_HOST}" in
        127.0.0.1|localhost|::1|"[::1]") return 0 ;;
    esac
    warning "skillscan listens on ${SKILLSCAN_HOST}:${SKILLSCAN_PORT} without authentication;" \
        "restrict access (firewall by container IP or an authenticating reverse proxy)"
    return 0
}

# ===== 等待 /health 就绪 =====
_skillscan_wait_healthy() {
    local host i
    host=$(_skillscan_health_host)
    for i in $(seq 1 "${SKILLSCAN_HEALTH_RETRIES}"); do
        if curl -sf --noproxy '*' --connect-timeout 2 --max-time 3 -o /dev/null \
            "http://${host}:${SKILLSCAN_PORT}/health" 2>/dev/null; then
            return 0
        fi
        sleep 1
    done
    return 1
}

# ===== 生成 LLM 配置模板（已存在则保留）=====
_skillscan_write_llm_config() {
    if [ -f "${SKILLSCAN_LLM_CONFIG}" ]; then
        return 0
    fi
    local old_umask
    old_umask=$(umask)
    umask 077
    cat > "${SKILLSCAN_LLM_CONFIG}" <<'EOF'
# AgentOS skillscan LLM config. Values are expanded from the process
# environment (see $SKILLSCAN_HOME/skillscan.env).
base_url: ${API_BASE:-}
api_key: ${API_KEY:-}
model: ${MODEL_NAME:-}
max_concurrency: 1
timeout_seconds: 180
EOF
    umask "${old_umask}"
    chmod 600 "${SKILLSCAN_LLM_CONFIG}" 2>/dev/null || true
    warning "Created LLM config template: ${SKILLSCAN_LLM_CONFIG}; set API_BASE/API_KEY/MODEL_NAME in ${SKILLSCAN_ENV_FILE}"
}

# ===== 生成运行环境文件模板（已存在则保留）=====
_skillscan_write_env_template() {
    if [ -f "${SKILLSCAN_ENV_FILE}" ]; then
        return 0
    fi
    local old_umask
    old_umask=$(umask)
    umask 077
    cat > "${SKILLSCAN_ENV_FILE}" <<EOF
# AgentOS skillscan runtime environment (mode 600).
# 监听地址/端口；默认 127.0.0.1:8000，需要对外时显式修改这里。
# 同机 Docker 容器（MindAgent-Manager 的 skillhub）需要访问时，填容器里
# host.docker.internal 解析到的那个网关地址（compose 自建网络的网关，随项目/网段而变，
# 通常是 172.x.0.1）；docker0 的 172.17.0.1 只在容器用默认 bridge 时才对。
# 也可用 0.0.0.0，但该 REST 服务无内置认证，必须配合防火墙/反向代理。
SKILLSCAN_HOST=${SKILLSCAN_HOST}
SKILLSCAN_PORT=${SKILLSCAN_PORT}
# 可选：使用源码模式时指向 security_skill_scan 的仓库根目录。
# SKILLSCAN_SRC=/path/to/agentos_skill_scan
# LLM 凭据：节点级配置，由管理员填写，直接指向 vLLM/SGLang/任意 OpenAI 兼容服务。
# 不读取 jiuwenswarm 的用户实例配置（每个用户可能有不同模型）。
# API_BASE 必须写到 OpenAI 兼容入口的 /v1（或服务自定义的 base path），
# 服务端会在其后拼 /chat/completions，不要直接填完整端点。
# API_BASE=http://127.0.0.1:8000/v1
# API_KEY=
# MODEL_NAME=
EOF
    umask "${old_umask}"
    chmod 600 "${SKILLSCAN_ENV_FILE}" 2>/dev/null || true
    info "Created skillscan environment template: ${SKILLSCAN_ENV_FILE}"
}

# ===== 写 systemd unit =====
_skillscan_write_unit() {
    local py="$1" pp="$2" py_path_line=""
    if [ -n "${pp}" ]; then
        py_path_line="Environment=PYTHONPATH=${pp}"
    fi

    cat > "${SKILLSCAN_UNIT}" <<EOF
[Unit]
Description=AgentOS Skill Scan Service
After=network.target
[Service]
Type=simple
WorkingDirectory=${SKILLSCAN_HOME}
NoNewPrivileges=true
PrivateTmp=true
EnvironmentFile=-${SKILLSCAN_ENV_FILE}
Environment=SECURITY_SKILL_SCAN_LLM_CONFIG=${SKILLSCAN_LLM_CONFIG}
${py_path_line}
ExecStart=${py} -m uvicorn security_skill_scan.api:create_app --factory --host ${SKILLSCAN_HOST} --port ${SKILLSCAN_PORT} --workers 1
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload 2>/dev/null || true
}

# ===== nohup 启动 =====
_skillscan_start_bg() {
    local py="$1" pp="$2"
    info "Starting skillscan (nohup)..."
    (
        _skillscan_load_env
        export SECURITY_SKILL_SCAN_LLM_CONFIG="${SKILLSCAN_LLM_CONFIG}"
        if [ -n "${pp}" ]; then
            export PYTHONPATH="${pp}"
        fi
        cd "${SKILLSCAN_HOME}" || exit 1
        nohup "${py}" -m uvicorn security_skill_scan.api:create_app \
            --factory --host "${SKILLSCAN_HOST}" --port "${SKILLSCAN_PORT}" --workers 1 \
            >>"${SKILLSCAN_LOG}" 2>&1 &
        echo $! >"${SKILLSCAN_PID_FILE}"
    )
}

# ===== nohup 停止 =====
_skillscan_stop_bg() {
    local pid="" i
    if [ -f "${SKILLSCAN_PID_FILE}" ]; then
        pid=$(cat "${SKILLSCAN_PID_FILE}" 2>/dev/null || true)
    fi
    if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
        # PID 可能被复用：先确认命令行确实是 skillscan，避免误杀其它进程
        if [ -r "/proc/${pid}/cmdline" ]; then
            local cmdline
            cmdline=$(tr '\0' ' ' <"/proc/${pid}/cmdline" 2>/dev/null || true)
            case "${cmdline}" in
                *security_skill_scan*) ;;
                *)
                    warning "pid ${pid} does not look like skillscan; refusing to kill"
                    rm -f "${SKILLSCAN_PID_FILE}"
                    return 0
                    ;;
            esac
        fi
        kill "${pid}" 2>/dev/null || true
        for i in $(seq 1 "${SKILLSCAN_STOP_WAIT_RETRIES}"); do
            kill -0 "${pid}" 2>/dev/null || break
            sleep 1
        done
        if kill -0 "${pid}" 2>/dev/null; then
            warning "skillscan did not exit on SIGTERM, sending SIGKILL"
            kill -9 "${pid}" 2>/dev/null || true
        fi
        success "skillscan stopped (pid ${pid})"
    else
        warning "skillscan not running"
    fi
    rm -f "${SKILLSCAN_PID_FILE}"
}

# ===== nohup 日志轮转（systemd 模式走 journald）=====
_skillscan_write_logrotate() {
    local conf="/etc/logrotate.d/agentos-skillscan"
    [ -d /etc/logrotate.d ] || return 0
    if [ ! -w /etc/logrotate.d ]; then
        warning "Cannot write ${conf} (permission denied); configure log rotation for ${SKILLSCAN_LOG} manually"
        return 0
    fi
    cat > "${conf}" <<EOF
${SKILLSCAN_LOG} {
    daily
    rotate 7
    missingok
    notifempty
    compress
    copytruncate
}
EOF
    success "logrotate installed: ${conf}"
}

# ===== install: 校验运行环境，准备目录/配置/systemd unit =====
skillscan_install() {
    _skillscan_load_env
    mkdir -p "${SKILLSCAN_HOME}" "${SKILLSCAN_RUN_DIR}" "${SKILLSCAN_LOG_DIR}"
    _skillscan_write_llm_config
    _skillscan_write_env_template
    _skillscan_warn_if_exposed

    local py pp
    py=$(_skillscan_python) || error "Python interpreter not found; set SKILLSCAN_PYTHON or install python${PYTHON_VERSION:-3.11}"
    pp=$(_skillscan_pythonpath)

    info "Checking security_skill_scan import with: ${py}"
    if [ -n "${pp}" ]; then
        PYTHONPATH="${pp}${PYTHONPATH:+:${PYTHONPATH}}" "${py}" -c "import security_skill_scan" \
            || error "security_skill_scan not importable from ${SKILLSCAN_SRC}; check SKILLSCAN_SRC"
    elif ! "${py}" -c "import security_skill_scan" 2>/dev/null; then
        # 未安装时优先使用 agentos 包内自带的聚合 wheel（与其它模块的 install 行为一致）
        local whl
        # 没有匹配 wheel 时 ls 返回 2；加 || true 防止 set -e + pipefail 提前中止，
        # 让下面的可操作错误提示能够输出。
        whl=$(ls "${AGENTOS_ROOT}"/openjiuwen_security-0.0.3a1-*.whl 2>/dev/null | sort -V | tail -n1 || true)
        if [ -n "${whl}" ]; then
            info "Installing $(basename "${whl}")"
            "${py}" -m pip install "${whl}" --quiet \
                || error "Failed to install ${whl}"
        else
            error "security_skill_scan not importable; install openjiuwen-security==0.0.3a1 or place its wheel in ${AGENTOS_ROOT}"
        fi
    fi

    if [ -z "${API_BASE:-}" ] || [ -z "${API_KEY:-}" ] || [ -z "${MODEL_NAME:-}" ]; then
        warning "API_BASE/API_KEY/MODEL_NAME not all set in ${SKILLSCAN_ENV_FILE}; scans will fail until configured"
    fi

    if _skillscan_has_systemd; then
        _skillscan_write_unit "${py}" "${pp}"
        systemctl enable "${SKILLSCAN_SVC}" >/dev/null 2>&1 || true
        success "skillscan installed (systemd: ${SKILLSCAN_UNIT})"
    else
        _skillscan_write_logrotate
        success "skillscan installed (nohup mode; home: ${SKILLSCAN_HOME})"
    fi
}

# ===== up: 启动服务并做 /health 检查 =====
skillscan_up() {
    _skillscan_load_env
    mkdir -p "${SKILLSCAN_HOME}" "${SKILLSCAN_RUN_DIR}" "${SKILLSCAN_LOG_DIR}"
    _skillscan_write_llm_config
    _skillscan_warn_if_exposed

    local py pp host
    py=$(_skillscan_python) || error "Python interpreter not found"
    pp=$(_skillscan_pythonpath)
    host=$(_skillscan_health_host)

    if [ -z "${API_BASE:-}" ] || [ -z "${API_KEY:-}" ] || [ -z "${MODEL_NAME:-}" ]; then
        warning "LLM config incomplete (API_BASE/API_KEY/MODEL_NAME); set them in ${SKILLSCAN_ENV_FILE} (scans fail until then)"
    fi

    command -v curl >/dev/null 2>&1 || error "curl not found (required for health check)"

    if _skillscan_has_systemd; then
        if systemctl is-active --quiet "${SKILLSCAN_SVC}"; then
            warning "skillscan already running; run 'down' first to restart"
            return 0
        fi
        [ -f "${SKILLSCAN_UNIT}" ] || error "skillscan unit not found; run 'install' first"
        # 按当前 host/port 重建 unit，避免 install 时的地址固化导致
        # env 修改或 --ip 变更后监听地址与健康检查不一致。
        _skillscan_write_unit "${py}" "${pp}"
        systemctl start "${SKILLSCAN_SVC}" || error "Failed to start ${SKILLSCAN_SVC}"
        if _skillscan_wait_healthy; then
            _skillscan_check_llm
            success "skillscan up on http://${host}:${SKILLSCAN_PORT}"
        else
            error "skillscan not healthy in ${SKILLSCAN_HEALTH_RETRIES}s, see: journalctl -u ${SKILLSCAN_SVC}"
        fi
    else
        if [ -f "${SKILLSCAN_PID_FILE}" ] && kill -0 "$(cat "${SKILLSCAN_PID_FILE}" 2>/dev/null)" 2>/dev/null; then
            warning "skillscan already running; run 'down' first to restart"
            return 0
        fi
        _skillscan_start_bg "${py}" "${pp}"
        if _skillscan_wait_healthy; then
            _skillscan_check_llm
            success "skillscan up on http://${host}:${SKILLSCAN_PORT}"
        else
            error "skillscan not healthy in ${SKILLSCAN_HEALTH_RETRIES}s, see: ${SKILLSCAN_LOG}"
        fi
    fi
}

# ===== down: 停止服务（不禁用开机自启动）=====
skillscan_down() {
    _skillscan_load_env
    if _skillscan_has_systemd; then
        systemctl stop "${SKILLSCAN_SVC}" 2>/dev/null \
            && success "skillscan stopped" || warning "skillscan not running"
    else
        _skillscan_stop_bg
    fi
}

# ===== uninstall: 停服务 + 清理 unit/运行目录（保留配置与凭据）=====
skillscan_uninstall() {
    _skillscan_load_env
    if _skillscan_has_systemd; then
        systemctl disable --now "${SKILLSCAN_SVC}" 2>/dev/null || true
        rm -f "${SKILLSCAN_UNIT}"
        systemctl reset-failed "${SKILLSCAN_SVC}" 2>/dev/null || true
        systemctl daemon-reload 2>/dev/null || true
    else
        _skillscan_stop_bg
        # 只清理本模块 pid；/var/run/agentos 由 agent-gateway 等模块共享
        rm -f "${SKILLSCAN_PID_FILE}"
    fi
    info "Kept ${SKILLSCAN_HOME} (config and credentials)"
    success "skillscan uninstalled"
}

# ===== status: 只读探测进程态 + HTTP 健康检查 =====
# 输出格式: skillscan|<service>|<state>|<detail>|<version>
skillscan_status() {
    _skillscan_load_env
    local svc="${SKILLSCAN_SVC}.service" py version="-" proc_alive=0 host
    py=$(_skillscan_python) || py=""
    host=$(_skillscan_health_host)

    if [ -n "${py}" ]; then
        local dist="openjiuwen-security"
        [ -n "${SKILLSCAN_SRC}" ] && dist="security-skill-scan"
        version=$("${py}" -c "from importlib.metadata import version; print(version('${dist}'))" 2>/dev/null || true)
        [ -n "${version}" ] || version="-"
    fi

    if _skillscan_has_systemd; then
        [ -f "${SKILLSCAN_UNIT}" ] || { echo "skillscan|${svc}|stopped|unit not found|${version}"; return 0; }
        if systemctl is-failed --quiet "${SKILLSCAN_SVC}" 2>/dev/null; then
            echo "skillscan|${svc}|failed|unit failed|${version}"
            return 1
        fi
        if systemctl is-active --quiet "${SKILLSCAN_SVC}"; then
            proc_alive=1
        fi
    else
        if [ -f "${SKILLSCAN_PID_FILE}" ] && kill -0 "$(cat "${SKILLSCAN_PID_FILE}" 2>/dev/null)" 2>/dev/null; then
            proc_alive=1
        fi
    fi

    if [ "${proc_alive}" -eq 1 ]; then
        if command -v curl >/dev/null 2>&1; then
            if curl -sf --noproxy '*' --connect-timeout 2 --max-time 3 -o /dev/null \
                "http://${host}:${SKILLSCAN_PORT}/health" 2>/dev/null; then
                echo "skillscan|${svc}|running|http://${host}:${SKILLSCAN_PORT}|${version}"
                return 0
            fi
            echo "skillscan|${svc}|failed|process alive, health check failed|${version}"
            return 1
        fi
        echo "skillscan|${svc}|running|process alive, health check skipped|${version}"
        return 0
    fi

    if _skillscan_has_systemd; then
        echo "skillscan|${svc}|stopped|unit inactive|${version}"
    elif [ -f "${SKILLSCAN_PID_FILE}" ]; then
        echo "skillscan|${svc}|stopped|stale pidfile|${version}"
    else
        echo "skillscan|${svc}|stopped|no pidfile|${version}"
    fi
    return 0
}

# ===== CLI 入口（source 加载时只定义函数）=====
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    case "${1:-}" in
        up)        skillscan_up ;;
        down)      skillscan_down ;;
        install)   skillscan_install ;;
        uninstall) skillscan_uninstall ;;
        status)    skillscan_status ;;
        *)
            echo "usage: $0 {up|down|install|uninstall|status}" >&2
            exit 2
            ;;
    esac
fi
