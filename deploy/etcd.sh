#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
set -euo >/dev/null 2>&1

# ============================================================
# agentos-etcd 独立启停脚本
#
# 从 agent-runtime（openyuanrong）的部署脚本中拆出，单独管理 etcd unit 生命周期。
#   - 仅 etcd_nodes 节点生成并启动 agentos-etcd.service
#   - 角色推导读取 ~/.agentos/deploy/config.yaml（由 deploy/scripts/config.py 解析）
#   - 优先使用发布包安装的独立 etcd；兼容已有部署的 yr 包路径
#
# 用法:
#   ./etcd.sh up [--etcd-inherit-node <IP>]   # 生成并启动 etcd unit（非 etcd 节点跳过；可指定数据继承节点）
#                                       # 已有数据 peer scheme 与 certificate_path 目标不一致时自动迁移
#   ./etcd.sh down    # 停止并删除 etcd unit（保留 /var/lib/agentos/etcd 数据）
#   ./etcd.sh check   # 探测 etcd 集群是否可达（供 agentos.sh up 前置检查）
#   ./etcd.sh clean   # 清理 etcd 数据（危险操作，需交互确认；不用于 scheme 切换）
# ============================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ===== 独立 etcd 安装根目录 =====
# install 时会把用户选择的 AGENTOS_ETCD_ROOT 持久化到 /etc/agentos/etcd-root
# 与 ~/.agentos/etcd-root；init/deinit/status 是独立进程，必须复用该值，
# 否则自定义安装目录会被静默回退到 /opt/agentos/etcd 或 yr 包内 etcd。
_agentos_etcd_resolve_root() {
    local root="${AGENTOS_ETCD_ROOT:-}" file
    if [ -z "${root}" ]; then
        for file in /etc/agentos/etcd-root "${HOME:-/root}/.agentos/etcd-root"; do
            if [ -r "${file}" ]; then
                root="$(cat "${file}")"
                if [ -n "${root}" ]; then
                    break
                fi
            fi
        done
    fi
    printf '%s' "${root:-/opt/agentos/etcd}"
}
AGENTOS_ETCD_ROOT="$(_agentos_etcd_resolve_root)"
export AGENTOS_ETCD_ROOT

PYTHON_VERSION="${PYTHON_VERSION:-3.11}"
AGENT_RUNTIME_CONFIG_PY="${SCRIPT_DIR}/scripts/config.py"
AGENT_RUNTIME_ETCD_SVC="agentos-etcd"
AGENT_RUNTIME_ETCD_UNIT="/etc/systemd/system/${AGENT_RUNTIME_ETCD_SVC}.service"
AGENT_RUNTIME_ETCD_DATA_DIR="/var/lib/agentos/etcd"
# 旧版本曾把 common 证书复制到这里供开机自启引用。现在 unit 不再开机自启，
# 私钥只允许留在 tmpfs；保留该路径仅用于 down/clean 清理历史残留副本。
AGENT_RUNTIME_ETCD_TLS_DIR="/etc/agentos/etcd-tls"
# bootstrap 成功后记录实际使用的 peer URL scheme（http/https）。
# member/ 内的 peer URL 启动后固化，scheme 切换会改变 --initial-advertise-peer-urls，
# etcd 可能拒绝复用旧数据；用该标记区分“本来就用 https bootstrap 的数据”与明文旧数据。
# 标记缺失按来源未知处理，启动前从 backend 成员表核实原协议；与目标 scheme 不一致时自动迁移。
# 使用非隐藏文件名，确保 ./etcd.sh clean 的 rm -rf "${DATA_DIR}"/* 能一并清除。
AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE="${AGENT_RUNTIME_ETCD_DATA_DIR}/agentos-peer-scheme"
ETCD_PEER_SCRIPT="${SCRIPT_DIR}/scripts/etcd_peer.py"
ETCD_PEER_RUNNER="/usr/local/libexec/agentos/etcd_peer.py"
ETCD_MIGRATING=0
YR_ETCD_CLIENT_PORT="${YR_ETCD_CLIENT_PORT:-32379}"
YR_HEALTH_CHECK_RETRIES="${YR_HEALTH_CHECK_RETRIES:-30}"

# ===== etcd 数据继承 =====
# 全集群 uninstall 后重新部署时，老数据节点按旧 WAL 恢复；新增空节点若仍用 state=new
# 会自举出另一个空集群（cluster-id 不同，互不合并），表现为 etcd 数据丢失。
# --etcd-inherit-node 指定“数据继承节点”：空数据节点从该节点所在集群加入（state=existing），
# 而不是新建集群。未指定时保持原有行为（有 member/ 用 existing，空数据用 new）。
ETCD_INHERIT_NODE=""
ETCD_STARTUP_STATE_OVERRIDE=""
ETCD_STARTUP_INITIAL_CLUSTER_OVERRIDE=""
ETCD_STARTUP_JOINED=0
ETCD_EXPECTED_CLUSTER_ID=""
ETCD_DISCOVERED_CLUSTER_ID=""
ETCD_DISCOVERED_MEMBERS_FILE=""
# 发现阶段第一个成功响应 /members 的 peer IP；用于探测该集群是否已经形成
# （peer /version 的 etcdcluster 是否已决定）。
ETCD_DISCOVERED_PEER=""
ETCD_JOIN_WAIT_SECONDS="${ETCD_JOIN_WAIT_SECONDS:-300}"
ETCD_JOIN_RETRY_SECONDS="${ETCD_JOIN_RETRY_SECONDS:-3}"
ETCD_INHERIT_WAIT_SECONDS="${ETCD_INHERIT_WAIT_SECONDS:-10}"

# ===== 日志函数 =====
info()    { echo -e "\033[36m=== $@ ===\033[0m"; }
success() { echo -e "\033[32m✅ $@\033[0m"; }
warning() { echo -e "\033[33m⚠️  $@\033[0m"; }
error()   { echo -e "\033[31m❌ $@\033[0m"; exit 1; }

# ===== 检测 systemd 是否可用 =====
_yr_has_systemd() {
    command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]
}

# ===== 定位 python 解释器 =====
_yr_python() {
    command -v "python${PYTHON_VERSION}" 2>/dev/null || command -v python3 2>/dev/null \
        || error "python not found (need python${PYTHON_VERSION} or python3)"
}

# ===== config.py 封装：角色推导 =====
# BIND_IP 非空时传 --ip 给 config.py，使 config.py 的 local-ip 探测与本脚本一致
_yr_cfg() {
    if [ -n "${BIND_IP:-}" ]; then
        "$(_yr_python)" "${AGENT_RUNTIME_CONFIG_PY}" --ip "${BIND_IP}" "$@"
    else
        "$(_yr_python)" "${AGENT_RUNTIME_CONFIG_PY}" "$@"
    fi
}

# ===== etcd TLS =====
# 严格模式（security.certificate_path 非空）下使用 common 档位：
#   --cert-file/--key-file/--trusted-ca-file + client-cert-auth
#   --peer-cert-file/--peer-key-file/--peer-trusted-ca-file + peer-client-cert-auth
# 证书路径由 security_certs.py prepare 落到运行目录，agentos.sh init 会导出
# AGENTOS_CERT_*；standalone 执行时回落到 material.env。
ETCD_TLS_ENABLED=0
ETCD_TLS_CA=""
ETCD_TLS_CERT=""
ETCD_TLS_KEY=""
ETCD_CLIENT_SCHEME="http"
_ETCD_CTL_ARGS=()

# $1=0 时为只读 status 探测：材料缺失返回非零并复位变量，而不是 exit。
_etcd_tls_material() {
    local fatal="${1:-1}"
    ETCD_TLS_ENABLED=0
    ETCD_TLS_CA=""
    ETCD_TLS_CERT=""
    ETCD_TLS_KEY=""
    ETCD_CLIENT_SCHEME="http"
    _ETCD_CTL_ARGS=()

    local cert_path runtime envfile
    cert_path=$(_yr_cfg security-certificate-path 2>/dev/null || true)
    [ -n "${cert_path}" ] || return 0

    ETCD_TLS_ENABLED=1
    if [ -n "${AGENTOS_CERT_COMMON_CERT:-}" ] \
        && [ -n "${AGENTOS_CERT_COMMON_KEY:-}" ] \
        && [ -n "${AGENTOS_CERT_CA:-}" ]; then
        ETCD_TLS_CA="${AGENTOS_CERT_CA}"
        ETCD_TLS_CERT="${AGENTOS_CERT_COMMON_CERT}"
        ETCD_TLS_KEY="${AGENTOS_CERT_COMMON_KEY}"
    else
        runtime="${AGENTOS_CERT_RUNTIME_DIR:-/run/agentos/certs}"
        envfile="${runtime}/material.env"
        if [ -f "${envfile}" ]; then
            set -a
            # shellcheck source=/dev/null
            . "${envfile}"
            set +a
        fi
        ETCD_TLS_CA="${AGENTOS_CERT_CA:-}"
        ETCD_TLS_CERT="${AGENTOS_CERT_COMMON_CERT:-}"
        ETCD_TLS_KEY="${AGENTOS_CERT_COMMON_KEY:-}"
    fi

    # 不提供持久磁盘 fallback：unit 开机自启，明文私钥只允许来自开机重建的 tmpfs 副本。

    local file
    for file in "${ETCD_TLS_CA}" "${ETCD_TLS_CERT}" "${ETCD_TLS_KEY}"; do
        if [ -z "${file}" ] || [ ! -r "${file}" ]; then
            if [ "${fatal}" = "0" ]; then
                # 只读调用方（status）据返回值输出 failed，避免 error() 让整行状态消失。
                ETCD_TLS_ENABLED=0
                ETCD_TLS_CA=""
                ETCD_TLS_CERT=""
                ETCD_TLS_KEY=""
                ETCD_CLIENT_SCHEME="http"
                _ETCD_CTL_ARGS=()
                return 1
            fi
            error "strict mode enabled but common certificate material is missing (ca/cert/key); run './agentos.sh init' first"
        fi
    done
    ETCD_CLIENT_SCHEME="https"
    _ETCD_CTL_ARGS=(--cacert "${ETCD_TLS_CA}" --cert "${ETCD_TLS_CERT}" --key "${ETCD_TLS_KEY}")
}

