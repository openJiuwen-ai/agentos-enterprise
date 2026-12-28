#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
set -euo pipefail

# ============================================================
# agentos-redis 独立启停脚本（外置 Redis，与 etcd.sh 同构）
#
# Redis 从 ADX coordinator 部署（supervisor 托管服务）中拆出，单独管理 unit 生命周期：
#   - 仅 master 节点生成并启动 agentos-redis.service（与 coordinator 部署同节点）
#   - 生命周期随 ./agentos.sh init / deinit（bootstrap 基础设施），不随 up/down
#   - ADX coordinator 经 redis_url 外置接入（agent_runtime_deploy.sh 不再生成 redis 服务）
#   - 二进制复用 ADX release 内的 redis-server（agent-runtime install 解压）
#   - 数据落 /var/lib/agentos/redis（AOF），down/deinit 保留数据
#   - 内置 Redis 依赖可信网络，单机监听回环，多机同时监听 Master 节点地址
#
# 用法:
#   ./redis.sh up      # 生成并启动 redis unit（非 master 节点跳过）
#   ./redis.sh down    # 停止并删除 redis unit（保留 /var/lib/agentos/redis 数据）
#   ./redis.sh check   # 探测 redis 是否可达（供 agentos.sh up 前置检查）
#   ./redis.sh status  # 查询本机 redis 服务状态（供 agentos.sh status 委托调用）
#   ./redis.sh clean   # 清理 redis 数据（危险操作，需交互确认）
# ============================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PYTHON_VERSION="${PYTHON_VERSION:-3.11}"
AGENT_RUNTIME_CONFIG_PY="${SCRIPT_DIR}/scripts/config.py"
AGENT_RUNTIME_REDIS_SVC="agentos-redis"
AGENT_RUNTIME_REDIS_UNIT="/etc/systemd/system/${AGENT_RUNTIME_REDIS_SVC}.service"
AGENT_RUNTIME_REDIS_DATA_DIR="/var/lib/agentos/redis"
AGENT_RUNTIME_REDIS_ETC_DIR="/etc/agentos"
AGENT_RUNTIME_REDIS_CONF="${AGENT_RUNTIME_REDIS_ETC_DIR}/redis.conf"
# 旧版本曾把 common 证书复制到这里供开机自启引用。现在 unit 不再开机自启，
# 私钥只允许留在 tmpfs；保留该路径仅用于 down/clean 清理历史残留副本。
AGENT_RUNTIME_REDIS_TLS_DIR="${AGENT_RUNTIME_REDIS_ETC_DIR}/redis-tls"
# 与 agent-runtime 部署同端口（ADX_REDIS_PORT），master/worker 及 coordinator 引用保持一致
ADX_REDIS_PORT="${ADX_REDIS_PORT:-6379}"
YR_HEALTH_CHECK_RETRIES="${YR_HEALTH_CHECK_RETRIES:-30}"

# 旧托管 Redis（supervisor 内嵌）的数据位置：up 时自动迁移到独立目录（一次性）
AGENT_RUNTIME_REDIS_LEGACY_DATA_DIR="${ADX_DATA_DIR:-/opt/adx/data}/redis"

# ===== 日志函数 =====
info()    { echo -e "\033[36m=== $@ ===\033[0m"; }
success() { echo -e "\033[32m✅ $@ ===\033[0m"; }
warning() { echo -e "\033[33m⚠️  $@ ===\033[0m"; }
error()   { echo -e "\033[31m❌ $@ ===\033[0m"; exit 1; }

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

# ===== Redis TLS =====
# 严格模式下 Redis 服务端使用 common 档位并启用 mTLS（tls-auth-clients yes）；
# 客户端（ADX 与 redis-cli）使用 internal 档位证书，与服务端私钥分离。
REDIS_TLS_ENABLED=0
REDIS_TLS_CA=""
REDIS_TLS_CERT=""
REDIS_TLS_KEY=""
REDIS_CLIENT_TLS_CERT=""
REDIS_CLIENT_TLS_KEY=""
REDIS_BIND_IP="127.0.0.1"
REDIS_BIND_ADDRS="127.0.0.1"
REDIS_TLS_CIPHERS="ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305"
REDIS_TLS_CIPHERSUITES="TLS_AES_128_GCM_SHA256:TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256"

