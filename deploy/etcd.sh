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
#   ./etcd.sh up      # 生成并启动 etcd unit（非 etcd 节点跳过）
#   ./etcd.sh down    # 停止并删除 etcd unit（保留 /var/lib/agentos/etcd 数据）
#   ./etcd.sh check   # 探测 etcd 集群是否可达（供 agentos.sh up 前置检查）
#   ./etcd.sh clean   # 清理 etcd 数据（危险操作，需交互确认）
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
# 使用非隐藏文件名，确保 ./etcd.sh clean 的 rm -rf "${DATA_DIR}"/* 能一并清除。
AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE="${AGENT_RUNTIME_ETCD_DATA_DIR}/agentos-peer-scheme"
# _yr_generate_etcd_unit 的输出：1=数据来源已确定，启动后可安全落 scheme 标记；
# 0=来源未知（无标记的旧多成员数据），禁止落标记，否则会把不兼容的数据“洗白”。
ETCD_PEER_SCHEME_RECORD=0
YR_ETCD_CLIENT_PORT="${YR_ETCD_CLIENT_PORT:-32379}"
YR_HEALTH_CHECK_RETRIES="${YR_HEALTH_CHECK_RETRIES:-30}"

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
    local etcd_nodes etcd_member_count=0 _node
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

    local scheme="http"
    if [ "${ETCD_TLS_ENABLED}" = "1" ]; then
        scheme="https"
        # initial-cluster 由 config.py 以 http:// 生成，TLS 模式下统一改为 https://。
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
        local recorded_scheme=""
        if [ -r "${AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE}" ]; then
            recorded_scheme=$(tr -d '[:space:]' < "${AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE}" 2>/dev/null || true)
        fi
        if [ -z "${recorded_scheme}" ]; then
            # 标记引入之前的旧数据：无法判断来源。单成员 etcd 会采纳新 peer URL；
            # 多成员数据换 scheme 后可能进程存活但互不握手（无 quorum），etcd 不会退出，
            # 因此不能按“启动失败”兜底，也绝不能把当前 scheme 写成标记（会掩盖问题）。
            if [ "${etcd_member_count}" -le 1 ]; then
                ETCD_PEER_SCHEME_RECORD=1
            else
                ETCD_PEER_SCHEME_RECORD=0
                if [ "${scheme}" = "https" ]; then
                    warning "existing multi-member etcd data has no recorded peer scheme; starting it as-is with https:// peer URLs, but compatibility cannot be verified (etcd may stay active without quorum if the data was bootstrapped with http:// peers). After all nodes are up, verify with 'etcdctl endpoint health'; if unhealthy, stop all nodes and re-bootstrap (./etcd.sh clean -y or --force-new-cluster). Scheme marker is not written until this is resolved."
                fi
            fi
        elif [ "${recorded_scheme}" != "${scheme}" ]; then
            if [ "${etcd_member_count}" -le 1 ]; then
                warning "existing single-member etcd data was bootstrapped with ${recorded_scheme}:// peer URLs; reusing it with ${scheme}:// (single-member etcd adopts the new peer URL)"
                ETCD_PEER_SCHEME_RECORD=1
            else
                error "existing etcd data was bootstrapped with ${recorded_scheme}:// peer URLs and cannot be reused with ${scheme}://; stop all nodes and re-bootstrap (./etcd.sh clean -y or --force-new-cluster)"
            fi
        else
            ETCD_PEER_SCHEME_RECORD=1
        fi
        cluster_state="existing"
        info "etcd unit: bin=${etcd_bin}, name=${node_name}, advertise=${advertise_ip}, scheme=${scheme}, state=existing (data preserved)"
    else
        cluster_state="new"
        ETCD_PEER_SCHEME_RECORD=1
        info "etcd unit: bin=${etcd_bin}, name=${node_name}, advertise=${advertise_ip}, scheme=${scheme}, state=new (clean bootstrap)"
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
ExecStart=${etcd_bin} \\
${exec_args}
Restart=on-failure
RestartSec=5s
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

    ETCD_PEER_SCHEME_RECORD=0
    local unit_before
    unit_before="$(cat "${AGENT_RUNTIME_ETCD_UNIT}" 2>/dev/null || true)"
    _yr_generate_etcd_unit
    systemctl daemon-reload
    # 证书只存在于 tmpfs，但开机时由 agentos-certs-prepare.service 在
    # platform-security-materialize.service 之后重建；本 unit 通过 drop-in
    # 依赖该准备服务，因此可以安全地设置开机自启。
    systemctl enable "${AGENT_RUNTIME_ETCD_SVC}" >/dev/null 2>&1 \
        || warning "Failed to enable ${AGENT_RUNTIME_ETCD_SVC} for boot"
    # systemctl start 对已 active 的 unit 是空操作；证书/TLS 等 unit 参数变化
    # 必须 restart 才会生效。
    if systemctl is-active --quiet "${AGENT_RUNTIME_ETCD_SVC}" \
        && [ "${unit_before}" != "$(cat "${AGENT_RUNTIME_ETCD_UNIT}" 2>/dev/null || true)" ]; then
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
    # 启动成功后再落 scheme 标记：启动失败或来源未知时不写入，下次仍走兼容路径。
    local scheme="http"
    if [ "${ETCD_TLS_ENABLED}" = "1" ]; then
        scheme="https"
    fi
    if [ "${ETCD_PEER_SCHEME_RECORD}" = "1" ]; then
        printf '%s\n' "${scheme}" > "${AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE}" \
            || warning "Failed to record etcd peer scheme at ${AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE}"
    else
        warning "etcd peer scheme marker not written (prior scheme unknown); after verifying cluster health, record it with: echo ${scheme} > ${AGENT_RUNTIME_ETCD_PEER_SCHEME_FILE}"
    fi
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
# 平滑升级场景下 up 保留数据，clean 仅在需要彻底重置 etcd 时显式调用。
# 例如：etcd 拓扑变更（增减节点）、数据损坏修复、全新 bootstrap。
# 清空数据目录后，下次 up 会以 --initial-cluster-state new 全新启动。
etcd_clean() {
    while [ $# -gt 0 ]; do
        case "$1" in
            -y|--yes) shift ;;  # 跳过交互确认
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
    info "This is needed only for: topology change, data corruption, or fresh re-bootstrap."
    info "For smooth restart, use 'down' + 'up' (data preserved)."
    local confirm
    read -r -p "Type 'yes' to confirm deletion: " confirm
    if [ "${confirm}" != "yes" ]; then
        warning "Aborted, etcd data preserved"
        return 0
    fi

    info "Cleaning etcd data directory: ${AGENT_RUNTIME_ETCD_DATA_DIR}"
    rm -rf "${AGENT_RUNTIME_ETCD_DATA_DIR:?}"/*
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
        deleted=$(ETCDCTL_API=3 "${etcdctl}" --endpoints="${endpoints}" "${_ETCD_CTL_ARGS[@]}" del "${prefix}" --prefix 2>/dev/null) \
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
  up              生成并启动 agentos-etcd.service（非 etcd 节点跳过）
                  保留已有数据，自动选择 --initial-cluster-state（有数据用 existing，无数据用 new）
  down            停止并删除 agentos-etcd.service（保留 /var/lib/agentos/etcd 数据）
                  便于 restart 反复使用；清数据仅由显式 clean 完成
  check           探测 etcd 集群是否可达（TCP 连通任一 etcd_node 的 client port 即通过）
                  供 agentos.sh up 前置检查调用；可达返回 0，全部不可达返回 1
  status          查询本机 etcd 服务状态（供 agentos.sh status 委托调用）
  clean           清理 etcd 数据目录（交互确认，-y/--yes 跳过确认）
                  适用场景：etcd 拓扑变更、数据损坏修复、全新 re-bootstrap
                  平滑重启不需 clean，down + up 即可保留数据恢复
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

Examples:
  # 平滑重启（保留数据）
  ./etcd.sh down
  ./etcd.sh up

  # 修改 config.yaml 中的 etcd_nodes 后，需清理数据重新 bootstrap
  ./etcd.sh down
  ./etcd.sh clean -y
  ./etcd.sh up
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
        status)        etcd_status "$@" ;;
        clean)         etcd_clean "$@" ;;
        clean-yr-data) etcd_clean_yr_data "$@" ;;
        -h|--help)     print_help ;;
        *)             error "Unknown command: ${cmd} (use 'up', 'down', 'check', 'status', 'clean', or 'clean-yr-data')" ;;
    esac
}

main "$@"