# 明文私钥只允许停留在部署侧 tmpfs（AGENTOS_CERT_RUNTIME_DIR），不落磁盘。
_etcd_stage_tls_material() {
    # 私钥只允许保存在 tmpfs；清理旧版本可能落盘的持久副本。
    rm -f \
        "${AGENT_RUNTIME_ETCD_TLS_DIR}/ca.crt" \
        "${AGENT_RUNTIME_ETCD_TLS_DIR}/server.crt" \
        "${AGENT_RUNTIME_ETCD_TLS_DIR}/server.key" 2>/dev/null || true
    # 降权：unit 以 agentos 用户运行，启用 TLS 时材料按组只读授权（幂等，仅已启用时执行）。
    # 契约（deploy/README.zh.md 证书运行目录）：不得交出属主——0600 私钥 chown 给 agentos
    # 会同时交出写/替换权（common 档位私钥为 etcd/redis/workspace 共享），构成 agentos
    # 反噬节点 TLS 身份的提权面；且只 chown 叶子文件无效，沿途目录 0700 root 会挡路径
    # 穿越。统一方案：沿途目录 root:agentos 0750（可穿越、组不可写），材料文件
    # root:agentos 0640（组只读），保持 root 属主持写权
    if [ "${ETCD_TLS_ENABLED}" = "1" ]; then
        local _tls_file _tls_parent
        for _tls_file in "${ETCD_TLS_CA}" "${ETCD_TLS_CERT}" "${ETCD_TLS_KEY}"; do
            [ -n "${_tls_file}" ] && [ -f "${_tls_file}" ] || continue
            _tls_parent="$(dirname "${_tls_file}")"
            while [ "${_tls_parent}" != "/" ] && [ "${_tls_parent}" != "." ]; do
                case "${_tls_parent}" in
                    /run|/run/agentos) break ;;
                esac
                chgrp agentos "${_tls_parent}" 2>/dev/null \
                    && chmod 0750 "${_tls_parent}" 2>/dev/null || true
                _tls_parent="$(dirname "${_tls_parent}")"
            done
            chgrp agentos "${_tls_file}" 2>/dev/null \
                && chmod 0640 "${_tls_file}" 2>/dev/null || true
        done
    fi
}

# 将通配地址替换为具体本机/节点地址（兼容 etcd_nodes: ["0.0.0.0"] 的单机调试配置）。
_etcd_concrete_address() {
    local ip="$1" candidate
    case "${ip}" in
        0.0.0.0|::|\[::\]) ;;
        *) printf '%s' "${ip}"; return 0 ;;
    esac
    candidate="${BIND_IP:-}"
    if [ -z "${candidate}" ]; then
        candidate=$(_yr_cfg local-ip 2>/dev/null || true)
    fi
    [ -n "${candidate}" ] || return 1
    case "${candidate}" in
        0.0.0.0|::|\[::\]) return 1 ;;
    esac
    printf '%s' "${candidate}"
}

# ===== etcd TLS 最低版本/安全套件（Go TLS 名称）=====
ETCD_TLS_CIPHER_SUITES="TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384,TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256,TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256"

# 单节点可达性探测：只验证 client 端口 TCP 连通，不要求 quorum。
# 明文与 TLS 统一使用同一口径：init/up 逐台启动、部分节点尚未起来时，
# 需要 quorum 的 endpoint health 会把“端口已监听但集群未凑齐”误判为不可达。
_etcd_port_open() {
    local node="$1"
    node=$(_etcd_concrete_address "${node}" 2>/dev/null || printf '%s' "${node}")
    timeout 3 bash -c "exec 3<>/dev/tcp/${node}/${YR_ETCD_CLIENT_PORT}" 2>/dev/null
}

# ===== 定位 etcd（显式路径 → 独立安装 → 旧版 yr 包） =====
_yr_etcd_bin_path() {
    local bin_path yr_pkg
    if [ -n "${ETCD_BIN_PATH:-}" ]; then
        [ -x "${ETCD_BIN_PATH}" ] || return 1
        echo "${ETCD_BIN_PATH}"
        return 0
    fi
    bin_path="${AGENTOS_ETCD_ROOT:-/opt/agentos/etcd}/current/bin/etcd"
    if [ -x "${bin_path}" ]; then
        echo "${bin_path}"
        return 0
    fi

    if command -v yr >/dev/null 2>&1; then
        bin_path=$(yr config dump 2>/dev/null \
            | grep -E "bin_path" \
            | grep -i "etcd" \
            | head -n1 \
            | sed -E 's/.*bin_path[[:space:]]*[:=][[:space:]]*"?([^",}]+)"?.*/\1/' \
            | tr -d '[:space:]')
        if [ -n "${bin_path}" ] && [ -x "${bin_path}" ]; then
            echo "${bin_path}"
            return 0
        fi
    fi

    yr_pkg=$("$(_yr_python)" -c "import yr, os; print(os.path.dirname(yr.__file__))" 2>/dev/null)
    if [ -n "${yr_pkg}" ] && [ -x "${yr_pkg}/third_party/etcd/etcd" ]; then
        echo "${yr_pkg}/third_party/etcd/etcd"
        return 0
    fi

    # 最后兜底：系统 PATH 中的 etcd（与 install 侧口径统一；版本兼容性由环境保证）
    if command -v etcd >/dev/null 2>&1; then
        command -v etcd
        return 0
    fi

    return 1
}

# ===== 定位 etcdctl 二进制 =====
# 优先显式 ETCDCTL_PATH，再使用服务二进制同目录的配套 etcdctl，最后回退 PATH/yr。
_yr_etcdctl_path() {
    local etcd_bin etcdctl_path yr_pkg

    if [ -n "${ETCDCTL_PATH:-}" ]; then
        [ -x "${ETCDCTL_PATH}" ] || return 1
        echo "${ETCDCTL_PATH}"
        return 0
    fi

    etcd_bin=$(_yr_etcd_bin_path 2>/dev/null) || true
    if [ -n "${etcd_bin}" ]; then
        etcdctl_path="${etcd_bin%/*}/etcdctl"
        if [ -x "${etcdctl_path}" ]; then
            echo "${etcdctl_path}"
            return 0
        fi
    fi

    if command -v etcdctl >/dev/null 2>&1; then
        command -v etcdctl
        return 0
    fi

    yr_pkg=$("$(_yr_python)" -c "import yr, os; print(os.path.dirname(yr.__file__))" 2>/dev/null)
    if [ -n "${yr_pkg}" ] && [ -x "${yr_pkg}/third_party/etcd/etcdctl" ]; then
        echo "${yr_pkg}/third_party/etcd/etcdctl"
        return 0
    fi

    return 1
}

# ===== up 参数与数据继承/加入发现 =====
_etcd_up_usage() {
    cat << EOF
Usage: ./$(basename "$0") up [--etcd-inherit-node <IP>]
  生成并启动 ${AGENT_RUNTIME_ETCD_SVC}.service（非 etcd 节点跳过）。
  有 member/ 数据时用 --initial-cluster-state existing 从 WAL 恢复；空数据默认 new 自举。
  --etcd-inherit-node <IP>  指定数据继承节点（值必须属于 etcd_nodes）。
                            全集群重建/拓扑变更时，所有 etcd 节点传同一个值；
                            空数据节点会从该节点所在集群加入，而不是新建空集群。
                            未指定时保持原有行为（空数据节点按 new 自举）。
  -h, --help                显示本帮助
EOF
}

# 解析 up 的参数。必须在任何 systemd/config 检查之前调用，保证非法参数尽早失败。
_etcd_parse_up_args() {
    local seen_inherit=0 arg value
    while [ $# -gt 0 ]; do
        arg="$1"
        case "${arg}" in
            -h|--help)
                _etcd_up_usage
                exit 0
                ;;
            --etcd-inherit-node)
                if [ "${seen_inherit}" -eq 1 ]; then
                    _etcd_up_usage >&2
                    error "--etcd-inherit-node specified more than once"
                fi
                if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
                    _etcd_up_usage >&2
                    error "--etcd-inherit-node requires a value"
                fi
                ETCD_INHERIT_NODE="$2"
                seen_inherit=1
                shift 2
                ;;
            --etcd-inherit-node=*)
                if [ "${seen_inherit}" -eq 1 ]; then
                    _etcd_up_usage >&2
                    error "--etcd-inherit-node specified more than once"
                fi
                value="${arg#*=}"
                if [ -z "${value}" ]; then
                    _etcd_up_usage >&2
                    error "--etcd-inherit-node requires a non-empty value"
                fi
                ETCD_INHERIT_NODE="${value}"
                seen_inherit=1
                shift
                ;;
            *)
                _etcd_up_usage >&2
                error "Unknown option for up: ${arg}"
                ;;
        esac
    done
}

# etcd peer URL scheme：严格模式（TLS）为 https，否则 http。
_etcd_peer_scheme() {
    if [ "${ETCD_TLS_ENABLED:-0}" = "1" ]; then
        printf 'https\n'
    else
        printf 'http\n'
    fi
}

# ===== peer scheme 双向迁移 =====
# 读取已有 etcd 数据 bootstrap 时固化的 peer scheme；标记缺失返回 unknown（来源未知），
# 调用方必须从 backend 成员表核实原 Peer 协议后再选择监听协议，不能直接当作 HTTP。
_etcd_data_peer_scheme() {
    local scheme_file="${1:-${AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE}}"
    local value

    if [ ! -e "${scheme_file}" ]; then
        printf 'unknown\n'
        return 0
    fi
    [ -r "${scheme_file}" ] || error "etcd peer scheme marker is not readable: ${scheme_file}"
    value=$(tr -d '[:space:]' < "${scheme_file}" 2>/dev/null || true)
    case "${value}" in
        http|https)
            printf '%s\n' "${value}"
            ;;
        *)
            error "invalid etcd peer scheme marker in ${scheme_file}: '${value}' (expected http or https)"
            ;;
    esac
}

# 标记缺失时离线读取 etcd backend 成员表，核实历史数据的原 Peer 协议。
# 无法判定返回非零，由调用方 fail-closed 并输出保数据恢复路径。
_etcd_detect_data_peer_scheme() {
    local python_bin scheme
    python_bin=$(_yr_python 2>/dev/null) || return 1
    [ -r "${ETCD_PEER_SCRIPT}" ] || return 1
    scheme=$("${python_bin}" -B "${ETCD_PEER_SCRIPT}" detect-scheme "${AGENT_RUNTIME_ETCD_DATA_DIR}" 2>&1) || {
        warning "Failed to detect etcd peer scheme from existing data: ${scheme}"
        return 1
    }
    case "${scheme}" in
        http|https)
            printf '%s\n' "${scheme}"
            ;;
        *)
            warning "Unexpected etcd peer scheme detection output: ${scheme}"
            return 1
            ;;
    esac
}

# 确定已有数据在选择监听协议前的源协议：标记优先；标记缺失且无中断迁移状态时，
# 必须从实际成员表核实，不能直接按 HTTP 处理。无法判定返回非零。
_etcd_resolve_data_peer_scheme() {
    local recorded_scheme="$1"
    local state="${2:-${AGENT_RUNTIME_ETCD_DATA_DIR}/.peer-migration.json}"
    if [ "${recorded_scheme}" != unknown ]; then
        printf '%s\n' "${recorded_scheme}"
        return 0
    fi
    if [ -e "${state}" ]; then
        # 中断迁移续跑：源协议保存在状态文件中，由 etcd_peer.py 加载。
        printf 'unknown\n'
        return 0
    fi
    _etcd_detect_data_peer_scheme
}