# $1=0 时为只读 status 探测：材料缺失返回非零并复位变量，而不是 exit。
_redis_tls_material() {
    local fatal="${1:-1}"
    REDIS_TLS_ENABLED=0
    REDIS_TLS_CA=""
    REDIS_TLS_CERT=""
    REDIS_TLS_KEY=""
    REDIS_CLIENT_TLS_CERT=""
    REDIS_CLIENT_TLS_KEY=""

    local cert_path runtime envfile
    cert_path=$(_yr_cfg security-certificate-path 2>/dev/null || true)
    [ -n "${cert_path}" ] || return 0

    REDIS_TLS_ENABLED=1
    if [ -n "${AGENTOS_CERT_COMMON_CERT:-}" ] \
        && [ -n "${AGENTOS_CERT_COMMON_KEY:-}" ] \
        && [ -n "${AGENTOS_CERT_CA:-}" ]; then
        REDIS_TLS_CA="${AGENTOS_CERT_CA}"
        REDIS_TLS_CERT="${AGENTOS_CERT_COMMON_CERT}"
        REDIS_TLS_KEY="${AGENTOS_CERT_COMMON_KEY}"
    else
        runtime="${AGENTOS_CERT_RUNTIME_DIR:-/run/agentos/certs}"
        envfile="${runtime}/material.env"
        if [ -f "${envfile}" ]; then
            set -a
            # shellcheck source=/dev/null
            . "${envfile}"
            set +a
        fi
        REDIS_TLS_CA="${AGENTOS_CERT_CA:-}"
        REDIS_TLS_CERT="${AGENTOS_CERT_COMMON_CERT:-}"
        REDIS_TLS_KEY="${AGENTOS_CERT_COMMON_KEY:-}"
    fi

    # 不提供持久磁盘 fallback：unit 开机自启，明文私钥只允许来自开机重建的 tmpfs 副本。
    # 客户端证书使用 internal 档位，只接受 material.env 指向的 tmpfs 副本。

    runtime="${runtime:-${AGENTOS_CERT_RUNTIME_DIR:-/run/agentos/certs}}"
    REDIS_CLIENT_TLS_CERT="${AGENTOS_CERT_INTERNAL_CERT:-${runtime}/internal/server.crt}"
    REDIS_CLIENT_TLS_KEY="${AGENTOS_CERT_INTERNAL_KEY:-${runtime}/internal/server.key}"
    # 不提供磁盘 fallback：Redis 客户端私钥只允许来自 tmpfs。

    local file
    for file in "${REDIS_TLS_CA}" "${REDIS_TLS_CERT}" "${REDIS_TLS_KEY}" "${REDIS_CLIENT_TLS_CERT}" "${REDIS_CLIENT_TLS_KEY}"; do
        if [ -z "${file}" ] || [ ! -r "${file}" ]; then
            if [ "${fatal}" = "0" ]; then
                # 只读调用方（status）据返回值输出 failed，避免 error() 让整行状态消失。
                REDIS_TLS_ENABLED=0
                REDIS_TLS_CA=""
                REDIS_TLS_CERT=""
                REDIS_TLS_KEY=""
                REDIS_CLIENT_TLS_CERT=""
                REDIS_CLIENT_TLS_KEY=""
                return 1
            fi
            error "strict mode enabled but common certificate material is missing (ca/cert/key); run './agentos.sh init' first"
        fi
    done
}

# 明文私钥只允许停留在部署侧 tmpfs（AGENTOS_CERT_RUNTIME_DIR），不落磁盘。
_redis_stage_tls_material() {
    # 私钥只允许保存在 tmpfs；清理旧版本可能落盘的持久副本。
    rm -f \
        "${AGENT_RUNTIME_REDIS_TLS_DIR}/ca.crt" \
        "${AGENT_RUNTIME_REDIS_TLS_DIR}/server.crt" \
        "${AGENT_RUNTIME_REDIS_TLS_DIR}/server.key" 2>/dev/null || true
}

# 本机 IPv4 地址列表（用于在多 master 拓扑中选出本机 master IP）。
_redis_local_ips() {
    if command -v hostname >/dev/null 2>&1; then
        hostname -I 2>/dev/null | tr ' ' '
'
    fi
    if command -v ip >/dev/null 2>&1; then
        ip -4 -o addr show 2>/dev/null | awk '{print $4}' | cut -d/ -f1
    fi
}

_redis_bind_ip() {
    local single_node master node ip
    single_node=$(_yr_cfg single-node 2>/dev/null || echo "0")
    if [ "${single_node}" = "1" ]; then
        REDIS_BIND_IP="127.0.0.1"
        REDIS_BIND_ADDRS="127.0.0.1"
        export REDIS_BIND_IP REDIS_BIND_ADDRS
        return 0
    fi

    local -a local_ips=()
    while IFS= read -r ip; do
        [ -n "${ip}" ] && local_ips+=("${ip}")
    done < <(_redis_local_ips)

    for node in $(_yr_cfg master-nodes 2>/dev/null || true); do
        for ip in "${local_ips[@]}"; do
            if [ "${node}" = "${ip}" ]; then
                REDIS_BIND_IP="${node}"
                # 本机 ADX 默认经 127.0.0.1 访问；同时保留节点 IP 供 worker 访问。
                REDIS_BIND_ADDRS="127.0.0.1 ${node}"
                export REDIS_BIND_IP REDIS_BIND_ADDRS
                return 0
            fi
        done
    done

    # 兼容 master_nodes 写成通配地址的单机调试配置：选本机非回环地址。
    master=$(_yr_cfg coordinator-ip 2>/dev/null || true)
    case "${master}" in
        0.0.0.0|::|\[::\])
            for ip in "${local_ips[@]}"; do
                case "${ip}" in
                    127.*|0.0.0.0|::*) ;;
                    *) master="${ip}"; break ;;
                esac
            done
            ;;
    esac
    [ -n "${master}" ] || error "Cannot determine a local master IP for Redis bind"
    case "${master}" in
        0.0.0.0|::|\[::\]) error "Redis bind IP must not be a wildcard address: ${master}" ;;
    esac
    # 回退值必须是本机地址，否则 redis-server 会因 Cannot assign requested address 启动失败。
    local master_is_local=0
    for ip in "${local_ips[@]}"; do
        [ "${ip}" = "${master}" ] && { master_is_local=1; break; }
    done
    [ "${master_is_local}" = "1" ] \
        || error "master IP ${master} is not an address of this host; cannot determine a local Redis bind IP"
    warning "no local master IP matched master_nodes; falling back to ${master}"
    REDIS_BIND_IP="${master}"
    if [ "${master}" = "127.0.0.1" ]; then
        REDIS_BIND_ADDRS="127.0.0.1"
    else
        REDIS_BIND_ADDRS="127.0.0.1 ${master}"
    fi
    export REDIS_BIND_IP REDIS_BIND_ADDRS
}