# 源协议无法核实时的统一错误入口：fail-closed 并给出保数据恢复路径。
_etcd_unverified_scheme_error() {
    error "cannot determine original etcd peer scheme from existing data; refusing to start with an unverified listener." \
        " Preserve /var/lib/agentos/etcd and verify the old member table with 'etcdctl member list', then write" \
        " 'http' or 'https' to ${AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE} before retrying; if still unknown, use the" \
        " data-preserving snapshot/cleanup recovery path in docs/zh/how-to/etcd-upgrade-paths.md"
}

# 目标 scheme 的 initial-cluster；config.py 输出固定为 http://，这里按目标 scheme 重写。
_etcd_initial_cluster_for_scheme() {
    local initial_cluster="$1" target_scheme="$2"
    printf '%s\n' "${initial_cluster}" | sed -E "s#https?://#${target_scheme}://#g"
}

# 逆向迁移只使用 prepare 生成的 tmpfs 清单，不复用调用者环境或磁盘副本。
_etcd_source_tls_environment() (
    local manifest="${AGENTOS_CERT_RUNTIME_DIR:-/run/agentos/certs}/material.env" name file
    [ -f "${manifest}" ] && [ -r "${manifest}" ] && [ "$(stat -f -Lc %T "${manifest}")" = tmpfs ] \
        || error "HTTPS -> HTTP migration requires the original tmpfs manifest: ${manifest}"
    unset AGENTOS_CERT_CA AGENTOS_CERT_COMMON_CERT AGENTOS_CERT_COMMON_KEY
    # shellcheck source=/dev/null
    . "${manifest}" || error "Cannot load ${manifest}"
    for name in AGENTOS_CERT_CA AGENTOS_CERT_COMMON_CERT AGENTOS_CERT_COMMON_KEY; do
        file="${!name:-}"
        [[ "${file}" =~ ^/[a-zA-Z0-9_./-]+$ ]] && [ -f "${file}" ] && [ -r "${file}" ] && [ -s "${file}" ] \
            && [ "$(stat -f -Lc %T "${file}")" = tmpfs ] \
            || error "HTTPS -> HTTP migration requires readable tmpfs ${name} from ${manifest}: ${file}"
        if [ "${name}" = AGENTOS_CERT_COMMON_KEY ]; then
            [[ $(stat -Lc %a "${file}") =~ ^[46]00$ ]] || error "Expected private key mode 0600 or 0400: ${file}"
        fi
        printf 'Environment=%s=%s\n' "${name}" "${file}"
    done
)

# 拉取指定 peer 的 /members。成功时 stdout 输出两行：cluster-id、响应体文件路径。
# 文件名按 ip 唯一；同一 ip 再次调用允许覆盖，便于重试时拿最新成员表。
_etcd_fetch_peer_members() {
    local ip="$1" tmpdir="$2" scheme safe_ip body headers cluster_id
    scheme=$(_etcd_peer_scheme)
    safe_ip="${ip//:/_}"
    body="${tmpdir}/members-${safe_ip}.json"
    headers="${tmpdir}/members-${safe_ip}.headers"
    # etcd peer 端口在 mTLS 下按 HTTP/1.1 提供 /members；强制避免 curl 协商 HTTP/2。
    if ! curl -sS -f --http1.1 --max-time 5 \
        ${_ETCD_CTL_ARGS[@]+"${_ETCD_CTL_ARGS[@]}"} \
        -D "${headers}" -o "${body}" \
        "${scheme}://${ip}:32380/members" >/dev/null 2>&1; then
        return 1
    fi
    cluster_id=$(grep -i '^x-etcd-cluster-id:' "${headers}" 2>/dev/null \
        | head -n1 | awk '{print $2}' | tr -d '\r' || true)
    [ -n "${cluster_id}" ] || return 1
    printf '%s\n%s\n' "${cluster_id}" "${body}"
}

# 校验发现的 cluster-id 是否唯一；多于一个立即报错（不加入任一个）。
_etcd_check_cluster_ids() {
    local id seen="" first=""
    local -a unique=()
    [ $# -gt 0 ] || return 1
    for id in "$@"; do
        [ -n "${id}" ] || continue
        case " ${seen} " in
            *" ${id} "*) continue ;;
        esac
        seen="${seen} ${id}"
        unique+=("${id}")
    done
    [ "${#unique[@]}" -gt 0 ] || return 1
    if [ "${#unique[@]}" -gt 1 ]; then
        error "discovered etcd peers belong to different clusters (cluster IDs: $(IFS=,; echo "${unique[*]}")); refusing to join any of them"
    fi
    first="${unique[0]}"
    printf '%s\n' "${first}"
}

# 探测发现到的 peer 是否属于“已形成”的集群（cluster version 已决定）。
# 返回：0=已形成（可安全用 existing 加入）；1=尚未形成（etcdcluster 缺失/为
# not_decided：全新 bootstrap 但还没凑齐 quorum）；2=无法判断（/version 不可达）。
# etcd 的 isCompatibleWithCluster 在远端成员 cluster version 无法解析时会判定
# "incompatible with current running cluster" 并拒绝 existing 启动；此时 quorum
# 永远凑不齐，必须按同一次全新 bootstrap 处理。
_etcd_cluster_version_decided() {
    local ip="$1" scheme body version curl_ok=0 i
    [ -n "${ip}" ] || return 2
    scheme=$(_etcd_peer_scheme)
    for i in 1 2 3; do
        if body=$(curl -sS -f --http1.1 --max-time 5 \
            ${_ETCD_CTL_ARGS[@]+"${_ETCD_CTL_ARGS[@]}"} \
            "${scheme}://${ip}:32380/version" 2>/dev/null); then
            curl_ok=1
            break
        fi
        sleep 1
    done
    [ "${curl_ok}" = "1" ] || return 2
    version=$(printf '%s\n' "${body}" \
        | sed -nE 's/.*"etcdcluster"[[:space:]]*:[[:space:]]*"([^"]*)".*/\1/p' \
        | head -n1)
    case "${version}" in
        ""|not_decided) return 1 ;;
    esac
    return 0
}

# 遍历 etcd_nodes（排除本机），收集各 peer 的成员表并校验 cluster-id 一致性。
# 成功时设置 ETCD_DISCOVERED_CLUSTER_ID / ETCD_DISCOVERED_MEMBERS_FILE 并返回 0；
# 无任何可用 peer 时返回 1。
_etcd_discover_cluster() {
    local tmpdir="$1" self_ip nodes node out cid file ids_out i
    local -a ids=() bodies=() peers=()
    self_ip=$(_yr_cfg etcd-advertise-ip 2>/dev/null || true)
    [ -n "${self_ip}" ] || return 1
    self_ip=$(_etcd_concrete_address "${self_ip}" 2>/dev/null || printf '%s' "${self_ip}")
    nodes=$(_yr_cfg etcd-nodes 2>/dev/null || true)
    [ -n "${nodes}" ] || return 1
    ETCD_DISCOVERED_PEER=""

    for node in ${nodes}; do
        node=$(_etcd_concrete_address "${node}" 2>/dev/null || printf '%s' "${node}")
        [ "${node}" = "${self_ip}" ] && continue
        if out=$(_etcd_fetch_peer_members "${node}" "${tmpdir}"); then
            cid=$(printf '%s\n' "${out}" | sed -n '1p')
            file=$(printf '%s\n' "${out}" | sed -n '2p')
            ids+=("${cid}")
            bodies+=("${file}")
            peers+=("${node}")
        fi
    done
    [ "${#ids[@]}" -gt 0 ] || return 1

    if ! ids_out=$(_etcd_check_cluster_ids "${ids[@]}"); then
        # 不一致的 cluster-id 是致命错误（不能像“暂时无 peer”一样重试）。
        printf '%s\n' "${ids_out}" >&2
        return 2
    fi
    ETCD_DISCOVERED_CLUSTER_ID="${ids_out}"
    for i in "${!ids[@]}"; do
        if [ "${ids[$i]}" = "${ETCD_DISCOVERED_CLUSTER_ID}" ]; then
            ETCD_DISCOVERED_MEMBERS_FILE="${bodies[$i]}"
            ETCD_DISCOVERED_PEER="${peers[$i]}"
            break
        fi
    done
    [ -n "${ETCD_DISCOVERED_MEMBERS_FILE}" ] || return 1
    return 0
}

# 解析 etcd /members JSON，输出 KEY=VALUE 行（值不含换行，空值也输出 key=）。
# nodes_list 为配置里的 etcd_nodes（空格分隔），仅用于给“已 add 但未启动、name 还是空”
# 的其他成员按 peer URL 回填它启动后会使用的 etcd<idx>；并发扩容时可能同时存在多个。
_etcd_members_summary() {
    local json_file="$1" self_name="$2" expected_peer="$3" nodes_list="${4:-}"
    "$(_yr_python)" - "${json_file}" "${self_name}" "${expected_peer}" "${nodes_list}" <<'PY'
import json
import sys
from urllib.parse import urlsplit

path, self_name, expected_peer, nodes_list = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
node_index = {}
for idx, node in enumerate(nodes_list.split()):
    node_index[node.strip("[]")] = idx
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)
# peer 端口的 /members 返回 v2 格式的裸数组（仅 id/name/peerURLs）；
# v3 client API 返回 {"members": [...]}。两种格式都要支持。
if isinstance(data, list):
    members = data
elif isinstance(data, dict):
    members = data.get("members") or []
else:
    members = []
parts = []
self_peer_urls = []
self_client_urls = []
first_peer_url = ""
first_client_url = ""
member_count = 0
for member in members:
    name = (member.get("name") or "").strip()
    peer_urls = [url for url in (member.get("peerURLs") or []) if url]
    client_urls = [url for url in (member.get("clientURLs") or []) if url]
    if not peer_urls:
        sys.stderr.write(
            "invalid etcd member without peerURLs: " + json.dumps(member) + "\n"
        )
        sys.exit(1)
    # member add 之后、该成员启动之前，成员表里的 name 为空；本机成员是刚 add
    # 的那个，用 expected_peer 识别并回填本机名字，才能拼出 initial-cluster。
    if not name and expected_peer and expected_peer in peer_urls:
        name = self_name
    if not name:
        # 并发扩容时其他新成员也可能同样只有空 name：按 peer URL 的 host 在
        # etcd_nodes 中定位下标，回填它启动后会使用的 etcd<idx>（initial-cluster
        # 只用于拼接成员地址，etcd 按 peerURL 匹配已有成员，name 取实际值最稳妥）。
        host = (urlsplit(peer_urls[0]).hostname or "").strip("[]")
        idx = node_index.get(host)
        if idx is not None:
            name = "etcd%d" % idx
    if not name:
        sys.stderr.write(
            "invalid etcd member without name (not this node): " + json.dumps(member) + "\n"
        )
        sys.exit(1)
    member_count += 1
    parts.append(name + "=" + peer_urls[0])
    if not first_peer_url:
        first_peer_url = peer_urls[0]
    if not first_client_url and client_urls:
        first_client_url = client_urls[0]
    if name == self_name:
        self_peer_urls = peer_urls
        self_client_urls = client_urls