# ===== 定位 redis-server（显式路径 → ADX release → 系统 PATH） =====
_redis_bin_path() {
    local bin_path
    if [ -n "${REDIS_BIN_PATH:-}" ]; then
        [ -x "${REDIS_BIN_PATH}" ] || return 1
        echo "${REDIS_BIN_PATH}"
        return 0
    fi
    bin_path="${ADX_PACKAGE_DIR:-/opt/adx/current}/bin/redis-server"
    if [ -x "${bin_path}" ]; then
        echo "${bin_path}"
        return 0
    fi
    if command -v redis-server >/dev/null 2>&1; then
        command -v redis-server
        return 0
    fi
    return 1
}

# ===== SELinux 标签修复（幂等，尽力而为） =====
# ADX release 经 mktemp(/tmp) 解压安装，二进制可能带 user_tmp_t 标签；
# Enforcing 下 systemd(init_t) 无法 exec 该类型（服务 203/EXEC，且 auditd 异常时无 AVC 日志可查）。
# 修复为 bin_t（与 /usr/bin 一致）；SELinux 不可用/Disabled/标签已正确时跳过。
_redis_ensure_bin_label() {
    command -v getenforce >/dev/null 2>&1 || return 0
    [ "$(getenforce 2>/dev/null)" = "Disabled" ] && return 0
    local bin_path cur_type
    bin_path=$(_redis_bin_path 2>/dev/null) || return 0
    cur_type=$(stat -c %C "${bin_path}" 2>/dev/null | cut -d: -f3)
    [ -z "${cur_type}" ] && return 0
    [ "${cur_type}" = "bin_t" ] && return 0
    info "fixing SELinux label on redis binaries (${cur_type} -> bin_t): ${bin_path}"
    chcon -t bin_t "${bin_path}" 2>/dev/null \
        || warning "chcon failed on ${bin_path}; under Enforcing, ${AGENT_RUNTIME_REDIS_SVC} may fail with 203/EXEC"
    [ -x "${bin_path%/}/redis-cli" ] \
        && chcon -t bin_t "${bin_path%/}/redis-cli" 2>/dev/null || true
}

# ===== 二进制权限收紧（幂等，仅 ADX release 内的 redis-server） =====
# 整改要求 redis-server 权限 550；对齐 etcd 独立安装器落盘即 555 的先例（etcd/install.py）。
# 与 _redis_ensure_bin_label 同为部署侧兜底：发布包统一 0755 落盘（agent-dx package.py），
# 重装后权限回退，每次 up 重新收紧。自备二进制（REDIS_BIN_PATH / 系统 PATH）不属发布管理范围，不改动。
_redis_ensure_bin_perm() {
    local bin_path release_bin cur_perm
    bin_path=$(_redis_bin_path 2>/dev/null) || return 0
    release_bin="${ADX_PACKAGE_DIR:-/opt/adx/current}/bin/redis-server"
    [ "${bin_path}" = "${release_bin}" ] || return 0
    [ -x "${bin_path}" ] || return 0
    # 降权：组对齐先于权限短路——漂移场景（已 550 但属组 root）也要修复（幂等）。
    # 不交属主：属主对自有文件可 chmod，交出即开放"改写二进制 + root 侧 status
    # 执行 --version"的本地提权面；root:agentos 550 的组 r-x 已满足 User=agentos 执行。
    chown root:agentos "${bin_path}" 2>/dev/null \
        || warning "chown redis-server failed (service runs as agentos): ${bin_path}"
    cur_perm=$(stat -c '%a' "${bin_path}" 2>/dev/null) || return 0
    [ "${cur_perm}" = "550" ] && return 0
    info "tightening redis-server permission (${cur_perm} -> 550): ${bin_path}"
    chmod 550 "${bin_path}" || warning "chmod 550 failed on ${bin_path}"
}