print("initial_cluster=" + ",".join(parts))
print("member_count=" + str(member_count))
print("self_present=" + ("1" if self_peer_urls else "0"))
print("self_peer_urls=" + " ".join(self_peer_urls))
print("self_client_urls=" + " ".join(self_client_urls))
print("first_client_url=" + first_client_url)
print("first_peer_url=" + first_peer_url)
PY
}

# 根据成员表信息决定复用已有成员（reuse）还是新增成员（add）。
_etcd_member_action() {
    local expected_peer="$1" self_present="$2" self_peer_urls="$3"
    local self_client_urls="$4" self_name="$5" url found=0
    if [ "${self_present}" != "1" ]; then
        printf 'add\n'
        return 0
    fi
    for url in ${self_peer_urls}; do
        [ "${url}" = "${expected_peer}" ] && found=1
    done
    if [ "${found}" != "1" ]; then
        error "etcd member ${self_name} already exists with peer URLs '${self_peer_urls}', expected '${expected_peer}': node name/IP or etcd_nodes order changed"
    fi
    if [ -n "${self_client_urls}" ]; then
        error "etcd member ${self_name} already started (client URLs: ${self_client_urls}) but local etcd data is empty; restore the data or remove/re-add the member manually"
    fi
    printf 'reuse\n'
}

# 未发现集群时的动作：继承节点允许 state=new 首建，其余节点必须继续等待。
_etcd_no_cluster_action() {
    if [ "$1" = "1" ]; then
        printf 'new\n'
    else
        printf 'wait\n'
    fi
}

# peer URL 与其 client endpoint 的端口映射（默认 32380 → 32379）。
_etcd_client_endpoint_from_peer() {
    local peer_url="$1"
    case "${peer_url}" in
        *:32380) printf '%s:%s\n' "${peer_url%:32380}" "${YR_ETCD_CLIENT_PORT:-32379}" ;;
        *)       printf '%s\n' "${peer_url}" ;;
    esac
}

# 解析 --etcd-inherit-node 的 IP 在 etcd_nodes 中的下标，输出成员名 etcd<idx>。
_etcd_resolve_inherit_member() {
    local target="$1" nodes node index=0
    local -a candidates=()
    nodes=$(_yr_cfg etcd-nodes) || error "Failed to read etcd_nodes from config"
    [ -n "${nodes}" ] || error "etcd_nodes is empty in config"
    for node in ${nodes}; do
        candidates+=("${node}")
        if [ "${node}" = "${target}" ]; then
            printf 'etcd%s\n' "${index}"
            return 0
        fi
        index=$((index + 1))
    done
    error "--etcd-inherit-node value '${target}' is not in etcd_nodes (candidates: ${candidates[*]}); example: ./etcd.sh up --etcd-inherit-node ${candidates[0]:-<ip>}"
}

# 加入模式启动后校验本机 peer /members：cluster-id 一致、本机成员存在且 peerURL 匹配。
_etcd_verify_join() {
    [ "${ETCD_STARTUP_JOINED:-0}" = "1" ] || return 0
    local advertise_ip scheme peer_url self_name tmpdir i out cid file summary
    local self_present="" self_peer_urls=""
    advertise_ip=$(_yr_cfg etcd-advertise-ip) || return 1
    advertise_ip=$(_etcd_concrete_address "${advertise_ip}" 2>/dev/null) || return 1
    self_name=$(_yr_cfg etcd-name) || return 1
    scheme=$(_etcd_peer_scheme)
    peer_url="${scheme}://${advertise_ip}:32380"
    tmpdir=$(mktemp -d) || return 1

    for i in $(seq 1 "${YR_HEALTH_CHECK_RETRIES:-30}"); do
        if out=$(_etcd_fetch_peer_members "${advertise_ip}" "${tmpdir}"); then
            cid=$(printf '%s\n' "${out}" | sed -n '1p')
            file=$(printf '%s\n' "${out}" | sed -n '2p')
            if [ "${cid}" = "${ETCD_EXPECTED_CLUSTER_ID:-}" ]; then
                summary=$(_etcd_members_summary "${file}" "${self_name}" "${peer_url}" \
                    "$(_yr_cfg etcd-nodes 2>/dev/null || true)" 2>/dev/null || true)
                self_present=$(printf '%s\n' "${summary}" | sed -n 's/^self_present=//p' | tail -n1)
                self_peer_urls=$(printf '%s\n' "${summary}" | sed -n 's/^self_peer_urls=//p' | tail -n1)
                if [ "${self_present}" = "1" ]; then
                    case " ${self_peer_urls} " in
                        *" ${peer_url} "*)
                            rm -rf "${tmpdir}"
                            return 0
                            ;;
                    esac
                fi
            fi
        fi
        sleep 1
    done
    rm -rf "${tmpdir}"
    return 1
}

# 核心决策：根据是否指定继承节点、本机数据与集群发现结果，决定本次启动的
# --initial-cluster-state / --initial-cluster（写入全局 override 供 unit 生成使用）。
_etcd_prepare_startup() {
    ETCD_STARTUP_STATE_OVERRIDE=""
    ETCD_STARTUP_INITIAL_CLUSTER_OVERRIDE=""
    ETCD_STARTUP_JOINED=0
    ETCD_EXPECTED_CLUSTER_ID=""
    ETCD_DISCOVERED_PEER=""

    [ -n "${ETCD_INHERIT_NODE:-}" ] || return 0

    local inherit_member self_name is_inherit=0
    if ! inherit_member=$(_etcd_resolve_inherit_member "${ETCD_INHERIT_NODE}"); then
        printf '%s\n' "${inherit_member}" >&2
        exit 1
    fi
    inherit_member=$(printf '%s\n' "${inherit_member}" | tail -n1)
    self_name=$(_yr_cfg etcd-name) || error "Failed to derive etcd node name"
    [ "${inherit_member}" = "${self_name}" ] && is_inherit=1

    # 已有数据：直接按 existing 恢复，不做发现/加入（参数值已通过 etcd_nodes 校验）。
    if [ -d "${AGENT_RUNTIME_ETCD_DATA_DIR}/member" ]; then
        info "existing etcd data found at ${AGENT_RUNTIME_ETCD_DATA_DIR}; starting with existing state (inherit node not needed)"
        return 0
    fi

    command -v curl >/dev/null 2>&1 \
        || error "curl is required for --etcd-inherit-node cluster discovery"

    local advertise_ip scheme peer_url
    advertise_ip=$(_yr_cfg etcd-advertise-ip) || error "Failed to derive etcd advertise IP"
    advertise_ip=$(_etcd_concrete_address "${advertise_ip}") \
        || error "cannot resolve wildcard etcd advertise IP to a local address: ${advertise_ip}"
    scheme=$(_etcd_peer_scheme)
    peer_url="${scheme}://${advertise_ip}:32380"

    local tmpdir
    tmpdir=$(mktemp -d) || error "failed to create temp directory for etcd discovery"
    # 只清理本次创建的目录（在注册时展开路径，避免函数返回后 local 变量失效）。
    trap "rm -rf -- '${tmpdir}'" EXIT

    local action action_out wait_seconds interval i waited=0 discovered=0 discover_rc=0
    wait_seconds="${ETCD_JOIN_WAIT_SECONDS:-300}"
    [ "${is_inherit}" = "1" ] && wait_seconds="${ETCD_INHERIT_WAIT_SECONDS:-10}"
    interval="${ETCD_JOIN_RETRY_SECONDS:-3}"
    [ "${interval}" -ge 1 ] 2>/dev/null || interval=1

    while :; do
        discover_rc=0
        if _etcd_discover_cluster "${tmpdir}"; then
            discovered=1
            break
        else
            discover_rc=$?
        fi
        # 多个 peer 报告不同 cluster-id：立即失败，不加入任何一个。
        [ "${discover_rc}" -eq 2 ] && exit 1
        if ! action_out=$(_etcd_no_cluster_action "${is_inherit}"); then
            printf '%s\n' "${action_out}" >&2
            exit 1
        fi
        action="${action_out}"
        if [ "${action}" = "new" ]; then
            if [ "${waited}" -ge "${wait_seconds}" ]; then
                warning "no existing etcd cluster discovered within ${wait_seconds}s; bootstrapping a NEW cluster with the configured topology (state=new). This is expected only on first-time cluster bring-up; if old etcd data exists, start the old etcd members first and re-run with --etcd-inherit-node ${ETCD_INHERIT_NODE}"
                ETCD_STARTUP_STATE_OVERRIDE="new"
                return 0
            fi
            info "no existing etcd cluster discovered yet; waiting for peers before first-time bootstrap (${waited}/${wait_seconds}s)"
        else
            if [ "${waited}" -ge "${wait_seconds}" ]; then
                error "no reachable etcd peer discovered within ${wait_seconds}s; start the inherit node ${ETCD_INHERIT_NODE} (and all old etcd members) first, then re-run"
            fi
            info "waiting for etcd cluster via inherit node ${ETCD_INHERIT_NODE} (${waited}/${wait_seconds}s)"
        fi
        sleep "${interval}"
        waited=$((waited + interval))
    done
    [ "${discovered}" = "1" ] || return 1

    ETCD_EXPECTED_CLUSTER_ID="${ETCD_DISCOVERED_CLUSTER_ID}"
    [ -n "${ETCD_EXPECTED_CLUSTER_ID}" ] \
        || error "failed to determine etcd cluster ID from discovered members"

    local members_file="${ETCD_DISCOVERED_MEMBERS_FILE}"
    local summary key value initial_cluster="" member_count=0 self_present=0
    local self_peer_urls="" self_client_urls="" first_client_url="" first_peer_url=""
    local nodes_list
    nodes_list=$(_yr_cfg etcd-nodes 2>/dev/null || true)
    if ! summary=$(_etcd_members_summary "${members_file}" "${self_name}" "${peer_url}" \
        "${nodes_list}"); then
        error "failed to parse etcd member list from ${members_file}"
    fi
    while IFS='=' read -r key value; do
        case "${key}" in
            initial_cluster)   initial_cluster="${value}" ;;
            member_count)      member_count="${value}" ;;
            self_present)      self_present="${value}" ;;
            self_peer_urls)    self_peer_urls="${value}" ;;
            self_client_urls)  self_client_urls="${value}" ;;
            first_client_url)  first_client_url="${value}" ;;
            first_peer_url)    first_peer_url="${value}" ;;
        esac
    done <<< "${summary}"

    if ! action_out=$(_etcd_member_action "${peer_url}" "${self_present}" \
        "${self_peer_urls}" "${self_client_urls}" "${self_name}"); then
        printf '%s\n' "${action_out}" >&2
        exit 1
    fi
    action="${action_out}"

    if [ "${action}" = "reuse" ]; then
        # 本机在成员表中但本地无数据：只有“已形成”的集群才能用 existing 加入。
        # 全新部署时继承节点刚以 state=new 自举、尚未凑齐 quorum，peer /version 的
        # etcdcluster 为 not_decided；etcd 的 isCompatibleWithCluster 会判定
        # "incompatible with current running cluster" 并拒绝 existing 启动，而 quorum
        # 又必须靠这些节点起来才能形成，会永久卡住。此时本机同样按 state=new 完成
        # 同一次 bootstrap（成员 ID 由 initial-cluster 确定性生成，与继承节点一致）。
        local version_state=0
        _etcd_cluster_version_decided "${ETCD_DISCOVERED_PEER}" || version_state=$?
        case "${version_state}" in
            1)
                warning "discovered etcd cluster is not established yet (peer ${ETCD_DISCOVERED_PEER} reports etcdcluster=not_decided); bootstrapping with state=new to complete the same fresh cluster"
                return 0
                ;;
            0) ;;
            *)
                error "cannot determine whether discovered etcd cluster ${ETCD_EXPECTED_CLUSTER_ID} is established (peer ${ETCD_DISCOVERED_PEER}:32380/version unreachable); refusing to guess new/existing"
                ;;
        esac
        ETCD_STARTUP_STATE_OVERRIDE="existing"
        ETCD_STARTUP_INITIAL_CLUSTER_OVERRIDE="${initial_cluster}"
        ETCD_STARTUP_JOINED=1
        info "etcd member ${self_name} found in cluster ${ETCD_EXPECTED_CLUSTER_ID}; starting with existing state (no member add)"
        return 0
    fi

    local etcdctl endpoint add_waited=0 add_err
    etcdctl=$(_yr_etcdctl_path) \
        || error "Cannot locate etcdctl binary; required to join the existing etcd cluster"
    if [ -n "${first_client_url}" ]; then
        endpoint="${first_client_url}"
    elif [ -n "${first_peer_url}" ]; then
        endpoint=$(_etcd_client_endpoint_from_peer "${first_peer_url}")
    else
        error "cannot derive an etcd endpoint from the discovered member list"
    fi

    while :; do
        if ETCDCTL_API=3 "${etcdctl}" --endpoints="${endpoint}" \
            ${_ETCD_CTL_ARGS[@]+"${_ETCD_CTL_ARGS[@]}"} \
            member add "${self_name}" --peer-urls="${peer_url}" \
            >/dev/null 2>"${tmpdir}/member-add.err"; then
            break
        fi
        add_err=$(cat "${tmpdir}/member-add.err" 2>/dev/null || true)
        [ -n "${add_err}" ] && printf '%s\n' "${add_err}" >&2
        if [ "${add_waited}" -ge "${ETCD_JOIN_WAIT_SECONDS:-300}" ]; then
            error "etcdctl member add ${self_name} failed after ${add_waited}s${add_err:+: ${add_err}}; start ALL old etcd members first (--strict-reconfig-check=true requires connectivity to every voting member), then re-run"
        fi
        info "etcdctl member add failed; retrying in ${interval}s (${add_waited}/${ETCD_JOIN_WAIT_SECONDS:-300}s)"
        sleep "${interval}"
        add_waited=$((add_waited + interval))
    done

    # 加入后重新发现成员表，直到包含本机且 cluster-id 未变。
    local refresh_waited=0 refresh_rc=0
    while :; do
        refresh_rc=0
        if _etcd_discover_cluster "${tmpdir}"; then
            if [ "${ETCD_DISCOVERED_CLUSTER_ID}" != "${ETCD_EXPECTED_CLUSTER_ID}" ]; then
                error "etcd cluster ID changed after member add (expected ${ETCD_EXPECTED_CLUSTER_ID}, got ${ETCD_DISCOVERED_CLUSTER_ID}); refusing to continue"
            fi
            if ! summary=$(_etcd_members_summary "${ETCD_DISCOVERED_MEMBERS_FILE}" \
                "${self_name}" "${peer_url}" \
                "$(_yr_cfg etcd-nodes 2>/dev/null || true)"); then
                error "failed to parse etcd member list after member add"
            fi
            initial_cluster=""
            member_count=0
            self_present=0
            self_peer_urls=""
            self_client_urls=""
            while IFS='=' read -r key value; do
                case "${key}" in
                    initial_cluster)  initial_cluster="${value}" ;;
                    member_count)     member_count="${value}" ;;
                    self_present)     self_present="${value}" ;;
                    self_peer_urls)   self_peer_urls="${value}" ;;
                    self_client_urls) self_client_urls="${value}" ;;
                esac
            done <<< "${summary}"
            if [ "${self_present}" = "1" ]; then
                break
            fi
        else
            refresh_rc=$?
        fi
        [ "${refresh_rc}" -eq 2 ] && exit 1
        if [ "${refresh_waited}" -ge "${ETCD_JOIN_WAIT_SECONDS:-300}" ]; then
            error "etcd member ${self_name} did not appear in the cluster member list within ${refresh_waited}s after member add"
        fi
        info "etcd member ${self_name} not visible in member list yet; retrying in ${interval}s (${refresh_waited}/${ETCD_JOIN_WAIT_SECONDS:-300}s)"
        sleep "${interval}"
        refresh_waited=$((refresh_waited + interval))
    done

    if ! action_out=$(_etcd_member_action "${peer_url}" "${self_present}" \
        "${self_peer_urls}" "${self_client_urls}" "${self_name}"); then
        printf '%s\n' "${action_out}" >&2
        exit 1
    fi
    [ "${action_out}" = "reuse" ] \
        || error "unexpected etcd member state after member add for ${self_name} (${action_out})"

    ETCD_STARTUP_STATE_OVERRIDE="existing"
    ETCD_STARTUP_INITIAL_CLUSTER_OVERRIDE="${initial_cluster}"
    ETCD_STARTUP_JOINED=1
    info "etcd member ${self_name} added to cluster ${ETCD_EXPECTED_CLUSTER_ID}; starting with existing state"
}