# ===== 数据目录准备（含旧托管数据一次性迁移） =====
_redis_ensure_data_dir() {
    if [ ! -e "${AGENT_RUNTIME_REDIS_DATA_DIR}" ] && [ -d "${AGENT_RUNTIME_REDIS_LEGACY_DATA_DIR}" ]; then
        mv "${AGENT_RUNTIME_REDIS_LEGACY_DATA_DIR}" "${AGENT_RUNTIME_REDIS_DATA_DIR}"
        info "migrated redis data from legacy managed dir: ${AGENT_RUNTIME_REDIS_LEGACY_DATA_DIR}"
    fi
    mkdir -p "${AGENT_RUNTIME_REDIS_DATA_DIR}"
    # 存量持久化文件回收紧至 0600（整改要求）：aof 段、base rdb、manifest 及 dump.rdb。
    # 新建文件由 unit 的 UMask=0077 约束，此处补齐历史存量；幂等，失败不阻断 up。
    find "${AGENT_RUNTIME_REDIS_DATA_DIR}" -maxdepth 2 -type f \
        \( -name '*.rdb' -o -name '*.aof*' \) -exec chmod 600 {} + \
        || warning "failed to tighten data file permissions under ${AGENT_RUNTIME_REDIS_DATA_DIR}"
    # 存量子目录（appendonlydir 等）同样回收：0177 世代建出的 0600 目录缺 x 位，
    # 属主无法进入，redis 起不来；此处统一修回 0700。只修子目录不动数据目录自身，
    # 保持其现有模式（mindepth 1）；幂等，失败不阻断 up。
    find "${AGENT_RUNTIME_REDIS_DATA_DIR}" -mindepth 1 -maxdepth 2 -type d \
        -exec chmod 700 {} + \
        || warning "failed to fix data subdirectory permissions under ${AGENT_RUNTIME_REDIS_DATA_DIR}"
    # 降权：unit 以 agentos 用户运行，数据目录与存量文件属主对齐（模式保持 600/700 语义不变）
    chown agentos:agentos "${AGENT_RUNTIME_REDIS_DATA_DIR}" 2>/dev/null \
        || warning "chown redis data dir failed: ${AGENT_RUNTIME_REDIS_DATA_DIR}"
    chown -R agentos:agentos "${AGENT_RUNTIME_REDIS_DATA_DIR}" 2>/dev/null \
        || warning "chown -R redis data dir failed: ${AGENT_RUNTIME_REDIS_DATA_DIR}"
}

# 降权：unit 以 agentos 用户运行，启用 TLS 时材料按组只读授权（幂等，仅已启用时执行）。
# 与 etcd.sh _etcd_stage_tls_material 同一契约（deploy/README.zh.md 证书运行目录）：
# 不交属主（common 档私钥 etcd/workspace 共享），运行目录内沿途目录 root:agentos 0750
# 可穿越，材料文件 root:agentos 0640 组只读。redis-server 侧为 REDIS_TLS_*（服务端
# common 档），redis-cli 健康探测侧为 REDIS_CLIENT_TLS_*（internal 档，root 读取不受
# 影响，同批授权）。
# 上溯边界收敛到证书运行目录（${AGENTOS_CERT_RUNTIME_DIR}）：目录级组授权只作用于
# 运行目录子树（含根，到达时授权后结束），不触碰任何祖先系统目录（运行目录允许位于
# /dev/shm；UT 以 tmp_path 为材料目录时同理）——防止对 /dev、/dev/shm、/tmp 等执行
# chgrp/chmod 造成宿主级权限破坏。目录树之外的文件仍按契约做文件级 0640 组读授权
# （材料为启动必读输入，不因路径自定义而跳过）。
_redis_ensure_tls_group_read() {
    [ "${REDIS_TLS_ENABLED}" = "1" ] || return 0
    local tls_file tls_parent tls_root
    tls_root="${AGENTOS_CERT_RUNTIME_DIR:-/run/agentos/certs}"
    for tls_file in "${REDIS_TLS_CA}" "${REDIS_TLS_CERT}" "${REDIS_TLS_KEY}" \
        "${REDIS_CLIENT_TLS_CERT}" "${REDIS_CLIENT_TLS_KEY}"; do
        [ -n "${tls_file}" ] && [ -f "${tls_file}" ] || continue
        tls_parent="$(dirname "${tls_file}")"
        while [ "${tls_parent}" != "/" ] && [ "${tls_parent}" != "." ]; do
            # 授权链止于运行目录：到达运行目录根时先对其授权再结束（旧版
            # prepare 或权限漂移产生的 0700 root:root 根目录由 up 兜底修复，
            # 否则 agentos 穿不进、子树授权全部无效）；材料位于运行目录之外
            # 时不对任何祖先授权（warning 提示人工核对路径，防止静默漏授权）。
            case "${tls_parent}" in
                "${tls_root}")
                    chgrp agentos "${tls_parent}" 2>/dev/null \
                        && chmod 0750 "${tls_parent}" 2>/dev/null || true
                    break
                    ;;
                "${tls_root}"/*) ;;
                *)
                    warning "TLS material '${tls_file}' is outside runtime dir '${tls_root}'; skipping ancestor grants for it"
                    break
                    ;;
            esac
            chgrp agentos "${tls_parent}" 2>/dev/null \
                && chmod 0750 "${tls_parent}" 2>/dev/null || true
            tls_parent="$(dirname "${tls_parent}")"
        done
        chgrp agentos "${tls_file}" 2>/dev/null \
            && chmod 0640 "${tls_file}" 2>/dev/null || true
    done
}

# ===== 生成 redis.conf（0600；日志走 journald） =====
_redis_generate_conf() {
    local port_lines="" tls_lines="" protection=yes
    [ "${REDIS_BIND_ADDRS}" = "127.0.0.1" ] || protection=no
    if [ "${REDIS_TLS_ENABLED}" = "1" ]; then
        port_lines="port 0
tls-port ${ADX_REDIS_PORT}"
        tls_lines="tls-cert-file ${REDIS_TLS_CERT}
tls-key-file ${REDIS_TLS_KEY}
tls-ca-cert-file ${REDIS_TLS_CA}
tls-auth-clients yes
tls-protocols \"TLSv1.2 TLSv1.3\"
tls-ciphers \"${REDIS_TLS_CIPHERS}\"
tls-ciphersuites \"${REDIS_TLS_CIPHERSUITES}\""
    else
        port_lines="port ${ADX_REDIS_PORT}"
    fi
    cat > "${AGENT_RUNTIME_REDIS_CONF}" <<EOF
bind ${REDIS_BIND_ADDRS}
${port_lines}
${tls_lines}
protected-mode ${protection}
dir ${AGENT_RUNTIME_REDIS_DATA_DIR}
appendonly yes
appendfsync everysec
pidfile /run/agentos-redis/${AGENT_RUNTIME_REDIS_SVC}.pid
daemonize no
supervised no
logfile ""
EOF
    chmod 600 "${AGENT_RUNTIME_REDIS_CONF}"
    # 降权：unit 以 agentos 用户运行，conf 属主对齐（600 模式须属主可读）
    chown agentos:agentos "${AGENT_RUNTIME_REDIS_CONF}" 2>/dev/null \
        || warning "chown redis conf failed: ${AGENT_RUNTIME_REDIS_CONF}"
}

# ===== 生成 systemd unit =====
_redis_generate_unit() {
    local redis_bin
    redis_bin=$(_redis_bin_path) \
        || error "Cannot locate redis-server; run './agentos.sh install' (agent-runtime) first or set REDIS_BIN_PATH"
    cat > "${AGENT_RUNTIME_REDIS_UNIT}" <<EOF
[Unit]
Description=AgentOS external Redis Service
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User=agentos
# 显式声明运行组：证书材料 root:agentos 0640 与属主对齐目录的组读依赖进程
# 持有 agentos 组身份。缺省时 systemd 取用户主组+附加组——外部创建的 agentos
# 用户主组可能不是 agentos；显式 Group= 使组缺失时 unit 启动即刻失败（fail-fast），
# 替代运行期 30 秒健康超时的远因排障。
Group=agentos
# 私有运行目录：/run/agentos 为全节点共享（certs tmpfs、其他组件 pid），
# RuntimeDirectory 在 unit 停止时会递归删除目录，必须指向 redis 专属路径
RuntimeDirectory=agentos-redis
ExecStart=${redis_bin} ${AGENT_RUNTIME_REDIS_CONF}
Restart=on-failure
RestartSec=5s
TimeoutStartSec=0
# rdb/aof/manifest 由本进程创建，整改要求 0600。UMask 必须用 0077 而非 0177：
# 0177 多剥的 owner-x 位对文件无意义（0666 无 x），却把进程自建目录压成 0600
# （0777 & ~0177 = 0600）——目录缺 x 位属主自己也无法进入，首启建 appendonlydir
# 即 "Error moving temp append only file: Permission denied"（root 世代被
# CAP_DAC_OVERRIDE 掩盖，降权后必现）。0077 下文件 0600、目录 0700，语义两全。
UMask=0077
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF
}

# Use PING for local and remote readiness, including the first Worker startup.
_redis_cli() {
    local host="$1" bin cli
    shift
    bin=$(_redis_bin_path 2>/dev/null) || bin=""
    cli="${bin%/*}/redis-cli"
    if [ -z "${bin}" ] || [ ! -x "${cli}" ]; then
        cli=$(command -v redis-cli) || return 1
    fi
    local -a args=(--raw -h "${host}" -p "${ADX_REDIS_PORT}")
    if [ "${REDIS_TLS_ENABLED}" = "1" ]; then
        args+=(--tls --cacert "${REDIS_TLS_CA}"
            --cert "${REDIS_CLIENT_TLS_CERT}" --key "${REDIS_CLIENT_TLS_KEY}")
    fi
    timeout 3 "${cli}" "${args[@]}" "$@"
}

_redis_ping() {
    [ "$(_redis_cli "${1:-${REDIS_BIND_IP}}" PING 2>/dev/null)" = PONG ]
}

_redis_wait_healthy() {
    local i
    for i in $(seq 1 "${YR_HEALTH_CHECK_RETRIES}"); do
        if _redis_ping; then
            return 0
        fi
        sleep 1
    done
    return 1
}

# ===== up: 角色推导 → 数据/配置 → 生成 unit → 启动并设置开机自启 → 健康检查 =====
# 平滑升级：up 保留已有数据；旧托管 Redis（supervisor 内嵌）的数据自动迁移。
redis_up() {
    [ -f "${AGENT_RUNTIME_CONFIG_PY}" ] || error "config parser not found: ${AGENT_RUNTIME_CONFIG_PY}"
    _yr_has_systemd || error "systemd not available; redis.sh requires systemd"

    if ! _yr_cfg is-master-node; then
        info "This host is NOT a master node, skipping ${AGENT_RUNTIME_REDIS_SVC}"
        return 0
    fi

    info "This host is a master node, generating ${AGENT_RUNTIME_REDIS_SVC} unit"
    _redis_tls_material
    _redis_bind_ip
    _redis_stage_tls_material
    mkdir -p "${AGENT_RUNTIME_REDIS_ETC_DIR}"
    _redis_ensure_data_dir
    _redis_ensure_tls_group_read
    _redis_generate_conf
    _redis_generate_unit
    _redis_ensure_bin_label
    _redis_ensure_bin_perm
    systemctl daemon-reload
    local marker="${AGENT_RUNTIME_REDIS_ETC_DIR}/redis-applied.sha256" fingerprint
    local -a files=("${AGENT_RUNTIME_REDIS_CONF}" "${AGENT_RUNTIME_REDIS_UNIT}")
    if [ "${REDIS_TLS_ENABLED}" = 1 ]; then
        files+=("${REDIS_TLS_CA}" "${REDIS_TLS_CERT}" "${REDIS_TLS_KEY}")
    fi
    fingerprint=$(sha256sum "${files[@]}" | sha256sum | awk '{print $1}')
    # 证书只存在于 tmpfs，开机时由 agentos-certs-prepare.service 从 /run
    # 证书源重建（Platform 集成部署以弱依赖排在 platform-security-materialize
    # 之后；独立部署由运维/外部机制提供 /run 材料）；本 unit 通过 drop-in
    # 依赖该准备服务，因此可以安全地设置开机自启。
    systemctl enable "${AGENT_RUNTIME_REDIS_SVC}" >/dev/null 2>&1 \
        || warning "Failed to enable ${AGENT_RUNTIME_REDIS_SVC} for boot"
    if [ -f "${marker}" ] && [ "$(cat "${marker}")" = "${fingerprint}" ]; then
        systemctl start "${AGENT_RUNTIME_REDIS_SVC}"
    else
        systemctl restart "${AGENT_RUNTIME_REDIS_SVC}"
    fi

    _redis_wait_healthy \
        || error "${AGENT_RUNTIME_REDIS_SVC} not healthy, see: journalctl -u ${AGENT_RUNTIME_REDIS_SVC}"
    # Older PR builds published the tenant token to Redis and installed a dedicated nft table.
    # Their marker stored sha256sum output with filenames. Retire only those managed artifacts.
    if [ -f "${marker}" ] && grep -Fq "  ${AGENT_RUNTIME_REDIS_CONF}" "${marker}"; then
        local deleted rules="${AGENT_RUNTIME_REDIS_ETC_DIR}/redis-access.nft"
        deleted=$(_redis_cli "${REDIS_BIND_IP}" DEL "agentos:${ADX_NAMESPACE:-adx}:bootstrap:tenant-key")
        [[ "${deleted}" =~ ^[01]$ ]] || error "Failed to retire the legacy Redis bootstrap key"
        if [ -f "${rules}" ] && grep -Fxq 'add table ip agentos_redis' "${rules}"; then
            command -v nft >/dev/null || error "nft is needed to remove the previous agentos_redis table"
            if nft list table ip agentos_redis >/dev/null 2>&1; then nft delete table ip agentos_redis; fi
            rm -f "${rules}"
        fi
    fi
    printf '%s\n' "${fingerprint}" > "${marker}"
    success "${AGENT_RUNTIME_REDIS_SVC} up (data at ${AGENT_RUNTIME_REDIS_DATA_DIR})"
}

# ===== down: disable → 删除 unit（保留 /var/lib/agentos/redis 数据） =====
# down 只停服务、删 unit，保留数据（AOF 已落盘，优雅停止不丢数据），便于 restart。
# 清数据仅由显式 ./redis.sh clean 完成。
redis_down() {
    _yr_has_systemd || { warning "systemd not available, nothing to stop"; return 0; }

    systemctl disable --now "${AGENT_RUNTIME_REDIS_SVC}" 2>/dev/null || true
    rm -f "${AGENT_RUNTIME_REDIS_UNIT}"
    systemctl reset-failed "${AGENT_RUNTIME_REDIS_SVC}" 2>/dev/null || true
    systemctl daemon-reload
    # unit 已删除；清理旧版本可能落盘的证书副本（当前版本不再写入），
    # 只删管理的三个文件，保留运维自备的证书等其他内容。
    rm -f "${AGENT_RUNTIME_REDIS_TLS_DIR}/ca.crt" \
        "${AGENT_RUNTIME_REDIS_TLS_DIR}/server.crt" \
        "${AGENT_RUNTIME_REDIS_TLS_DIR}/server.key"
    success "${AGENT_RUNTIME_REDIS_SVC} down (data preserved at ${AGENT_RUNTIME_REDIS_DATA_DIR})"
}

# ===== check: 探测 redis 是否可达（供 agentos.sh up 前置检查调用） =====
# master 节点探测本机 127.0.0.1；非 master 节点探测 coordinator-ip（worker 经网络接入 master 侧 Redis）。
# 不可达返回 1，调用方据此提示用户先执行 init。
redis_check() {
    [ -f "${AGENT_RUNTIME_CONFIG_PY}" ] || error "config parser not found: ${AGENT_RUNTIME_CONFIG_PY}"
    _redis_tls_material

    local host
    if _yr_cfg is-master-node 2>/dev/null; then
        _redis_bind_ip
        host="${REDIS_BIND_IP}"
    else
        host=$(_yr_cfg coordinator-ip 2>/dev/null || echo "")
        [ -n "${host}" ] || error "Cannot determine master IP (master_nodes) from config.yaml"
    fi

    if _redis_ping "${host}"; then
        info "redis reachable at ${host}:${ADX_REDIS_PORT} (tls=${REDIS_TLS_ENABLED})"
        return 0
    fi
    warning "redis not reachable at ${host}:${ADX_REDIS_PORT} (tls=${REDIS_TLS_ENABLED})"
    return 1
}

# ===== status: 查询本机 redis 服务状态（供 agentos.sh status 委托调用） =====
# 输出机器可读单行：组件名|服务名|状态|详情|版本
#   状态取值：running / stopped / failed / n/a
#   - 非 master 节点：n/a
#   - master 节点但无 systemd：stopped
#   - unit 文件不存在（down/deinit 后）：stopped
#   - unit active 且 PING 通：running
#   - unit active 但 PING 不通：failed
#   - unit 非 active：stopped
#   版本号从 redis-server --version 提取，获取失败显示 -
redis_status() {
    [ -f "${AGENT_RUNTIME_CONFIG_PY}" ] || error "config parser not found: ${AGENT_RUNTIME_CONFIG_PY}"

    local redis_ver="-" redis_bin
    redis_bin=$(_redis_bin_path 2>/dev/null) || redis_bin=""
    if [ -n "${redis_bin}" ] && [ -x "${redis_bin}" ]; then
        redis_ver=$("${redis_bin}" --version 2>/dev/null | sed -nE 's/.*v=([^ ]+).*/\1/p' || true)
        [ -z "${redis_ver}" ] && redis_ver="-"
    fi

    if ! _yr_cfg is-master-node 2>/dev/null; then
        echo "redis|${AGENT_RUNTIME_REDIS_SVC}.service|n/a|not master node|${redis_ver}"
        return 0
    fi

    if ! _yr_has_systemd; then
        echo "redis|${AGENT_RUNTIME_REDIS_SVC}.service|stopped|systemd required|${redis_ver}"
        return 0
    fi

    if [ ! -f "${AGENT_RUNTIME_REDIS_UNIT}" ]; then
        echo "redis|${AGENT_RUNTIME_REDIS_SVC}.service|stopped|unit not found|${redis_ver}"
        return 0
    fi
    # status 只读：证书材料缺失时输出 failed + 原因，不能 error() 退出，
    # 否则 agentos.sh status 过滤后整行消失，运维看不到真实原因。
    if ! _redis_tls_material 0; then
        echo "redis|${AGENT_RUNTIME_REDIS_SVC}.service|failed|certificate material missing (ca/cert/key); run './agentos.sh init'|${redis_ver}"
        return 1
    fi
    _redis_bind_ip

    # is-failed 优先：failed 状态下 is-active 也会返回非 active，先判 failed 避免误判
    if systemctl is-failed --quiet "${AGENT_RUNTIME_REDIS_SVC}" 2>/dev/null; then
        echo "redis|${AGENT_RUNTIME_REDIS_SVC}.service|failed|unit failed|${redis_ver}"
        return 1
    fi

    local unit_state
    unit_state=$(systemctl is-active "${AGENT_RUNTIME_REDIS_SVC}" 2>/dev/null || true)

    if [ "${unit_state}" = "active" ]; then
        if _redis_ping; then
            local scheme="redis"
            [ "${REDIS_TLS_ENABLED}" = "1" ] && scheme="rediss"
            echo "redis|${AGENT_RUNTIME_REDIS_SVC}.service|running|${scheme}://${REDIS_BIND_IP}:${ADX_REDIS_PORT}|${redis_ver}"
            return 0
        fi
        echo "redis|${AGENT_RUNTIME_REDIS_SVC}.service|failed|unit active, ping failed|${redis_ver}"
        return 1
    fi

    echo "redis|${AGENT_RUNTIME_REDIS_SVC}.service|stopped|unit inactive|${redis_ver}"
    return 0
}