# ===== 旧 openyuanrong 在 etcd 中写入的业务数据前缀 =====
# yr stop --force 不会优雅退出清理 etcd 数据，down 后按前缀删除避免残留。
# 不动 etcd 自身集群元数据（member/ 等），仅清业务层数据。
# 默认前缀不含 /sn/：jiuwenswarm 的 FUNCTION_ID 仍使用 /sn/ 命名空间（误删不可逆），
# 确认无 /sn/ 业务数据时用 clean-yr-data --include-sn 显式纳入。
AGENT_RUNTIME_ETCD_DATA_PREFIXES=("/datasystem/" "/scheduler/" "/yr/")

# ===== 生成 etcd unit（仅 etcd_nodes 节点调用） =====
# advertise IP 必须用本机在 etcd_nodes 中匹配到的 config IP（通配匹配时用通配 IP 本身），
# 不能用 get_local_ip 的真实 IP，否则 advertise 地址与 initial-cluster 不一致导致 bootstrap 失败。
# --initial-cluster-state 动态选择：
#   - 数据目录有 member/ 子目录 → existing（从 WAL 恢复，平滑重启）
#   - 数据目录为空 → new（全新 bootstrap）
# etcd 3.5 实测：有数据时即使写 new 也会自动检测并从 WAL 恢复，但写 existing 语义更明确。
_yr_generate_etcd_unit() {
    local etcd_bin node_name initial_cluster advertise_ip cluster_state single_node wildcard_resolved=0
    local etcd_nodes etcd_member_count=0 _node python_bin
    # 数据继承/加入模式由 _etcd_prepare_startup 写入；为空时保持原有 new/existing 逻辑。
    local startup_state_override="${ETCD_STARTUP_STATE_OVERRIDE:-}"
    local startup_initial_cluster="${ETCD_STARTUP_INITIAL_CLUSTER_OVERRIDE:-}"
    etcd_bin=$(_yr_etcd_bin_path) \
        || error "Cannot locate etcd; run agentos.sh install or set ETCD_BIN_PATH"
    node_name=$(_yr_cfg etcd-name) || error "Failed to derive etcd node name"
    initial_cluster=$(_yr_cfg initial-cluster) || error "Failed to build initial-cluster"
    advertise_ip=$(_yr_cfg etcd-advertise-ip) \
        || error "Failed to derive etcd advertise IP"
    single_node=$(_yr_cfg single-node 2>/dev/null || echo "0")
    # scheme 兼容性按“etcd 成员数”判断：整个集群的 single_node 只表示 cluster_nodes
    # 长度为 1，多节点集群可以只有 1 个 etcd 节点；单成员 etcd 会采纳新的 peer URL，
    # 而多成员数据换 scheme 后可能互不握手（无 quorum），不能用 single_node 代替。
    etcd_nodes=$(_yr_cfg etcd-nodes 2>/dev/null || true)
    for _node in ${etcd_nodes}; do
        etcd_member_count=$((etcd_member_count + 1))
    done

    ETCD_MEMBER_COUNT=${etcd_member_count}
    # 宿主机侧禁止通配监听：通配配置仅允许单机调试，并解析为具体本机地址。
    case "${advertise_ip}" in
        0.0.0.0|::|\[::\])
            [ "${single_node}" = "1" ] \
                || error "wildcard etcd advertise IP requires a single-node debug inventory: ${advertise_ip}"
            advertise_ip=$(_etcd_concrete_address "${advertise_ip}") \
                || error "cannot resolve wildcard etcd advertise IP to a local address"
            initial_cluster="${initial_cluster//\[::\]/${advertise_ip}}"
            initial_cluster="${initial_cluster//0.0.0.0/${advertise_ip}}"
            initial_cluster="${initial_cluster//::/${advertise_ip}}"
            wildcard_resolved=1
            info "etcd wildcard advertise IP resolved to ${advertise_ip}"
            ;;
    esac
    ETCD_BIND_IP="${advertise_ip}"

    local scheme=http exec_prefix="" migration_env=""
    ETCD_MIGRATING=0
    if [ "${ETCD_TLS_ENABLED}" = 1 ]; then
        scheme=https
        initial_cluster="${initial_cluster//http:\/\//https:\/\/}"
    fi

    # 有 member/ 子目录说明已有 etcd 数据，用 existing 状态恢复；否则用 new 全新启动。
    # existing 数据的 member peer URL 已固化：TLS scheme 切换或通配地址解析会改变
    # --initial-advertise-peer-urls，etcd 可能拒绝启动。
    # 是否“真的切换了 scheme”以 bootstrap 时写入的标记为准，而不是仅凭
    # “存在数据 + TLS 开启 + 多节点”推断；否则用 https bootstrap 的多节点集群
    # 每次重启/升级都会被误判为明文旧数据而永久无法启动。
    if [ -d "${AGENT_RUNTIME_ETCD_DATA_DIR}/member" ]; then
        # 通配 advertise IP 只允许单机调试配置；单成员 etcd 会采纳解析后的新 peer URL，
        # 二次 up 不应被拒绝。只有多成员数据仍禁止（可能无 quorum）。
        if [ "${wildcard_resolved}" = "1" ] && [ "${etcd_member_count}" -gt 1 ]; then
            error "existing multi-member etcd data uses a wildcard advertise IP resolved to ${advertise_ip}; run './etcd.sh clean -y' (or use --force-new-cluster) before up"
        fi
        local recorded_scheme source_scheme etcdctl
        recorded_scheme=$(_etcd_data_peer_scheme) || error "${recorded_scheme}"
        local state="${AGENT_RUNTIME_ETCD_DATA_DIR}/.peer-migration.json"
        # 单成员直接启动目标协议，在本机健康后校正成员表，反向迁移也不需要旧证书；
        # 已有迁移状态仍须续跑。
        if [ "${etcd_member_count}" = 1 ] && [ ! -e "${state}" ]; then
            :
        else
            # 标记缺失不代表历史数据一定是 HTTP：从 backend 成员表核实原协议，
            # 否则 HTTPS 集群同协议重启会被误判成 HTTP → HTTPS 迁移而无法形成多数派。
            if ! source_scheme=$(_etcd_resolve_data_peer_scheme "${recorded_scheme}" "${state}"); then
                _etcd_unverified_scheme_error
            fi
            if [ "${source_scheme}" != "${scheme}" ] || [ -e "${state}" ]; then
                if [ "${scheme}" = http ]; then
                    migration_env=$(_etcd_source_tls_environment) || error "${migration_env}"
                fi
                ETCD_MIGRATING=1
                [[ ",${initial_cluster}," == *",${node_name}=${scheme}://${advertise_ip}:32380,"* ]] \
                    || error "Target initial-cluster does not contain local member ${node_name}: ${initial_cluster}"
                python_bin=$(_yr_python) || error "etcd migration requires python3 and ${ETCD_PEER_SCRIPT}"
                [ -x "${python_bin}" ] && [ -r "${ETCD_PEER_SCRIPT}" ] \
                    || error "etcd migration requires python3 and ${ETCD_PEER_SCRIPT}"
                etcdctl=$(_yr_etcdctl_path) || error "etcd migration requires etcdctl"
                etcdctl=$(realpath -s "${etcdctl}")
                etcd_bin=$(realpath -s "${etcd_bin}")
                install -D -m 0644 "${ETCD_PEER_SCRIPT}" "${ETCD_PEER_RUNNER}" \
                    || error "Cannot install ${ETCD_PEER_RUNNER}"
                exec_prefix="${python_bin} ${ETCD_PEER_RUNNER} run ${etcdctl} ${source_scheme} ${scheme} ${initial_cluster} "
            fi
        fi
        cluster_state="existing"
        info "etcd unit: bin=${etcd_bin}, name=${node_name}, advertise=${advertise_ip}, scheme=${scheme}, state=existing (data preserved)"
    else
        if [ -n "${startup_state_override}" ]; then
            # override 的 initial-cluster 来自真实成员表，已含实际 scheme，不能再做 http→https 替换。
            cluster_state="${startup_state_override}"
            if [ -n "${startup_initial_cluster}" ]; then
                initial_cluster="${startup_initial_cluster}"
            fi
            info "etcd unit: bin=${etcd_bin}, name=${node_name}, advertise=${advertise_ip}, scheme=${scheme}, state=${cluster_state} (inherited cluster membership)"
        else
            cluster_state="new"
            info "etcd unit: bin=${etcd_bin}, name=${node_name}, advertise=${advertise_ip}, scheme=${scheme}, state=new (clean bootstrap)"
        fi
    fi

    # 客户端监听保留回环 + 节点 IP：节点 IP 服务跨机/配置中的 etcd_nodes，
    # 回环服务本机未显式配置 endpoint 的消费者（避免 127.0.0.1 回退链失效）。
    # 单机回环形态追加本机非回环地址，让跨容器/跨网络命名空间的消费者（如 Manager）可达。
    local client_listen="${scheme}://${advertise_ip}:${YR_ETCD_CLIENT_PORT}"
    if [ "${advertise_ip}" != "127.0.0.1" ]; then
        client_listen="${scheme}://127.0.0.1:${YR_ETCD_CLIENT_PORT},${client_listen}"
    else
        local node_ip
        node_ip="${BIND_IP:-}"
        if [ -z "${node_ip}" ]; then
            node_ip=$(_yr_cfg local-ip 2>/dev/null || true)
        fi
        if [ -n "${node_ip}" ] && [ "${node_ip}" != "127.0.0.1" ] && [ "${node_ip}" != "0.0.0.0" ] && [ "${node_ip}" != "::" ]; then
            client_listen="${client_listen},${scheme}://${node_ip}:${YR_ETCD_CLIENT_PORT}"
        fi
    fi
    local -a etcd_args=(
        "--name ${node_name}"
        "--data-dir ${AGENT_RUNTIME_ETCD_DATA_DIR}"
        "--unsafe-no-fsync=false"
        "--auto-compaction-mode=revision"
        "--auto-compaction-retention=100000"
        "--quota-backend-bytes=8589934592"
        "--snapshot-count=10000"
        "--heartbeat-interval=250"
        "--election-timeout=2500"
        "--pre-vote=true"
        "--strict-reconfig-check=true"
        "--listen-client-urls ${client_listen}"
        "--advertise-client-urls ${scheme}://${advertise_ip}:${YR_ETCD_CLIENT_PORT}"
        "--listen-peer-urls ${scheme}://${advertise_ip}:32380"
        "--initial-advertise-peer-urls ${scheme}://${advertise_ip}:32380"
    )
    if [ "${ETCD_TLS_ENABLED}" = "1" ]; then
        etcd_args+=(
            "--cert-file ${ETCD_TLS_CERT}"
            "--key-file ${ETCD_TLS_KEY}"
            "--trusted-ca-file ${ETCD_TLS_CA}"
            "--client-cert-auth=true"
            "--peer-cert-file ${ETCD_TLS_CERT}"
            "--peer-key-file ${ETCD_TLS_KEY}"
            "--peer-trusted-ca-file ${ETCD_TLS_CA}"
            "--peer-client-cert-auth=true"
            "--tls-min-version TLS1.2"
            "--cipher-suites ${ETCD_TLS_CIPHER_SUITES}"
        )
    fi
    etcd_args+=(
        "--initial-cluster ${initial_cluster}"
        "--initial-cluster-state ${cluster_state}"
        "--initial-cluster-token etcd-cluster-1"
    )

    local exec_args="" arg sep=""
    for arg in "${etcd_args[@]}"; do
        exec_args+="${sep}    ${arg}"
        sep=" \\"$'\n'
    done

    cat > "${AGENT_RUNTIME_ETCD_UNIT}" <<EOF
[Unit]
Description=AgentOS etcd Service
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
${migration_env}
User=agentos
ExecStart=${exec_prefix}${etcd_bin} \\
${exec_args}
Restart=on-failure
RestartSec=2
TimeoutStopSec=15
TimeoutStartSec=0
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF
}

# ===== up: 角色推导 → 生成 unit → 启动并设置开机自启 → 健康检查 =====
# 平滑升级：up 保留已有 etcd 数据，根据数据目录是否存在 member/ 自动选择
# --initial-cluster-state（new/existing），实现不删数据的平滑重启。
# 彻底清理数据需显式执行 ./etcd.sh clean。
etcd_up() {
    # 参数必须在任何 systemd/config 检查之前解析：未知/缺值/重复参数尽早失败。
    _etcd_parse_up_args "$@"

    [ -f "${AGENT_RUNTIME_CONFIG_PY}" ] || error "config parser not found: ${AGENT_RUNTIME_CONFIG_PY}"
    _yr_has_systemd || error "systemd not available; etcd.sh requires systemd"

    if ! _yr_cfg is-etcd-node; then
        info "This host is NOT an etcd node, skipping ${AGENT_RUNTIME_ETCD_SVC}"
        return 0
    fi

    info "This host is an etcd node, generating ${AGENT_RUNTIME_ETCD_SVC} unit"
    _etcd_tls_material
    _etcd_stage_tls_material
    mkdir -p "${AGENT_RUNTIME_ETCD_DATA_DIR}"
    # 降权：unit 以 agentos 用户运行，数据目录属主对齐（幂等；member/snap/wal 已 700，模式不变）
    chown -R agentos:agentos "${AGENT_RUNTIME_ETCD_DATA_DIR}" \
        || warning "chown etcd data dir failed: ${AGENT_RUNTIME_ETCD_DATA_DIR}"

    if [ -e "${AGENT_RUNTIME_ETCD_DATA_DIR}/.peer-migration.json" ] && [ ! -d "${AGENT_RUNTIME_ETCD_DATA_DIR}/member" ]; then
        error "Pending etcd migration without member data; refusing to bootstrap a new cluster"
    fi

    # 数据继承/加入决策必须在生成 unit 之前完成（可能改写 state / initial-cluster）。
    _etcd_prepare_startup

    local unit_before
    unit_before="$(cat "${AGENT_RUNTIME_ETCD_UNIT}" 2>/dev/null || true)"
    _yr_generate_etcd_unit
    systemctl daemon-reload
    # 证书只存在于 tmpfs，开机时由 agentos-certs-prepare.service 从 /run
    # 证书源重建（Platform 集成部署以弱依赖排在 platform-security-materialize
    # 之后；独立部署由运维/外部机制提供 /run 材料）；本 unit 通过 drop-in
    # 依赖该准备服务，因此可以安全地设置开机自启。
    systemctl enable "${AGENT_RUNTIME_ETCD_SVC}" >/dev/null 2>&1 \
        || warning "Failed to enable ${AGENT_RUNTIME_ETCD_SVC} for boot"
    # systemctl start 对已 active 的 unit 是空操作；证书/TLS 等 unit 参数变化
    # 必须 restart 才会生效。
    local unit_after old_cmd new_cmd
    unit_after=$(cat "${AGENT_RUNTIME_ETCD_UNIT}")
    # run 写 marker 后才删状态；重复 init 可能只改变源参数或移除包装。
    # 比较去掉 wrapper 前缀后的目标命令，不打断收尾或重启已迁移成员。
    old_cmd=${unit_before#*ExecStart=}
    new_cmd=${unit_after#*ExecStart=}
    if [[ "${old_cmd}" == *" ${ETCD_PEER_RUNNER} run "* ]]; then
        old_cmd=${old_cmd#*" ${ETCD_PEER_RUNNER} run "}
        old_cmd=${old_cmd#* * * * }
        [ "${old_cmd}" = "${new_cmd}" ] && unit_before="${unit_after}"
    fi
    if systemctl is-active --quiet "${AGENT_RUNTIME_ETCD_SVC}" \
        && [ "${unit_before}" != "${unit_after}" ]; then
        info "etcd unit changed; restarting ${AGENT_RUNTIME_ETCD_SVC}"
        systemctl restart "${AGENT_RUNTIME_ETCD_SVC}" \
            || error "Failed to restart ${AGENT_RUNTIME_ETCD_SVC}"
    else
        systemctl start "${AGENT_RUNTIME_ETCD_SVC}" \
            || error "Failed to start ${AGENT_RUNTIME_ETCD_SVC}"
    fi

    local i
    for i in $(seq 1 "${YR_HEALTH_CHECK_RETRIES}"); do
        systemctl is-active --quiet "${AGENT_RUNTIME_ETCD_SVC}" && break
        sleep 1
    done
    systemctl is-active --quiet "${AGENT_RUNTIME_ETCD_SVC}" \
        || error "${AGENT_RUNTIME_ETCD_SVC} not active, see: journalctl -u ${AGENT_RUNTIME_ETCD_SVC}"
    # 逐台 init 时不能等待 quorum；run 负责写 marker 并最后删除状态文件。
    if [ "${ETCD_MIGRATING}" = 1 ]; then
        if [ "${ETCD_MEMBER_COUNT}" = 1 ]; then
            etcd_wait_migration
        else
            info "etcd peer migration started; business startup will wait for all members"
        fi
        return 0
    fi
    local advertise_ip i
    advertise_ip="${ETCD_BIND_IP:-$(_yr_cfg etcd-advertise-ip)}" \
        || error "Failed to derive etcd advertise IP"
    # 只探测端口监听：多节点逐台 init/up 时集群尚未形成 quorum，
    # endpoint health 会误判；TLS 握手与 quorum 由各消费组件连接时验证。
    for i in $(seq 1 "${YR_HEALTH_CHECK_RETRIES}"); do
        _etcd_port_open "${advertise_ip}" && break
        sleep 1
    done
    _etcd_port_open "${advertise_ip}" \
        || error "${AGENT_RUNTIME_ETCD_SVC} client port not listening (${advertise_ip}:${YR_ETCD_CLIENT_PORT}), see: journalctl -u ${AGENT_RUNTIME_ETCD_SVC}"
    # 加入模式启动后需确认本机已真正进入目标集群（cluster-id/成员/peerURL）。
    _etcd_verify_join \
        || error "${AGENT_RUNTIME_ETCD_SVC} joined cluster but verification failed, see: journalctl -u ${AGENT_RUNTIME_ETCD_SVC}"
    if [ "${ETCD_MEMBER_COUNT}" = 1 ]; then
        etcd_verify_cluster repair-single
    fi
    # 启动成功后落 scheme 标记，供后续 http <-> https 检测。
    local scheme
    scheme=$(_etcd_peer_scheme)
    printf '%s\n' "${scheme}" > "${AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE}" \
        || warning "Failed to record etcd peer scheme at ${AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE}"
    success "${AGENT_RUNTIME_ETCD_SVC} up"
}

# ===== down: disable → 删除 unit（保留 /var/lib/agentos/etcd 数据） =====
# down 只停服务、删 unit，保留数据，便于 restart 反复使用。
# 清数据仅由显式 ./etcd.sh clean 完成。
etcd_down() {
    _yr_has_systemd || { warning "systemd not available, nothing to stop"; return 0; }

    systemctl disable --now "${AGENT_RUNTIME_ETCD_SVC}" 2>/dev/null || true
    rm -f "${AGENT_RUNTIME_ETCD_UNIT}"
    systemctl reset-failed "${AGENT_RUNTIME_ETCD_SVC}" 2>/dev/null || true
    systemctl daemon-reload
    # unit 已删除；清理旧版本可能落盘的证书副本（当前版本不再写入），
    # 只删管理的三个文件，保留运维自备的客户端证书等其他内容。
    rm -f "${AGENT_RUNTIME_ETCD_TLS_DIR}/ca.crt" \
        "${AGENT_RUNTIME_ETCD_TLS_DIR}/server.crt" \
        "${AGENT_RUNTIME_ETCD_TLS_DIR}/server.key"
    success "${AGENT_RUNTIME_ETCD_SVC} down (data preserved at ${AGENT_RUNTIME_ETCD_DATA_DIR})"
}

# ===== clean: 清理 etcd 数据（显式操作，需交互确认） =====
# 平滑升级场景下 up 保留数据，clean 仅用于显式重置/数据损坏/全新 bootstrap。
# 拓扑变更（增减节点）若需保留数据，应使用 up --etcd-inherit-node <IP>。
# 清空数据目录后，下次 up 会以 --initial-cluster-state new 全新启动。
etcd_clean() {
    local assume_yes=0
    while [ $# -gt 0 ]; do
        case "$1" in
            -y|--yes) assume_yes=1; shift ;;  # 跳过交互确认
            -h|--help)
                cat << EOF
Usage: ./$(basename "$0") clean [-y|--yes]
  清理 /var/lib/agentos/etcd 数据，清空后下次 up 以全新 bootstrap 启动
  -y, --yes  跳过交互确认直接清理
EOF
                return 0
                ;;
            *) error "Unknown option for clean: $1" ;;
        esac
    done

    if [ ! -d "${AGENT_RUNTIME_ETCD_DATA_DIR}" ]; then
        info "etcd data directory does not exist: ${AGENT_RUNTIME_ETCD_DATA_DIR}"
        return 0
    fi

    # 交互确认（-y/--yes 跳过）
    info "WARNING: This will DELETE all etcd data at ${AGENT_RUNTIME_ETCD_DATA_DIR}"
    info "This is needed only for: data corruption or a full re-bootstrap."
    info "For topology changes that must keep data, run 'up --etcd-inherit-node <IP>' instead."
    local confirm
    if [ "${assume_yes}" = "0" ]; then
        read -r -p "Type 'yes' to confirm deletion: " confirm
    else
        confirm="yes"
    fi
    if [ "${confirm}" != "yes" ]; then
        warning "Aborted, etcd data preserved"
        return 0
    fi

    info "Cleaning etcd data directory: ${AGENT_RUNTIME_ETCD_DATA_DIR}"
    rm -rf "${AGENT_RUNTIME_ETCD_DATA_DIR:?}"/*
    rm -f "${AGENT_RUNTIME_ETCD_DATA_DIR}/.peer-migration.json"
    success "etcd data cleaned: ${AGENT_RUNTIME_ETCD_DATA_DIR}"
}

# ===== clean-yr-data: 清理旧 openyuanrong 在 etcd 中残留的业务数据（迁移后使用） =====
# yr stop --force 是强制停止，不会优雅退出清理 etcd 业务数据。
# 按前缀删除 /datasystem/、/scheduler/、/yr/ 开头的 key（--include-sn 额外纳入 /sn/），
# 避免下次 up 时读到旧拓扑/旧实例路由导致路由失败。
# 不动 etcd 自身集群元数据（member/ 等），仅清业务层数据。
# etcd 服务必须正在运行（本命令不启停 etcd）；执行前交互确认（-y/--yes 跳过）。
etcd_clean_yr_data() {
    local include_sn=0 assume_yes=0 etcdctl endpoints node prefix

    while [ $# -gt 0 ]; do
        case "$1" in
            --include-sn) include_sn=1; shift ;;
            -y|--yes) assume_yes=1; shift ;;
            -h|--help)
                cat << EOF
Usage: ./$(basename "$0") clean-yr-data [--include-sn] [-y|--yes]
  清理旧 openyuanrong 在 etcd 中残留的业务数据（仅在确认已迁移到 ADX 后使用）
  --include-sn  额外删除 /sn/ 前缀（jiuwenswarm 仍在用，确认无业务数据才开启）
  -y, --yes     跳过交互确认
EOF
                return 0
                ;;
            *) error "Unknown option for clean-yr-data: $1" ;;
        esac
    done

    etcdctl=$(_yr_etcdctl_path) \
        || error "Cannot locate etcdctl binary (tried: PATH, yr config dump, yr third_party)"
    _etcd_tls_material

    # 从 config 读取 etcd 节点列表，构造 endpoints
    local nodes
    nodes=$(_yr_cfg etcd-nodes) || error "Failed to read etcd_nodes from config"
    [ -n "${nodes}" ] || error "etcd_nodes is empty in config"

    endpoints=""
    for node in ${nodes}; do
        node=$(_etcd_concrete_address "${node}" 2>/dev/null || printf '%s' "${node}")
        if [ -n "${endpoints}" ]; then
            endpoints="${endpoints},"
        fi
        endpoints="${endpoints}${ETCD_CLIENT_SCHEME}://${node}:${YR_ETCD_CLIENT_PORT}"
    done

    local -a prefixes=("${AGENT_RUNTIME_ETCD_DATA_PREFIXES[@]}")
    [ "${include_sn}" = "1" ] && prefixes+=("/sn/")

    # 交互确认（与 clean 一致，-y/--yes 跳过）
    if [ "${assume_yes}" != "1" ]; then
        info "WARNING: This will DELETE legacy openyuanrong etcd data by prefix: ${prefixes[*]}"
        info "Only use after confirming the ADX migration is complete and jiuwenswarm has no /sn/ business data."
        local confirm
        read -r -p "Type 'yes' to confirm deletion: " confirm
        if [ "${confirm}" != "yes" ]; then
            warning "Aborted, etcd data preserved"
            return 0
        fi
    fi

    info "Cleaning legacy openyuanrong etcd data (endpoints: ${endpoints})..."
    for prefix in "${prefixes[@]}"; do
        local deleted
        deleted=$(ETCDCTL_API=3 "${etcdctl}" --endpoints="${endpoints}" ${_ETCD_CTL_ARGS[@]+"${_ETCD_CTL_ARGS[@]}"} del "${prefix}" --prefix 2>/dev/null) \
            && info "  cleaned prefix: ${prefix} (${deleted} keys)" \
            || warning "  failed to clean prefix: ${prefix} (may not exist)"
    done
    success "legacy openyuanrong etcd data cleaned"
}

# ===== check: 探测 etcd 集群是否可达（供 agentos.sh up 前置检查调用） =====
# 遍历 config 中所有 etcd_nodes，对 client port 做 TCP 连通探测。
# 只要有任一节点可达即视为集群就绪（quorum 由 etcd 自身保证，这里只验连通性）。
# 全部不可达返回 1，调用方据此提示用户先执行 init。
etcd_check() {
    [ -f "${AGENT_RUNTIME_CONFIG_PY}" ] || error "config parser not found: ${AGENT_RUNTIME_CONFIG_PY}"

    # 连通性检查只验 TCP，不依赖证书；证书材料缺失时给出告警后继续探测，
    # 不能在这里 error 退出而遮蔽“etcd 是否可达”这个真实原因。
    local cert_path scheme="http"
    cert_path=$(_yr_cfg security-certificate-path 2>/dev/null || true)
    [ -n "${cert_path}" ] && scheme="https"
    if _etcd_tls_material 0; then
        scheme="${ETCD_CLIENT_SCHEME}"
    else
        warning "strict mode enabled but common certificate material is missing (ca/cert/key); checking TCP reachability only"
    fi

    local nodes node
    nodes=$(_yr_cfg etcd-nodes) || error "Failed to read etcd_nodes from config"
    [ -n "${nodes}" ] || error "etcd_nodes is empty in config"

    for node in ${nodes}; do
        if _etcd_port_open "${node}"; then
            info "etcd reachable at ${scheme}://${node}:${YR_ETCD_CLIENT_PORT}"
            return 0
        fi
    done

    warning "No etcd node reachable on ${scheme}://...:${YR_ETCD_CLIENT_PORT} (checked: ${nodes})"
    return 1
}

# 本机状态与集群检查独立：非成员也要检查目标集群，check 自带等待逻辑。
etcd_wait_migration() {
    local target recorded deadline
    local state="${AGENT_RUNTIME_ETCD_DATA_DIR}/.peer-migration.json"
    [ -f "${AGENT_RUNTIME_CONFIG_PY}" ] || error "config parser not found: ${AGENT_RUNTIME_CONFIG_PY}"
    _etcd_tls_material
    target=$(_etcd_peer_scheme)
    if _yr_cfg is-etcd-node && [ -d "${AGENT_RUNTIME_ETCD_DATA_DIR}/member" ]; then
        deadline=$((SECONDS + ETCD_JOIN_WAIT_SECONDS))
        while :; do
            if [ ! -e "${state}" ]; then
                recorded=$(_etcd_data_peer_scheme) || error "${recorded}"
                if [ "${recorded}" = unknown ]; then
                    # 同协议重启后标记写入失败时，仍以实际成员表协议为准，避免业务被卡住；
                    # 迁移中的状态文件存在时不会走到这里。无法核实则 fail-closed。
                    recorded=$(_etcd_detect_data_peer_scheme 2>/dev/null) || _etcd_unverified_scheme_error
                fi
                [ "${recorded}" = "${target}" ] && break
            fi
            (( SECONDS < deadline )) || error "Timed out waiting for etcd marker ${target} and removal of ${state}"
            sleep 1
        done
    fi
    etcd_verify_cluster check
}

etcd_verify_cluster() {
    local initial_cluster ip etcdctl target python_bin
    target=$(_etcd_peer_scheme)
    python_bin=$(_yr_python) || error "Cannot verify etcd migration: requires etcd_peer.py, python3 and etcdctl"
    if [ ! -r "${ETCD_PEER_SCRIPT}" ] || ! etcdctl=$(_yr_etcdctl_path); then
        error "Cannot verify etcd migration: requires etcd_peer.py, python3 and etcdctl"
    fi
    initial_cluster=$(_yr_cfg initial-cluster) || error "Failed to build initial-cluster"
    initial_cluster=$(_etcd_initial_cluster_for_scheme "${initial_cluster}" "${target}")
    if [[ "${initial_cluster}" == *://0.0.0.0:* || "${initial_cluster}" == *://\[::\]:* || "${initial_cluster}" == *://:::* ]]; then
        ip=$(_etcd_concrete_address 0.0.0.0) || error "Cannot resolve wildcard etcd address"
        initial_cluster="${initial_cluster//\[::\]/${ip}}"
        initial_cluster="${initial_cluster//0.0.0.0/${ip}}"
        initial_cluster="${initial_cluster//::/${ip}}"
    fi
    etcdctl=$(realpath -s "${etcdctl}")
    "${python_bin}" "${ETCD_PEER_SCRIPT}" "$1" "${etcdctl}" "${target}" "${initial_cluster}" \
        "${YR_ETCD_CLIENT_PORT}" ${_ETCD_CTL_ARGS[@]+"${_ETCD_CTL_ARGS[@]}"}
}

# ===== status: 查询本机 etcd 服务状态（供 agentos.sh status 委托调用） =====
# 输出机器可读单行：组件名|服务名|状态|详情|版本
#   状态取值：running / stopped / failed / n/a
#   - 非 etcd 节点：n/a
#   - etcd 节点但无 systemd：stopped
#   - unit active 且端口可达：running
#   - unit active 但端口不可达：failed
#   - unit 非 active：stopped
#   版本号从 etcd 二进制 --version 输出提取，获取失败显示 -
etcd_status() {
    [ -f "${AGENT_RUNTIME_CONFIG_PY}" ] || error "config parser not found: ${AGENT_RUNTIME_CONFIG_PY}"

    # 探测 etcd 版本号
    local etcd_ver="-"
    local etcd_bin
    etcd_bin=$(_yr_etcd_bin_path 2>/dev/null) || true
    if [ -n "${etcd_bin}" ] && [ -x "${etcd_bin}" ]; then
        etcd_ver=$("${etcd_bin}" --version 2>/dev/null | head -n1 | awk '{print $3}' || true)
        [ -z "${etcd_ver}" ] && etcd_ver="-"
    fi

    if ! _yr_cfg is-etcd-node 2>/dev/null; then
        echo "etcd|${AGENT_RUNTIME_ETCD_SVC}.service|n/a|not etcd node|${etcd_ver}"
        return 0
    fi

    if ! _yr_has_systemd; then
        echo "etcd|${AGENT_RUNTIME_ETCD_SVC}.service|stopped|systemd required|${etcd_ver}"
        return 0
    fi

    # unit 文件已被 down/uninstall 删除时，systemd 可能仍记忆 failed 状态
    # 此时应判为 stopped（服务确实未运行），而非 failed
    if [ ! -f "${AGENT_RUNTIME_ETCD_UNIT}" ]; then
        echo "etcd|${AGENT_RUNTIME_ETCD_SVC}.service|stopped|unit not found|${etcd_ver}"
        return 0
    fi
    # status 只读：证书材料缺失时输出 failed + 原因，不能 error() 退出，
    # 否则 agentos.sh status 过滤后整行消失，运维看不到真实原因。
    if ! _etcd_tls_material 0; then
        echo "etcd|${AGENT_RUNTIME_ETCD_SVC}.service|failed|certificate material missing (ca/cert/key); run './agentos.sh init'|${etcd_ver}"
        return 1
    fi

    local unit_state nodes node reachable

    # is-failed 优先：failed 状态下 is-active 也会返回非 active，先判 failed 避免误判
    if systemctl is-failed --quiet "${AGENT_RUNTIME_ETCD_SVC}" 2>/dev/null; then
        echo "etcd|${AGENT_RUNTIME_ETCD_SVC}.service|failed|unit failed|${etcd_ver}"
        return 1
    fi

    unit_state=$(systemctl is-active "${AGENT_RUNTIME_ETCD_SVC}" 2>/dev/null || true)

    if [ "${unit_state}" = "active" ]; then
        # 端口探测：复用 etcd_check 的 TCP 逻辑，对 config 中 etcd_nodes 的 client port
        nodes=$(_yr_cfg etcd-nodes 2>/dev/null || true)
        reachable=""
        for node in ${nodes}; do
            if _etcd_port_open "${node}"; then
                reachable="${node}"
                break
            fi
        done
        if [ -n "${reachable}" ]; then
            echo "etcd|${AGENT_RUNTIME_ETCD_SVC}.service|running|${ETCD_CLIENT_SCHEME}://${reachable}:${YR_ETCD_CLIENT_PORT}|${etcd_ver}"
            return 0
        fi
        echo "etcd|${AGENT_RUNTIME_ETCD_SVC}.service|failed|unit active, port unreachable|${etcd_ver}"
        return 1
    fi

    echo "etcd|${AGENT_RUNTIME_ETCD_SVC}.service|stopped|unit inactive|${etcd_ver}"
    return 0
}

print_help() {
    cat << EOF
Usage: ./$(basename "$0") <COMMAND>

agentos-etcd 独立启停脚本，从 agent-runtime 部署脚本的 etcd 逻辑中拆出。

角色推导读取 ~/.agentos/deploy/config.yaml：
  - 仅 etcd_nodes 节点生成并启动 agentos-etcd.service
  - etcd 二进制路径从 yr config dump 探测，回退 yr 包内 third_party/etcd/etcd

Commands:
  up [--etcd-inherit-node <IP>]
                  生成并启动 agentos-etcd.service（非 etcd 节点跳过）
                  保留已有数据，自动选择 --initial-cluster-state（有数据用 existing，无数据用 new）
                  指定继承节点时，空数据节点从该节点所在集群加入而非新建空集群
                  已有数据 peer scheme 与 certificate_path 目标不一致时自动执行
                  http <-> https 原地迁移（由 systemd 异步运行）
  wait-migration  等待本机迁移完成，并在工具可用时检查目标集群
  down            停止并删除 agentos-etcd.service（保留 /var/lib/agentos/etcd 数据）
                  便于 restart 反复使用；清数据仅由显式 clean 完成
  check           探测 etcd 集群是否可达（TCP 连通任一 etcd_node 的 client port 即通过）
                  供 agentos.sh up 前置检查调用；可达返回 0，全部不可达返回 1
  status          查询本机 etcd 服务状态（供 agentos.sh status 委托调用）
  clean           清理 etcd 数据目录（交互确认，-y/--yes 跳过确认）
                  适用场景：显式重置、数据损坏修复、全新 re-bootstrap
                  拓扑变更保留数据请用 --etcd-inherit-node；平滑重启不需 clean，down + up 即可
  clean-yr-data   清理旧 openyuanrong 在 etcd 中残留的业务数据（仅在确认已迁移到 ADX 后使用）
                  默认删除 /datasystem/、/scheduler/、/yr/ 前缀；/sn/（jiuwenswarm 在用）
                  需 --include-sn 显式纳入；交互确认（-y/--yes 跳过）
                  etcd 服务必须正在运行；不影响 etcd 集群元数据

Environment:
  AGENTOS_ETCD_ROOT          独立 etcd 安装根目录（默认 /opt/agentos/etcd；
                             install 时持久化到 /etc/agentos/etcd-root，后续命令自动复用）
  ETCD_BIN_PATH              显式指定 etcd 二进制（优先级最高）
  ETCDCTL_PATH               显式指定 etcdctl 二进制
  PYTHON_VERSION          Python 版本（默认 3.11）
  YR_HEALTH_CHECK_RETRIES    up 健康检查重试次数（默认 30，每次 1s）
  ETCD_JOIN_WAIT_SECONDS     空数据节点等待发现/加入集群的总时长（默认 300s）
  ETCD_JOIN_RETRY_SECONDS    发现/加入失败后的重试间隔（默认 3s）
  ETCD_INHERIT_WAIT_SECONDS  继承节点自举前等待其他节点的时长（默认 10s）

Examples:
  # 平滑重启（保留数据）
  ./etcd.sh down
  ./etcd.sh up

  # 拓扑变更/全集群重建（保留旧数据）：所有 etcd 节点传同一个继承节点
  ./etcd.sh down
  ./etcd.sh up --etcd-inherit-node 192.168.1.10
  # 若要保留数据，所有 etcd 节点必须传同一个继承节点；
  # 未传则各空数据节点仍按 new 自举，可能形成与旧数据不同的空集群。
EOF
    exit 0
}

main() {
    if [ $# -eq 0 ]; then
        print_help
    fi

    local cmd="$1"
    shift
    case "${cmd}" in
        up)            etcd_up "$@" ;;
        down)          etcd_down "$@" ;;
        check)         etcd_check "$@" ;;
        wait-migration) etcd_wait_migration "$@" ;;
        status)        etcd_status "$@" ;;
        clean)         etcd_clean "$@" ;;
        clean-yr-data) etcd_clean_yr_data "$@" ;;
        -h|--help)     print_help ;;
        *)             error "Unknown command: ${cmd} (use 'up', 'down', 'check', 'wait-migration', 'status', 'clean', or 'clean-yr-data')" ;;
    esac
}

main "$@"