# ===== clean: 清理 redis 数据（显式操作，需交互确认） =====
# 平滑升级场景下 up 保留数据，clean 仅在需要彻底重置 redis 时显式调用。
# 例如：集群状态损坏修复、全新 bootstrap。清空数据目录后，下次 up 从空库启动。
redis_clean() {
    local assume_yes=0
    while [ $# -gt 0 ]; do
        case "$1" in
            -y|--yes) assume_yes=1; shift ;;  # 跳过交互确认
            -h|--help)
                cat << EOF
Usage: ./$(basename "$0") clean [-y|--yes]
  清理 /var/lib/agentos/redis 数据，清空后下次 up 以空库启动
  -y, --yes  跳过交互确认直接清理
EOF
                return 0
                ;;
            *) error "Unknown option for clean: $1" ;;
        esac
    done

    if [ ! -d "${AGENT_RUNTIME_REDIS_DATA_DIR}" ]; then
        info "redis data directory does not exist: ${AGENT_RUNTIME_REDIS_DATA_DIR}"
        return 0
    fi

    # 交互确认（-y/--yes 跳过）
    info "WARNING: This will DELETE all redis data at ${AGENT_RUNTIME_REDIS_DATA_DIR}"
    info "This is needed only for: corrupted cluster state reset, or fresh re-bootstrap."
    info "For smooth restart, use 'down' + 'up' (data preserved)."
    if [ "${assume_yes}" != "1" ]; then
        local confirm=""
        read -r -p "Type 'yes' to confirm deletion: " confirm || true
        if [ "${confirm}" != "yes" ]; then
            warning "Aborted, redis data preserved"
            return 0
        fi
    fi

    info "Cleaning redis data directory: ${AGENT_RUNTIME_REDIS_DATA_DIR}"
    rm -rf "${AGENT_RUNTIME_REDIS_DATA_DIR:?}"/*
    success "redis data cleaned: ${AGENT_RUNTIME_REDIS_DATA_DIR}"
}

print_help() {
    cat << EOF
Usage: ./$(basename "$0") <COMMAND>

agentos-redis 独立启停脚本（外置 Redis，与 etcd.sh 同构）。
Redis 从 ADX coordinator 部署（supervisor 托管）中拆出：
  - 生命周期随 ./agentos.sh init / deinit，不随 up/down
  - ADX coordinator 经 redis_url 外置接入

角色推导读取 ~/.agentos/deploy/config.yaml：
  - 仅 master 节点生成并启动 agentos-redis.service（非 master 节点跳过）
  - redis-server 二进制复用 ADX release（/opt/adx/current/bin），可用 REDIS_BIN_PATH 覆盖
  - 数据 /var/lib/agentos/redis（AOF）

Commands:
  up              生成并启动 agentos-redis.service（非 master 节点跳过）
                  保留已有数据；旧托管 Redis（supervisor 内嵌）的数据自动迁移
  down            停止并删除 agentos-redis.service（保留 /var/lib/agentos/redis 数据）
                  便于 restart 反复使用；清数据仅由显式 clean 完成
  check           探测 redis 是否可达（master 探测本机，非 master 探测 coordinator-ip）
                  供 agentos.sh up 前置检查调用；可达返回 0，不可达返回 1
  status          查询本机 redis 服务状态（供 agentos.sh status 委托调用）
  clean           清理 redis 数据目录（交互确认，-y/--yes 跳过确认）
                  适用场景：集群状态损坏修复、全新 re-bootstrap
                  平滑重启不需 clean，down + up 即可保留数据恢复

Environment:
  ADX_REDIS_PORT            redis 端口（默认 6379，与 agent-runtime 部署一致）
  REDIS_BIN_PATH            redis-server 显式路径（默认 ADX release 内）
  PYTHON_VERSION         Python 版本（默认 3.11）
  YR_HEALTH_CHECK_RETRIES   up 健康检查重试次数（默认 30，每次 1s）

Examples:
  # 平滑重启（保留数据）
  ./redis.sh down
  ./redis.sh up

  # 彻底重置（清空数据）
  ./redis.sh down
  ./redis.sh clean -y
  ./redis.sh up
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
        up)         redis_up "$@" ;;
        down)       redis_down "$@" ;;
        check)      redis_check "$@" ;;
        status)     redis_status "$@" ;;
        clean)      redis_clean "$@" ;;
        -h|--help)  print_help ;;
        *)          error "Unknown command: ${cmd} (use 'up', 'down', 'check', 'status', or 'clean')" ;;
    esac
}

main "$@"
