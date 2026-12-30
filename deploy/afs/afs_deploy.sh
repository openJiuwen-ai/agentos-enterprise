#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
set -euo pipefail
set -E

# ============================================================
# AFS (OwnerFs) workspace 存储部署脚本 — deploy/afs 模块主体
# 替代 workspace-storage（autofs + NFS）。设计依据: afs-deploy-adaptation-plan.md
# 接口契约: agent-dx issue #91（同路径/同字段对齐 #85，错误码 etcd_unavailable→meta_unavailable）
#
# 用法:
#   ./afs_deploy.sh install
#   ./afs_deploy.sh up
#   ./afs_deploy.sh down
#   ./afs_deploy.sh restart
#   ./afs_deploy.sh uninstall
#   ./afs_deploy.sh status
#   ./afs_deploy.sh clean            # 彻底清数据/证书/workspace 数据（交互确认）
#   ./afs_deploy.sh user-init <owner> [--home <dir>] [--print-data-dir]  # create-user 工作区供给钩子
#   ./afs_deploy.sh user-exists <owner>                # create-user 存在性探测（exit 0=存在/1=不存在）
#   ./afs_deploy.sh user-delete <owner>                # create-user --force 钩子（API 删除）
# ============================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CMD=""
BIND_IP="${BIND_IP:-}"

# ===== 日志函数（与 agentos.sh / workspace-storage 一致）=====
info()    { echo -e "\033[36m=== $@ ===\033[0m" >&2; }
success() { echo -e "\033[32m✅ $@\033[0m" >&2; }
warning() { echo -e "\033[33m⚠️  $@\033[0m" >&2; }
# _AFS_ERROR_EMITTED: error() 已给出人话错误时，ERR trap 不再重复打印调用栈噪音
_AFS_ERROR_EMITTED=""
error() {
    # user-exists reserves exit 1 for a confirmed absence.
    if [ "${CMD:-}" = "user-exists" ]; then error_exit 2 "$@"; fi
    error_exit 1 "$@"
}
error_exit() { local c="$1"; shift; _AFS_ERROR_EMITTED="yes"; echo -e "\033[31m❌ $@\033[0m" >&2; exit "${c}"; }

# ===== 未捕获失败的兜底诊断 =====
_afs_err_trap() {
    local rc=$? i src ln
    # error() 已输出过人话错误（它自己 exit 1 会再次触发 trap），不重复
    [ "${_AFS_ERROR_EMITTED}" = "yes" ] && return 0
    [ "${BASH_SUBSHELL:-0}" -gt 0 ] && return 0
    {
        echo -e "\033[31m❌ afs_deploy.sh 异常退出: exit=${rc} 行=${LINENO}\033[0m"
        echo -e "\033[31m   命令: ${BASH_COMMAND}\033[0m"
        for ((i = 0; i < ${#FUNCNAME[@]}; i++)); do
            case "${FUNCNAME[$i]}" in "" | main | _afs_err_trap) continue ;; esac
            src="${BASH_SOURCE[$i]:-?}"
            ln="${BASH_LINENO[$i]:-?}"
            echo -e "\033[33m     ${FUNCNAME[$i]}() @ ${src}:${ln}\033[0m"
        done
        echo -e "\033[33m   定位: bash -x afs/afs_deploy.sh <cmd>\033[0m"
    } >&2
}
trap _afs_err_trap ERR

# ===== 配置加载（环境变量快照优先，先于 source conf —— 对齐 workspace-storage 防覆盖约定）=====
_afs_load_config() {
    local _env_enabled="${AFS_ENABLED:-}" _env_systemd="${AFS_USE_SYSTEMD:-}" _env_root="${AFS_ROOT:-}"
    local _env_etc="${AFS_ETC_DIR:-}" _env_token="${AFS_WORKSPACE_TOKEN_FILE:-}"
    local _env_meta_grpc="${AFS_META_GRPC_PORT:-}" _env_meta_rest="${AFS_META_REST_PORT:-}"
    local _env_node_grpc="${AFS_NODE_GRPC_PORT:-}" _env_node_rest="${AFS_NODE_REST_PORT:-}"
    local _env_api_listen="${AFS_WORKSPACE_API_LISTEN:-}" _env_api_enabled="${AFS_WORKSPACE_API_ENABLED:-}"
    local _env_init_enabled="${AFS_WORKSPACE_INIT_ENABLED:-}"
    local _env_egress="${AFS_EGRESS_ROOT:-}" _env_data="${AFS_DATA_ROOT:-}"
    local _env_outlet_users="${AFS_OUTLET_USERS_ROOT:-}" _env_outlet_import="${AFS_OUTLET_IMPORT_ROOT:-}"
    local _env_outlet_interval="${AFS_OUTLET_MIRROR_INTERVAL_MS:-}"
    local _env_ownerfs_mount="${AFS_OWNERFS_MOUNT:-}"
    local _env_ownerfs_data="${AFS_OWNERFS_DATA_DIR:-}" _env_ownerfs_adopt="${AFS_OWNERFS_ADOPT_ON_STARTUP:-}"
    local _env_default_user="${AFS_WORKSPACE_DEFAULT_USER:-}"
    local _env_cert_ca="${AGENTOS_CERT_CA:-}" _env_cert="${AGENTOS_CERT_INTERNAL_CERT:-}"
    local _env_cert_key="${AGENTOS_CERT_INTERNAL_KEY:-}"
    local _env_template_dir="${AFS_TEMPLATE_DIR:-}"
    local _env_uid="${AFS_WORKSPACE_DEFAULT_UID:-}" _env_gid="${AFS_WORKSPACE_DEFAULT_GID:-}"
    local _env_fsid="${AFS_NFS_EXPORT_FSID:-}"
    local _env_meta_store="${AFS_META_STORE:-}"
    local _env_meta_etcd="${AFS_META_ETCD_ENDPOINTS:-}"
    local _env_use_adxctl="${AFS_USE_ADXCTL:-}" _env_adxctl="${ADXCTL_BIN:-}" _env_node_id="${AFS_NODE_ID:-}"
    local _env_create_mode="${AFS_CREATE_MODE:-}" _env_load_balance="${AFS_MKDIR_LOAD_BALANCE:-}"
    local _env_log_dir="${AFS_LOG_DIR:-}" _env_log_group="${AFS_LOG_GROUP:-}"
    local _env_quota_enabled="${AFS_QUOTA_ENABLED:-}" _env_quota_interval="${AFS_QUOTA_SCAN_INTERVAL:-}"
    local _env_quota_limit="${AFS_QUOTA_LIMIT_BYTES:-}"
    local _env_quota_state="${AFS_QUOTA_STATE_DIR:-}" _env_quota_timeout="${AFS_QUOTA_OWNER_SCAN_TIMEOUT:-}"
    local _env_quota_workers="${AFS_QUOTA_SCAN_WORKERS:-}"
    local _env_quota_scan_root="${AFS_QUOTA_SCAN_ROOT:-}" _env_quota_terminate="${AFS_QUOTA_TERMINATE:-}"
    local _env_quota_adx_url="${AFS_QUOTA_ADX_URL:-}" _env_quota_adx_token="${AFS_QUOTA_ADX_TOKEN:-}"
    local _env_quota_adx_token_file="${AFS_QUOTA_ADX_TOKEN_FILE:-}"
    local _env_quota_denylist="${AFS_QUOTA_DENYLIST:-}"
    local _env_quota_esc_step="${AFS_QUOTA_ESCALATION_STEP_BYTES:-}" _env_quota_esc_cap="${AFS_QUOTA_ESCALATION_CAP_BYTES:-}"
    local _env_quota_win_ladder="${AFS_QUOTA_WINDOW_LADDER:-}" _env_quota_win_poll="${AFS_QUOTA_WINDOW_POLL:-}"

    local conf_file="${SCRIPT_DIR}/afs.conf"
    if [ -f "${conf_file}" ]; then
        source "${conf_file}"
    fi

    [ -n "${_env_enabled}" ] && AFS_ENABLED="${_env_enabled}"
    [ -n "${_env_systemd}" ] && AFS_USE_SYSTEMD="${_env_systemd}"
    [ -n "${_env_root}" ] && AFS_ROOT="${_env_root}"
    [ -n "${_env_etc}" ] && AFS_ETC_DIR="${_env_etc}"
    [ -n "${_env_token}" ] && AFS_WORKSPACE_TOKEN_FILE="${_env_token}"
    [ -n "${_env_meta_grpc}" ] && AFS_META_GRPC_PORT="${_env_meta_grpc}"
    [ -n "${_env_meta_rest}" ] && AFS_META_REST_PORT="${_env_meta_rest}"
    [ -n "${_env_node_grpc}" ] && AFS_NODE_GRPC_PORT="${_env_node_grpc}"
    [ -n "${_env_node_rest}" ] && AFS_NODE_REST_PORT="${_env_node_rest}"
    [ -n "${_env_api_listen}" ] && AFS_WORKSPACE_API_LISTEN="${_env_api_listen}"
    [ -n "${_env_api_enabled}" ] && AFS_WORKSPACE_API_ENABLED="${_env_api_enabled}"
    [ -n "${_env_init_enabled}" ] && AFS_WORKSPACE_INIT_ENABLED="${_env_init_enabled}"
    [ -n "${_env_egress}" ] && AFS_EGRESS_ROOT="${_env_egress}"
    [ -n "${_env_outlet_users}" ] && AFS_OUTLET_USERS_ROOT="${_env_outlet_users}"
    [ -n "${_env_outlet_import}" ] && AFS_OUTLET_IMPORT_ROOT="${_env_outlet_import}"
    [ -n "${_env_outlet_interval}" ] && AFS_OUTLET_MIRROR_INTERVAL_MS="${_env_outlet_interval}"
    [ -n "${_env_ownerfs_mount}" ] && AFS_OWNERFS_MOUNT="${_env_ownerfs_mount}"
    [ -n "${_env_ownerfs_data}" ] && AFS_OWNERFS_DATA_DIR="${_env_ownerfs_data}"
    [ -n "${_env_ownerfs_adopt}" ] && AFS_OWNERFS_ADOPT_ON_STARTUP="${_env_ownerfs_adopt}"
    [ -n "${_env_data}" ] && AFS_DATA_ROOT="${_env_data}"
    [ -n "${_env_cert_ca}" ] && AGENTOS_CERT_CA="${_env_cert_ca}"
    [ -n "${_env_cert}" ] && AGENTOS_CERT_INTERNAL_CERT="${_env_cert}"
    [ -n "${_env_cert_key}" ] && AGENTOS_CERT_INTERNAL_KEY="${_env_cert_key}"
    [ -n "${_env_template_dir}" ] && AFS_TEMPLATE_DIR="${_env_template_dir}"
    [ -n "${_env_default_user}" ] && AFS_WORKSPACE_DEFAULT_USER="${_env_default_user}"
    [ -n "${_env_uid}" ] && AFS_WORKSPACE_DEFAULT_UID="${_env_uid}"
    [ -n "${_env_gid}" ] && AFS_WORKSPACE_DEFAULT_GID="${_env_gid}"
    [ -n "${_env_fsid}" ] && AFS_NFS_EXPORT_FSID="${_env_fsid}"
    [ -n "${_env_meta_store}" ] && AFS_META_STORE="${_env_meta_store}"
    [ -n "${_env_meta_etcd}" ] && AFS_META_ETCD_ENDPOINTS="${_env_meta_etcd}"
    [ -n "${_env_use_adxctl}" ] && AFS_USE_ADXCTL="${_env_use_adxctl}"
    [ -n "${_env_adxctl}" ] && ADXCTL_BIN="${_env_adxctl}"
    [ -n "${_env_node_id}" ] && AFS_NODE_ID="${_env_node_id}"
    [ -n "${_env_create_mode}" ] && AFS_CREATE_MODE="${_env_create_mode}"
    [ -n "${_env_load_balance}" ] && AFS_MKDIR_LOAD_BALANCE="${_env_load_balance}"
    [ -n "${_env_log_dir}" ] && AFS_LOG_DIR="${_env_log_dir}"
    [ -n "${_env_log_group}" ] && AFS_LOG_GROUP="${_env_log_group}"
    [ -n "${_env_quota_enabled}" ] && AFS_QUOTA_ENABLED="${_env_quota_enabled}"
    [ -n "${_env_quota_interval}" ] && AFS_QUOTA_SCAN_INTERVAL="${_env_quota_interval}"
    [ -n "${_env_quota_limit}" ] && AFS_QUOTA_LIMIT_BYTES="${_env_quota_limit}"
    [ -n "${_env_quota_state}" ] && AFS_QUOTA_STATE_DIR="${_env_quota_state}"
    [ -n "${_env_quota_timeout}" ] && AFS_QUOTA_OWNER_SCAN_TIMEOUT="${_env_quota_timeout}"
    [ -n "${_env_quota_workers}" ] && AFS_QUOTA_SCAN_WORKERS="${_env_quota_workers}"
    [ -n "${_env_quota_scan_root}" ] && AFS_QUOTA_SCAN_ROOT="${_env_quota_scan_root}"
    [ -n "${_env_quota_terminate}" ] && AFS_QUOTA_TERMINATE="${_env_quota_terminate}"
    [ -n "${_env_quota_adx_url}" ] && AFS_QUOTA_ADX_URL="${_env_quota_adx_url}"
    [ -n "${_env_quota_adx_token}" ] && AFS_QUOTA_ADX_TOKEN="${_env_quota_adx_token}"
    [ -n "${_env_quota_adx_token_file}" ] && AFS_QUOTA_ADX_TOKEN_FILE="${_env_quota_adx_token_file}"
    [ -n "${_env_quota_denylist}" ] && AFS_QUOTA_DENYLIST="${_env_quota_denylist}"
    [ -n "${_env_quota_esc_step}" ] && AFS_QUOTA_ESCALATION_STEP_BYTES="${_env_quota_esc_step}"
    [ -n "${_env_quota_esc_cap}" ] && AFS_QUOTA_ESCALATION_CAP_BYTES="${_env_quota_esc_cap}"
    [ -n "${_env_quota_win_ladder}" ] && AFS_QUOTA_WINDOW_LADDER="${_env_quota_win_ladder}"
    [ -n "${_env_quota_win_poll}" ] && AFS_QUOTA_WINDOW_POLL="${_env_quota_win_poll}"

    # 默认值
    : "${AFS_ENABLED:="auto"}"
    : "${AFS_USE_SYSTEMD:="auto"}"
    : "${AFS_ROOT:="/opt/agentos/afs"}"
    : "${AFS_ETC_DIR:="/etc/agentos/afs"}"
    : "${AFS_WORKSPACE_TOKEN_FILE:="/etc/agentos/afs/workspace-token"}"
    : "${AFS_META_GRPC_PORT:="7400"}"
    : "${AFS_META_REST_PORT:="7401"}"
    : "${AFS_NODE_GRPC_PORT:="7500"}"
    : "${AFS_NODE_REST_PORT:="7501"}"
    : "${AFS_WORKSPACE_API_LISTEN:="127.0.0.1:18889"}"
    : "${AFS_WORKSPACE_API_ENABLED:="yes"}"   # 与 afs.conf 同步：API 已落地，默认开
    : "${AFS_WORKSPACE_INIT_ENABLED:="no"}"  # 旧 afs.conf 缺省关闭，新包由 afs.conf 显式开启
    : "${AFS_EGRESS_ROOT:="/home/agentos/users"}"
    : "${AFS_OUTLET_IMPORT_ROOT:="/run/afs/imports"}"
    : "${AFS_OWNERFS_MOUNT:="/run/afs/ownerfs"}"
    : "${AFS_DATA_ROOT:="/var/lib/agentos/afs"}"
    AFS_LOG_DIR="${AFS_LOG_DIR-/var/log/agentos/afs}"
    : "${AFS_LOG_GROUP:="agentos"}"
    # ownerfs 数据池根：(env) > (afs.conf) > 默认 /home/agentos/.users。
    # 它是 node.toml 的 ownerfs_data_dir——workspace 物理落盘位置，也是老数据纳管的扫描根。
    : "${AFS_OWNERFS_DATA_DIR:="/home/agentos/.users"}"
    # outlet_users_root 是「每节点用户树路径」的集群约定，用于拼 NFS 挂载源。
    # 它必须与数据池根是同一处，否则 NFS 导出与真实数据分离（对端挂到空目录）。
    # 因此兜底跟随 AFS_OWNERFS_DATA_DIR，而不是 AFS_DATA_ROOT/ownerfs。
    : "${AFS_OUTLET_USERS_ROOT:="${AFS_OWNERFS_DATA_DIR}"}"
    # outlet mirror 收敛周期：只影响 egress 名字的发布延迟，不影响数据读写路径。
    : "${AFS_OUTLET_MIRROR_INTERVAL_MS:="50"}"
    # 等 egress 名发布成 symlink 的上限（秒）。正常是毫秒级，这个值只是兜底：
    # 10s 还没发布基本就是 mirror 卡住了。三处等待共用（agentos.sh 里同值）。
    : "${AFS_EGRESS_PUBLISH_WAIT:="10"}"
    case "${AFS_EGRESS_PUBLISH_WAIT}" in
        ''|*[!0-9]*) error "AFS_EGRESS_PUBLISH_WAIT must be a positive integer (got: '${AFS_EGRESS_PUBLISH_WAIT}')" ;;
        0) error "AFS_EGRESS_PUBLISH_WAIT must be > 0 (got: 0)" ;;
    esac
    : "${AFS_OWNERFS_ADOPT_ON_STARTUP:="yes"}"
    : "${AGENTOS_CERT_CA:=""}"
    : "${AGENTOS_CERT_INTERNAL_CERT:=""}"
    : "${AGENTOS_CERT_INTERNAL_KEY:=""}"
    : "${AFS_WORKSPACE_DEFAULT_USER:="agentos"}"
    : "${AFS_WORKSPACE_DEFAULT_UID:=""}"
    : "${AFS_WORKSPACE_DEFAULT_GID:=""}"
    : "${AFS_NFS_EXPORT_FSID:="11"}"
    : "${AFS_META_STORE:="local-file"}"
    : "${AFS_META_ETCD_ENDPOINTS:=""}"
    : "${AFS_USE_ADXCTL:="no"}"
    : "${ADXCTL_BIN:=""}"
    : "${AFS_NODE_ID:=""}"
    # 校验
    case "${AFS_ENABLED}" in yes|no|auto) ;; *) error "Invalid AFS_ENABLED: ${AFS_ENABLED} (auto/yes/no)" ;; esac
    case "${AFS_USE_SYSTEMD}" in yes|no|auto) ;; *) error "Invalid AFS_USE_SYSTEMD: ${AFS_USE_SYSTEMD} (auto/yes/no)" ;; esac
    case "${AFS_WORKSPACE_API_ENABLED}" in yes|no) ;; *) error "Invalid AFS_WORKSPACE_API_ENABLED: ${AFS_WORKSPACE_API_ENABLED} (yes/no)" ;; esac
    case "${AFS_WORKSPACE_INIT_ENABLED}" in yes|no) ;; *) error "Invalid AFS_WORKSPACE_INIT_ENABLED: ${AFS_WORKSPACE_INIT_ENABLED} (yes/no)" ;; esac
    case "${AFS_USE_ADXCTL}" in yes|no) ;; *) error "Invalid AFS_USE_ADXCTL: ${AFS_USE_ADXCTL} (yes/no)" ;; esac
    case "${AFS_META_STORE}" in local-file|etcd) ;; *) error "Invalid AFS_META_STORE: ${AFS_META_STORE} (local-file/etcd)" ;; esac
    case "${AFS_NFS_EXPORT_FSID}" in ''|*[!0-9]*) error "Invalid AFS_NFS_EXPORT_FSID: ${AFS_NFS_EXPORT_FSID} (non-negative integer)" ;; esac
    [ "${AFS_NFS_EXPORT_FSID}" -gt 0 ] || error "AFS_NFS_EXPORT_FSID must be non-zero (fsid=0 is the NFSv4 pseudo-root)"
    case "${AFS_OWNERFS_ADOPT_ON_STARTUP}" in yes|no) ;; *) error "Invalid AFS_OWNERFS_ADOPT_ON_STARTUP: ${AFS_OWNERFS_ADOPT_ON_STARTUP} (yes/no)" ;; esac
    # AFS 侧校验范围是 10..=60000，超界会在 node 启动时被拒，这里提前拦住。
    case "${AFS_OUTLET_MIRROR_INTERVAL_MS}" in ''|*[!0-9]*) error "Invalid AFS_OUTLET_MIRROR_INTERVAL_MS: ${AFS_OUTLET_MIRROR_INTERVAL_MS} (integer, milliseconds)" ;; esac
    [ "${AFS_OUTLET_MIRROR_INTERVAL_MS}" -ge 10 ] && [ "${AFS_OUTLET_MIRROR_INTERVAL_MS}" -le 60000 ] \
        || error "AFS_OUTLET_MIRROR_INTERVAL_MS must be within 10..=60000 (got: ${AFS_OUTLET_MIRROR_INTERVAL_MS})"
    # ownerfs_data_dir 必须是绝对路径（AFS 侧同一校验：ownerfs.rs 的 "must be absolute"）。
    case "${AFS_OWNERFS_DATA_DIR}" in
        /*) ;;
        *) error "AFS_OWNERFS_DATA_DIR must be an absolute path; got: ${AFS_OWNERFS_DATA_DIR}" ;;
    esac
    # 数据池根与 outlet_users_root 必须指同一处：前者是 Node 实际落盘目录，
    # 后者是 NFS 导出源（<host>:<outlet_users_root>）。两者不一致时，对端会挂到
    # 一个空目录——本机数据完好但跨节点看不到，症状很难归因，故在此硬拦。
    # 规范化尾部斜杠后再比，避免 "/a/b/" 与 "/a/b" 被误判为不同。
    if [ "$(printf '%s' "${AFS_OWNERFS_DATA_DIR%/}")" != "$(printf '%s' "${AFS_OUTLET_USERS_ROOT%/}")" ]; then
        error "AFS_OWNERFS_DATA_DIR (${AFS_OWNERFS_DATA_DIR}) and AFS_OUTLET_USERS_ROOT (${AFS_OUTLET_USERS_ROOT}) must point to the SAME directory.
  前者是 Node 的 workspace 物理落盘根（node.toml: ownerfs_data_dir），
  后者是 NFS 导出源 / 集群挂载源（node.toml: outlet_users_root）。
  不一致会让 NFS 导出与真实数据分离：对端能挂载成功但看到空目录。
  修法二选一（都在 deploy/afs/afs.conf）：
    - 只改 AFS_OWNERFS_DATA_DIR，把 AFS_OUTLET_USERS_ROOT 留空让它跟随；
    - 两行都显式写成同一个绝对路径。"
    fi
    if [ -n "${AFS_LOG_DIR}" ]; then
        case "${AFS_LOG_DIR}" in
            /*) ;;
            *) error "AFS_LOG_DIR must be an absolute path or empty (empty = journald); got: ${AFS_LOG_DIR}" ;;
        esac
    fi

    # Meta 选址开关（运行期默认开=新建 workspace 分散均衡；关掉会让新 workspace 全落在受理节点）
    AFS_MKDIR_LOAD_BALANCE="${AFS_MKDIR_LOAD_BALANCE:-true}"
    case "${AFS_MKDIR_LOAD_BALANCE}" in
        true|false) ;;
        *) error "AFS_MKDIR_LOAD_BALANCE must be true or false (got: '${AFS_MKDIR_LOAD_BALANCE}')" ;;
    esac
    # workspace 创建/删除通道:
    #   api  = POST/DELETE /v1/workspaces（同步 egress 就绪 + node_id 校验；删除入
    #          .ownerfs-trash）。与业务真实路径同源，home_dir == access_path 可硬校验。
    #   fuse = FUSE mkdir / rmdir，仅在 API 关闭或排障时使用。
    # API 前提在 _afs_require_create_mode_ready 里按需检查，不在这里：放这里会让
    # status/down/clean 也被无关开关拦住，出问题时连 down 都跑不了。
    AFS_CREATE_MODE="${AFS_CREATE_MODE:-api}"
    case "${AFS_CREATE_MODE}" in
        fuse|api) ;;
        *) error "AFS_CREATE_MODE must be fuse or api (got: '${AFS_CREATE_MODE}')" ;;
    esac
    # ---- 工作区配额巡检（quota watchdog：扫描 + 阈值判定 + 终止）----
    # 枚举/扫描走 AFS 数据池根（一级目录名即 owner 名，不依赖 workspace API）；
    # 终止走 ADX 实例接口（本机 apiserver 回环为默认）。
    # 状态需求只剩 limit：全局默认走 env，per-owner 覆盖落
    # ${AFS_QUOTA_STATE_DIR}/limits.json（watchdog 每轮重读）。
    : "${AFS_QUOTA_ENABLED:="yes"}"
    : "${AFS_QUOTA_SCAN_INTERVAL:="60"}"
    : "${AFS_QUOTA_SCAN_ROOT:="${AFS_OWNERFS_DATA_DIR}"}"
    : "${AFS_QUOTA_LIMIT_BYTES:="21474836480"}"
    : "${AFS_QUOTA_TERMINATE:="yes"}"
    : "${AFS_QUOTA_ADX_URL:="http://127.0.0.1:8888"}"
    : "${AFS_QUOTA_ADX_TOKEN:=""}"
    # 留空 = 不发送 Authorization。部署使用 unauthenticated_tenant（可信单租户），
    # 服务端固定映射租户并赋予 administrator，不需要专用凭据。
    : "${AFS_QUOTA_ADX_TOKEN_FILE:=""}"
    : "${AFS_QUOTA_DENYLIST:="yes"}"
    : "${AFS_QUOTA_ESCALATION_STEP_BYTES:="1073741824"}"
    : "${AFS_QUOTA_ESCALATION_CAP_BYTES:="4294967296"}"
    # 用 - 而非 :=：空串是合法取值（禁用开窗 = 硬门禁语义），只有未设置才取默认。
    AFS_QUOTA_WINDOW_LADDER="${AFS_QUOTA_WINDOW_LADDER-60,180,540}"
    : "${AFS_QUOTA_WINDOW_POLL:="5"}"
    : "${AFS_QUOTA_STATE_DIR:="${AFS_DATA_ROOT}/quota"}"
    : "${AFS_QUOTA_OWNER_SCAN_TIMEOUT:="120"}"
    : "${AFS_QUOTA_SCAN_WORKERS:="4"}"
    case "${AFS_QUOTA_ENABLED}" in yes|no) ;; *) error "Invalid AFS_QUOTA_ENABLED: ${AFS_QUOTA_ENABLED} (yes/no)" ;; esac
    case "${AFS_QUOTA_SCAN_INTERVAL}" in ''|*[!0-9]*) error "Invalid AFS_QUOTA_SCAN_INTERVAL: ${AFS_QUOTA_SCAN_INTERVAL} (integer seconds)" ;; esac
    [ "${AFS_QUOTA_SCAN_INTERVAL}" -ge 5 ] || error "AFS_QUOTA_SCAN_INTERVAL must be >= 5 (got: ${AFS_QUOTA_SCAN_INTERVAL})"
    case "${AFS_QUOTA_LIMIT_BYTES}" in ''|*[!0-9]*) error "Invalid AFS_QUOTA_LIMIT_BYTES: ${AFS_QUOTA_LIMIT_BYTES} (integer bytes)" ;; esac
    [ "${AFS_QUOTA_LIMIT_BYTES}" -gt 0 ] || error "AFS_QUOTA_LIMIT_BYTES must be > 0 (got: ${AFS_QUOTA_LIMIT_BYTES})"
    case "${AFS_QUOTA_OWNER_SCAN_TIMEOUT}" in ''|*[!0-9]*) error "Invalid AFS_QUOTA_OWNER_SCAN_TIMEOUT: ${AFS_QUOTA_OWNER_SCAN_TIMEOUT} (integer seconds, 0 = unlimited idle timeout)" ;; esac
    case "${AFS_QUOTA_SCAN_WORKERS}" in ''|*[!0-9]*) error "Invalid AFS_QUOTA_SCAN_WORKERS: ${AFS_QUOTA_SCAN_WORKERS} (integer 1..64)" ;; esac
    { [ "${AFS_QUOTA_SCAN_WORKERS}" -ge 1 ] && [ "${AFS_QUOTA_SCAN_WORKERS}" -le 64 ]; } \
        || error "AFS_QUOTA_SCAN_WORKERS must be 1..64 (got: ${AFS_QUOTA_SCAN_WORKERS})"
    case "${AFS_QUOTA_TERMINATE}" in yes|no) ;; *) error "Invalid AFS_QUOTA_TERMINATE: ${AFS_QUOTA_TERMINATE} (yes/no)" ;; esac
    case "${AFS_QUOTA_DENYLIST}" in yes|no) ;; *) error "Invalid AFS_QUOTA_DENYLIST: ${AFS_QUOTA_DENYLIST} (yes/no)" ;; esac
    # 阶梯参数：非负整数；同为 0（禁用）或同为正；cap >= step
    case "${AFS_QUOTA_ESCALATION_STEP_BYTES}" in ''|*[!0-9]*) error "Invalid AFS_QUOTA_ESCALATION_STEP_BYTES: ${AFS_QUOTA_ESCALATION_STEP_BYTES} (integer bytes)" ;; esac
    case "${AFS_QUOTA_ESCALATION_CAP_BYTES}" in ''|*[!0-9]*) error "Invalid AFS_QUOTA_ESCALATION_CAP_BYTES: ${AFS_QUOTA_ESCALATION_CAP_BYTES} (integer bytes)" ;; esac
    if { [ "${AFS_QUOTA_ESCALATION_STEP_BYTES}" -eq 0 ] && [ "${AFS_QUOTA_ESCALATION_CAP_BYTES}" -ne 0 ]; } \
       || { [ "${AFS_QUOTA_ESCALATION_STEP_BYTES}" -ne 0 ] && [ "${AFS_QUOTA_ESCALATION_CAP_BYTES}" -eq 0 ]; }; then
        error "AFS_QUOTA_ESCALATION_STEP_BYTES and AFS_QUOTA_ESCALATION_CAP_BYTES must both be zero (ladder disabled) or both positive"
    fi
    if [ "${AFS_QUOTA_ESCALATION_STEP_BYTES}" -gt 0 ] && [ "${AFS_QUOTA_ESCALATION_CAP_BYTES}" -lt "${AFS_QUOTA_ESCALATION_STEP_BYTES}" ]; then
        error "AFS_QUOTA_ESCALATION_CAP_BYTES (${AFS_QUOTA_ESCALATION_CAP_BYTES}) must be >= step (${AFS_QUOTA_ESCALATION_STEP_BYTES})"
    fi
    # 开窗参数：ladder 为空/off = 禁用开窗（硬门禁），此时其余三项不参与判定，
    # 但仍要求可解析——配置里留个 "abc" 却在关掉开关时静默通过，等哪天打开
    # 才发现起不来。这里只做"整数/正数"这一层，跨字段关系（poll < seconds）
    # 也一并拦，否则 watch 循环第一轮就已窗满，门开了却没人盯。
    case "${AFS_QUOTA_WINDOW_LADDER}" in
        ''|off|none|no) ;;
        ',*'|*,|*,,*) error "Invalid AFS_QUOTA_WINDOW_LADDER: ${AFS_QUOTA_WINDOW_LADDER} (empty element; use e.g. 60,180,540)" ;;
        *[!0-9,]*)
            error "Invalid AFS_QUOTA_WINDOW_LADDER: ${AFS_QUOTA_WINDOW_LADDER} (comma-separated integer seconds, or off)" ;;
    esac
    # 逐段校验 >= 1：0 会让门在同一轮开完就关（next_window_at 恒为过去），
    # 阶梯退化成每轮都开门，等于黑名单根本不存在。
    if [ -n "${AFS_QUOTA_WINDOW_LADDER}" ] && [ "${AFS_QUOTA_WINDOW_LADDER}" != "off" ] \
       && [ "${AFS_QUOTA_WINDOW_LADDER}" != "none" ] && [ "${AFS_QUOTA_WINDOW_LADDER}" != "no" ]; then
        local _ladder_rest="${AFS_QUOTA_WINDOW_LADDER}" _ladder_item=""
        while [ -n "${_ladder_rest}" ]; do
            _ladder_item="${_ladder_rest%%,*}"
            if [ "${_ladder_rest}" = "${_ladder_item}" ]; then _ladder_rest=""; else _ladder_rest="${_ladder_rest#*,}"; fi
            # 上面的 case 已挡掉非数字，这里只剩"数字但是 0"这一种，单独报更准
            [ "${_ladder_item}" -ge 1 ] \
                || error "AFS_QUOTA_WINDOW_LADDER elements must be >= 1 second (got: ${AFS_QUOTA_WINDOW_LADDER})"
        done
    fi
    case "${AFS_QUOTA_WINDOW_POLL}" in ''|*[!0-9]*) error "Invalid AFS_QUOTA_WINDOW_POLL: ${AFS_QUOTA_WINDOW_POLL} (positive integer seconds)" ;; esac
    [ "${AFS_QUOTA_WINDOW_POLL}" -ge 1 ] || error "AFS_QUOTA_WINDOW_POLL must be >= 1 (got: ${AFS_QUOTA_WINDOW_POLL})"
    case "${AFS_QUOTA_SCAN_ROOT}" in
        /*) ;;
        *) error "AFS_QUOTA_SCAN_ROOT must be an absolute path; got: ${AFS_QUOTA_SCAN_ROOT}" ;;
    esac
    case "${AFS_QUOTA_ADX_URL}" in
        http://*|https://*) ;;
        *) error "AFS_QUOTA_ADX_URL must start with http:// or https://; got: ${AFS_QUOTA_ADX_URL}" ;;
    esac
    # EnvironmentFile 走 systemd 双引号语义：内嵌双引号/换行会破坏渲染出的 env 文件
    case "${AFS_QUOTA_ADX_TOKEN}" in *'"'*) error "AFS_QUOTA_ADX_TOKEN must not contain double quotes (EnvironmentFile quoting)" ;; esac
    if [ "$(printf '%s' "${AFS_QUOTA_ADX_TOKEN}" | wc -l)" -gt 0 ]; then
        error "AFS_QUOTA_ADX_TOKEN must not contain newlines"
    fi
    case "${AFS_QUOTA_ADX_TOKEN_FILE}" in *'"'*) error "AFS_QUOTA_ADX_TOKEN_FILE must not contain double quotes (EnvironmentFile quoting)" ;; esac
    if [ "$(printf '%s' "${AFS_QUOTA_ADX_TOKEN_FILE}" | wc -l)" -gt 0 ]; then
        error "AFS_QUOTA_ADX_TOKEN_FILE must not contain newlines"
    fi
    # python 解析（config.py 角色推导用；YR_PYTHON_VERSION 由 agentos.sh 导出，独立运行时默认 3.11）
    AFS_PYTHON_BIN="$(_afs_python_bin)"
    # quota watchdog 的 EnvironmentFile 路径（AFS_ETC_DIR 此时已定）
    _AFS_QUOTA_ENV_FILE="${AFS_ETC_DIR}/quota-watchdog.env"
}

# api 通道的前置条件，仅在真正走 API 的子命令里调用。
# 拆成"判"与"报"两步，好让 user-exists 用 exit 2 报（判不出来），
# 其他子命令用 exit 1。
_afs_create_mode_ready() {
    [ "${AFS_CREATE_MODE}" = "api" ] || return 0
    [ "${AFS_WORKSPACE_API_ENABLED}" = "yes" ] && return 0
    _AFS_CREATE_MODE_READY_ERR="AFS_CREATE_MODE=api requires AFS_WORKSPACE_API_ENABLED=yes (the workspace API listener must be rendered first).
  若只想用 FUSE 通道：在 afs.conf 设 AFS_CREATE_MODE=\"fuse\"。"
    return 1
}

_afs_require_create_mode_ready() {
    _afs_create_mode_ready || error "${_AFS_CREATE_MODE_READY_ERR}"
}

# afs-node 是否在服务或正在接管挂载（activating 时 is-active --quiet 返回 3）。
_afs_node_holds_mount() {
    command -v systemctl >/dev/null 2>&1 || return 1
    case "$(systemctl is-active agentos-afs-node 2>/dev/null)" in
        active|activating|reloading) return 0 ;;
        *) return 1 ;;
    esac
}

# ===== 跳过判定 =====
_afs_should_skip() {
    case "${AFS_ENABLED}" in
        yes|auto) return 1 ;;
        no)       return 0 ;;
        *) error "Invalid AFS_ENABLED: ${AFS_ENABLED}" ;;
    esac
}

# ===== systemd 三态（对齐 workspace-storage）=====
_afs_should_use_systemd() {
    case "${AFS_USE_SYSTEMD}" in
        yes) command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] && return 0
             error "AFS_USE_SYSTEMD=yes but systemd is not available" ;;
        no)  return 1 ;;
        auto) command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] && return 0 || return 1 ;;
        *) error "Invalid AFS_USE_SYSTEMD: ${AFS_USE_SYSTEMD}" ;;
    esac
}

# ===== 本机 IP / 角色 / 节点标识 =====
_afs_get_local_ips() {
    local ips="" ip
    for ip in $(hostname -I 2>/dev/null || true); do
        case "${ip}" in *:*) continue ;; 127.*) continue ;; esac
        ips="${ips} ${ip}"
    done
    [ -n "${ips}" ] && { echo "${ips# }"; return; }
    command -v ip >/dev/null 2>&1 && ip -4 addr show 2>/dev/null | grep -oE "inet [0-9.]+" | awk '{print $2}' | grep -v "^127\."
}

_afs_config_py() { echo "${SCRIPT_DIR}/../scripts/config.py"; }

_afs_python_bin() {
    command -v "python${YR_PYTHON_VERSION:-3.11}" 2>/dev/null || command -v python3 2>/dev/null || echo python3
}

# Direct up/restart invocations bypass agentos.sh; recover the same deployment
# mode from config.yaml/material.env and fail before rendering if mTLS is incomplete.
_afs_resolve_tls_mode() {
    local certificate_path="" config_py configured=0
    local material_env name path
    config_py=$(_afs_config_py)
    [ -f "${config_py}" ] || error "config.py not found: ${config_py} (AFS certificate mode requires deploy/config.yaml)"
    certificate_path=$("${AFS_PYTHON_BIN}" "${config_py}" security-certificate-path) \
        || error "Cannot read security.certificate_path from ${config_py}"
    if [ -z "${certificate_path}" ]; then
        unset AGENTOS_CERT_CA AGENTOS_CERT_INTERNAL_CERT AGENTOS_CERT_INTERNAL_KEY
        return 0
    fi

    for name in AGENTOS_CERT_CA AGENTOS_CERT_INTERNAL_CERT AGENTOS_CERT_INTERNAL_KEY; do
        path="${!name:-}"
        [ -z "${path}" ] || configured=$((configured + 1))
    done
    if [ "${configured}" -gt 0 ]; then
        _afs_require_tls_material
        return 0
    fi

    material_env="${AGENTOS_CERT_RUNTIME_DIR:-/run/agentos/certs}/material.env"
    [ -r "${material_env}" ] \
        || error "certificate mode is enabled but runtime certificate material is missing: ${material_env}; run 'agentos.sh up' or provide AGENTOS_CERT_*"
    set -a
    # shellcheck source=/dev/null
    . "${material_env}"
    set +a
    _afs_require_tls_material
    _afs_tls_enabled \
        || error "certificate mode is enabled but ${material_env} does not define complete AFS certificate paths"
}

# 本机是否 master 节点（跑 afs-meta）；复用 config.py 的角色判定（BIND_IP 优先）
_afs_is_master() {
    local config_py; config_py=$(_afs_config_py)
    [ -f "${config_py}" ] || return 1
    if [ -n "${BIND_IP}" ]; then
        "${AFS_PYTHON_BIN}" "${config_py}" --ip "${BIND_IP}" is-master-node >/dev/null 2>&1
    else
        "${AFS_PYTHON_BIN}" "${config_py}" is-master-node >/dev/null 2>&1
    fi
}

_afs_master_ip() {
    local config_py out cluster_nodes node found=no
    config_py=$(_afs_config_py)
    [ -f "${config_py}" ] || error "config.py not found: ${config_py} (AFS role derivation requires deploy/config.yaml)"
    out=$("${AFS_PYTHON_BIN}" "${config_py}" coordinator-ip 2>/dev/null || true)
    [ -n "${out}" ] || error "Cannot derive master node IP from config.yaml (master_nodes empty?)"
    case "${out}" in
        ''|0.0.0.0|127.*|localhost|*:*)
            error "AFS Meta address must be a concrete non-loopback IPv4: ${out}" ;;
    esac
    cluster_nodes=$(_afs_cluster_nodes) || return 1
    while IFS= read -r node; do
        [ "${node}" = "${out}" ] && found=yes
    done <<EOFS
${cluster_nodes}
EOFS
    [ "${found}" = yes ] || error "AFS Meta address ${out} is not listed in cluster_nodes"
    echo "${out}"
}

_afs_is_meta_owner() {
    [ -n "${BIND_IP:-}" ] \
        && [ "$(_afs_master_ip)" = "${BIND_IP}" ] \
        && _afs_is_master
}

# 约定与 workspace-storage 相同: AFS_NODE_ID > ADX_NODE_ID > node-<本机IP去点>
_afs_resolve_node_id() {
    # 自动选址与显式 --ip 共用同一校验，拒绝通配、非本机及 cluster_nodes 外地址。
    local config_py local_ips requested="${BIND_IP:-auto}"
    local -a select_args
    config_py=$(_afs_config_py)
    local_ips=$(_afs_get_local_ips || true)
    select_args=(--local-ips "${local_ips}")
    [ -z "${BIND_IP}" ] || select_args+=(--ip "${BIND_IP}")
    BIND_IP=$("${AFS_PYTHON_BIN}" "${config_py}" "${select_args[@]}" adx-node-ip 2>/dev/null) \
        || error "Cannot select this node's IP from ${config_py} (requested: ${requested}); check cluster_nodes and local interfaces"
    local fallback="node-${BIND_IP//./-}"
    [ -n "${BIND_IP}" ] || fallback="node-$(getent ahostsv4 "$(hostname 2>/dev/null)" 2>/dev/null | awk '{print $1; exit}' | tr '.' '-')"
    local resolved="${AFS_NODE_ID:-${ADX_NODE_ID:-${fallback}}}"
    case "${resolved}" in
        ''|.*|*..*|*[!A-Za-z0-9._-]*) error "Invalid AFS node id: ${resolved}" ;;
    esac
    # 显式 AFS_NODE_ID 与 ADX_NODE_ID 同时存在且不一致 → fail-fast（R-3）
    if [ -n "${AFS_NODE_ID:-}" ] && [ -n "${ADX_NODE_ID:-}" ] && [ "${AFS_NODE_ID}" != "${ADX_NODE_ID}" ]; then
        error "AFS_NODE_ID (${AFS_NODE_ID}) != ADX_NODE_ID (${ADX_NODE_ID}); AFS node id must equal the adxlet node_id or ingress affinity (fail_open) silently mis-resolves"
    fi
    AFS_NODE_ID="${resolved}"
}

# 集群节点列表（换行分隔）
_afs_cluster_nodes() {
    local config_py out node seen=" " count=0 validated=""
    config_py=$(_afs_config_py)
    [ -f "${config_py}" ] || return 1
    if [ -n "${BIND_IP}" ]; then
        out=$("${AFS_PYTHON_BIN}" "${config_py}" --ip "${BIND_IP}" cluster-nodes 2>/dev/null || true)
    else
        out=$("${AFS_PYTHON_BIN}" "${config_py}" cluster-nodes 2>/dev/null || true)
    fi
    [ -n "${out}" ] || return 1
    while IFS= read -r node; do
        [ -n "${node}" ] || continue
        case "${node}" in
            ''|0.0.0.0|127.*|localhost|*:*|*[!0-9.]*|.*|*.|*..*)
                error "AFS cluster_nodes must contain concrete non-loopback IPv4 addresses: ${node}" ;;
        esac
        case "${seen}" in
            *" ${node} "*) error "AFS cluster_nodes contains duplicate address: ${node}" ;;
        esac
        seen+="${node} "
        count=$((count + 1))
        validated+="${node}"$'\n'
    done <<EOF
$(printf '%s\n' "${out}" | tr ' ' '\n')
EOF
    [ "${count}" -gt 0 ] || return 1
    printf '%s' "${validated}"
}

_AFS_UNIT_META="/etc/systemd/system/agentos-afs-meta.service"
_AFS_UNIT_NODE="/etc/systemd/system/agentos-afs-node.service"
_AFS_UNIT_QUOTA="/etc/systemd/system/agentos-afs-quota-watchdog.service"
_AFS_LOGROTATE_CONF="/etc/logrotate.d/agentos-afs"
_AFS_EXPORTS_FILE="/etc/exports.d/afs-ownerfs.exports"
# ===== 二进制与证书 =====
_afs_check_binaries() {
    local b
    for b in afs-meta afs-node; do
        [ -x "${AFS_ROOT}/bin/${b}" ] || error "${b} not found or not executable: ${AFS_ROOT}/bin/${b} (install the --with-afs release package first)"
    done
}

_afs_require_tls_material() {
    local name path configured=0
    for name in AGENTOS_CERT_CA AGENTOS_CERT_INTERNAL_CERT AGENTOS_CERT_INTERNAL_KEY; do
        path="${!name:-}"
        [ -z "${path}" ] || configured=$((configured + 1))
    done
    [ "${configured}" -eq 0 ] && return 0
    [ "${configured}" -eq 3 ] || error "AFS TLS material must provide all AGENTOS_CERT_* paths or none"
    for name in AGENTOS_CERT_CA AGENTOS_CERT_INTERNAL_CERT AGENTOS_CERT_INTERNAL_KEY; do
        path="${!name}"
        [ -f "${path}" ] && [ -r "${path}" ] || error "${name} is not a readable file: ${path}"
    done
}

_afs_tls_enabled() {
    [ -n "${AGENTOS_CERT_CA:-}" ] \
        && [ -n "${AGENTOS_CERT_INTERNAL_CERT:-}" ] \
        && [ -n "${AGENTOS_CERT_INTERNAL_KEY:-}" ]
}

_afs_workspace_base_url() {
    local scheme=http
    if _afs_tls_enabled; then scheme=https; fi
    printf '%s://%s' "${scheme}" "${AFS_WORKSPACE_API_LISTEN}"
}

_afs_curl() {
    local url="$1"
    shift
    local -a args=()
    if [[ "${url}" == https://* ]]; then
        args=(--cacert "${AGENTOS_CERT_CA}" --cert "${AGENTOS_CERT_INTERNAL_CERT}" --key "${AGENTOS_CERT_INTERNAL_KEY}")
    fi
    curl -q --noproxy '*' "${args[@]}" "$@" "${url}"
}

# ===== 渲染 =====
_afs_template_dir() {
    if [ -n "${AFS_TEMPLATE_DIR:-}" ]; then
        echo "${AFS_TEMPLATE_DIR}"
        return 0
    fi
    local pkg="${ADX_PACKAGE_DIR:-}" envf
    envf="${ADX_CONFIG_DIR:-/opt/adx/config}/deployment.env"
    if [ -z "${pkg}" ] && [ -f "${envf}" ]; then
        pkg=$(sed -n 's/^ADX_PACKAGE_DIR="\(.*\)"$/\1/p' "${envf}" | tail -1)
    fi
    echo "${pkg:-/opt/adx/current}/etc/examples/afs"
}

_afs_template_path() {
    local name="$1" dir path
    dir="$(_afs_template_dir)"
    path="${dir}/${name}"
    [ -f "${path}" ] || error "AFS template not found: ${path}
  AFS templates ship inside adx-release (etc/examples/afs/). Fix one of:
    1. install/upgrade the ADX release first (agent-runtime module)
    2. set AFS_TEMPLATE_DIR to a prepared template directory
    3. confirm the release was built with AFS: check with_afs in ${ADX_PACKAGE_DIR:-/opt/adx/current}/manifest.json"
    echo "${path}"
}

_afs_toml_set() {
    local file="$1" key="$2" value="$3"
    _AFS_TOML_KEY="${key}" _AFS_TOML_VAL="${value}" LC_ALL=C awk '
        BEGIN { key = ENVIRON["_AFS_TOML_KEY"]; val = ENVIRON["_AFS_TOML_VAL"]; hit = 0; pre = 0 }
        {
            if ($0 ~ "^[[:space:]]*" key "[[:space:]]*=") {
                if (!hit) { print key " = " val; hit = 1 }
                next
            }
            if (!hit && !pre && $0 ~ /^[[:space:]]*\[/) { print key " = " val; pre = 1 }
            print
        }
        END { if (!hit && !pre) print key " = " val }
    ' "${file}" > "${file}.tmp" && mv "${file}.tmp" "${file}"
}

_afs_toml_delete_key() {
    local file="$1" key="$2"
    LC_ALL=C awk -v key="${key}" '
        $0 !~ "^[[:space:]]*" key "[[:space:]]*=" { print }
    ' "${file}" > "${file}.tmp" && mv "${file}.tmp" "${file}"
}

_afs_validate_toml() {
    local bin="$1" conf="$2" label="$3" required="${4:-no}" err
    if [ "${AFS_SKIP_TOML_VALIDATE:-0}" = "1" ]; then
        warning "skip ${label} config validation (AFS_SKIP_TOML_VALIDATE=1)"
        return 0
    fi
    if [ ! -x "${bin}" ]; then
        if [ "${required}" = "yes" ]; then
            error "${label} config validation requires executable ${bin}"
        fi
        warning "skip ${label} config validation: ${bin} not found"
        return 0
    fi
    # 只收 stderr：--print-config 成功时 stdout 是整份 JSON，没必要进变量
    # 必须写全 --config：afs-meta/afs-node 的 Cli 里 config 只有 #[arg(long)]（无 short），
    # 传 -c 会被 clap 判成 "unexpected argument '-c' found"（rc=2），门禁变成永久硬失败。
    err=$("${bin}" --config "${conf}" --print-config 2>&1 >/dev/null) \
        || error "${label} config rejected by AFS (${conf}):
${err}
  This usually means the template fields and the deployed binary version disagree.
  Re-run 'afs install' with a release built for this AFS version, or set
  AFS_SKIP_TOML_VALIDATE=1 to bypass (not recommended: the service will fail on start)."
}

_afs_meta_etcd_nodes() {
    local config_py out
    config_py=$(_afs_config_py)
    [ -f "${config_py}" ] || return 1
    if [ -n "${BIND_IP:-}" ]; then
        out=$("${AFS_PYTHON_BIN}" "${config_py}" --ip "${BIND_IP}" etcd-nodes 2>/dev/null || true)
    else
        out=$("${AFS_PYTHON_BIN}" "${config_py}" etcd-nodes 2>/dev/null || true)
    fi
    [ -n "${out}" ] || return 1
    echo "${out}"
}

_afs_meta_etcd_endpoints() {
    local raw="${AFS_META_ETCD_ENDPOINTS:-${ETCD_ENDPOINT:-}}"
    local scheme ep found=no node nodes port="${YR_ETCD_CLIENT_PORT:-32379}" _ifs_old
    if _afs_tls_enabled; then scheme=https; else scheme=http; fi

    if [ -n "${raw}" ]; then
        _ifs_old="${IFS}"
        IFS=','
        for ep in ${raw}; do
            ep="${ep#"${ep%%[![:space:]]*}"}"
            ep="${ep%"${ep##*[![:space:]]}"}"
            [ -n "${ep}" ] || continue
            case "${ep}" in
                http://*)
                    [ "${scheme}" = "http" ] \
                        || error "AFS etcd endpoint scheme does not match ${scheme} mode: ${ep}" ;;
                https://*)
                    [ "${scheme}" = "https" ] \
                        || error "AFS etcd endpoint scheme does not match ${scheme} mode: ${ep}" ;;
                *://*)
                    error "AFS etcd endpoint has an unsupported scheme: ${ep}" ;;
            esac
            case "${ep}" in
                http://*|https://*) ;;
                *)
                    ep="${scheme}://${ep}" ;;
            esac
            printf '%s\n' "${ep}"
            found=yes
        done
        IFS="${_ifs_old}"
    fi

    if [ "${found}" = no ]; then
        nodes="$(_afs_meta_etcd_nodes || true)"
        for node in ${nodes}; do
            printf '%s\n' "${scheme}://${node}:${port}"
            found=yes
        done
    fi
    [ "${found}" = yes ] \
        || error "AFS Meta etcd endpoints are empty; configure AFS_META_ETCD_ENDPOINTS or cluster.etcd_nodes"
}

_afs_warn_meta_store_change() {
    local file="$1" previous
    [ -f "${file}" ] || return 0
    previous=$(awk -F '["\047]' '
        /^[[:space:]]*\[/ { exit }
        /^[[:space:]]*meta_store[[:space:]]*=/ { print $2; exit }
    ' "${file}") || return 0
    case "${previous}" in etcd|local-file) ;; *) return 0 ;; esac
    if [ "${previous}" != "${AFS_META_STORE}" ]; then
        warning "AFS meta_store changed from ${previous} to ${AFS_META_STORE}. Existing metadata will not be migrated automatically. Set AFS_META_STORE=${previous} to keep using the original backend."
    fi
}

_afs_render_meta_toml() {
    local tpl out cluster_nodes_toml etcd_endpoints etcd_endpoints_toml="" etcd_endpoint first=yes listen_ip
    listen_ip=$(_afs_master_ip)
    tpl="$(_afs_template_path meta.toml)"
    out="${AFS_ETC_DIR}/meta.toml"
    cluster_nodes_toml="$(_afs_render_cluster_nodes_toml)" || return 1
    _afs_warn_meta_store_change "${1:-${out}}"
    install -m 644 "${tpl}" "${out}"
    # 取值覆盖（模板默认值面向示例集群，这里换成本节点/本集群的实际值）
    _afs_toml_set "${out}" id "\"${AFS_NODE_ID}\""
    _afs_toml_set "${out}" fs '"ownerfs"'
    _afs_toml_set "${out}" grpc_listen "\"${listen_ip}:${AFS_META_GRPC_PORT}\""
    _afs_toml_set "${out}" rest_listen "\"127.0.0.1:${AFS_META_REST_PORT}\""
    _afs_toml_set "${out}" data_dir "\"${AFS_DATA_ROOT}/meta\""
    _afs_toml_set "${out}" meta_store "\"${AFS_META_STORE}\""
    if [ "${AFS_META_STORE}" = "etcd" ]; then
        etcd_endpoints="$(_afs_meta_etcd_endpoints)"
        while IFS= read -r etcd_endpoint; do
            [ -n "${etcd_endpoint}" ] || continue
            [ "${first}" = yes ] || etcd_endpoints_toml+=", "
            etcd_endpoints_toml+="\"${etcd_endpoint}\""
            first=no
        done <<EOF
${etcd_endpoints}
EOF
        [ "${first}" = no ] || error "AFS Meta etcd endpoints are empty"
        _afs_toml_set "${out}" meta_etcd_endpoints "[${etcd_endpoints_toml}]"
    else
        _afs_toml_delete_key "${out}" meta_etcd_endpoints
    fi
    _afs_toml_set "${out}" ownerfs_mkdir_load_balance "${AFS_MKDIR_LOAD_BALANCE}"
    _afs_render_tls_toml "${out}"
    _afs_toml_set "${out}" cluster_nodes "${cluster_nodes_toml}"
    chmod 644 "${out}"
    _afs_validate_toml "${AFS_ROOT}/bin/afs-meta" "${out}" "afs-meta"
}


_afs_toml_append_section() {
    local file="$1" section="$2"
    printf '\n%s\n' "${section}" >> "${file}"
}


_afs_render_workspace_api() {
    local out="$1"
    [ "${AFS_WORKSPACE_API_ENABLED}" = "yes" ] || return 0
    _afs_toml_append_section "${out}" "[ownerfs_workspace_api]
listen = \"${AFS_WORKSPACE_API_LISTEN}\""
}

_afs_render_workspace_defaults() {
    local out="$1"
    _afs_toml_set "${out}" ownerfs_workspace_default_user "\"${AFS_WORKSPACE_DEFAULT_USER}\""
    [ -n "${AFS_WORKSPACE_DEFAULT_UID}" ] \
        && _afs_toml_set "${out}" ownerfs_workspace_default_uid "${AFS_WORKSPACE_DEFAULT_UID}"
    [ -n "${AFS_WORKSPACE_DEFAULT_GID}" ] \
        && _afs_toml_set "${out}" ownerfs_workspace_default_gid "${AFS_WORKSPACE_DEFAULT_GID}"
    return 0
}

_afs_render_cluster_nodes_toml() {
    local ip first=yes out="[" cluster_nodes
    cluster_nodes=$(_afs_cluster_nodes) || return 1
    while IFS= read -r ip; do
        [ -n "${ip}" ] || continue
        [ "${first}" = yes ] || out+=", "
        out+="\"${ip}\""
        first=no
    done <<EOF
${cluster_nodes}
EOF
    [ "${first}" = no ] || error "cluster_nodes must contain at least one node IP"
    printf '%s]' "${out}"
}

_afs_render_tls_toml() {
    local out="$1" name
    if _afs_tls_enabled; then
        _afs_toml_set "${out}" auth_mode '"mtls"'
        _afs_toml_set "${out}" tls_encryption_enabled true
        _afs_toml_set "${out}" tls_ca_certificate "\"${AGENTOS_CERT_CA}\""
        _afs_toml_set "${out}" tls_identity_certificate "\"${AGENTOS_CERT_INTERNAL_CERT}\""
        _afs_toml_set "${out}" tls_identity_private_key "\"${AGENTOS_CERT_INTERNAL_KEY}\""
    else
        _afs_toml_set "${out}" auth_mode '"plain"'
        _afs_toml_set "${out}" tls_encryption_enabled false
        for name in tls_ca_certificate tls_identity_certificate tls_identity_private_key; do
            _afs_toml_delete_key "${out}" "${name}"
        done
    fi
}

_afs_render_node_toml() {
    local tpl out meta_ip cluster_nodes_toml _adopt_bool scheme
    tpl="$(_afs_template_path node.toml)"
    out="${AFS_ETC_DIR}/node.toml"
    meta_ip=$(_afs_master_ip)
    cluster_nodes_toml="$(_afs_render_cluster_nodes_toml)" || return 1
    if _afs_tls_enabled; then scheme=https; else scheme=http; fi
    # TOML 用 true/false，配置里用 yes/no（与其它 AFS_* 开关一致）
    [ "${AFS_OWNERFS_ADOPT_ON_STARTUP}" = "yes" ] && _adopt_bool="true" || _adopt_bool="false"
    install -m 644 "${tpl}" "${out}"
    _afs_toml_set "${out}" id "\"${AFS_NODE_ID}\""
    _afs_toml_set "${out}" fs '"ownerfs"'
    _afs_toml_set "${out}" grpc_listen "\"${BIND_IP}:${AFS_NODE_GRPC_PORT}\""
    _afs_toml_set "${out}" rest_listen "\"127.0.0.1:${AFS_NODE_REST_PORT}\""
    _afs_toml_set "${out}" meta_endpoint "\"${scheme}://${meta_ip}:${AFS_META_GRPC_PORT}\""
    _afs_toml_set "${out}" advertise_endpoint "\"${scheme}://${BIND_IP}:${AFS_NODE_GRPC_PORT}\""
    _afs_toml_set "${out}" data_mode '"grpc"'
    _afs_toml_set "${out}" data_dir "\"${AFS_DATA_ROOT}\""
    _afs_toml_set "${out}" uds_path "\"${AFS_ROOT}/run/afs-node.sock\""
    # ownerfs_data_dir：workspace 物理落盘根 + 老数据纳管扫描根。
    # 模板里该键是注释掉的（默认 <data_dir>/ownerfs），这里显式渲染成配置值。
    _afs_toml_set "${out}" ownerfs_data_dir "\"${AFS_OWNERFS_DATA_DIR}\""
    _afs_toml_set "${out}" ownerfs_adopt_on_startup "${_adopt_bool}"
    _afs_toml_set "${out}" outlet_users_root "\"${AFS_OUTLET_USERS_ROOT}\""
    _afs_toml_set "${out}" outlet_import_root "\"${AFS_OUTLET_IMPORT_ROOT}\""
    _afs_toml_set "${out}" outlet_public_root "\"${AFS_EGRESS_ROOT}\""
    _afs_toml_set "${out}" outlet_nfs_addr "\"${BIND_IP}\""
    _afs_toml_set "${out}" outlet_mirror_interval_ms "${AFS_OUTLET_MIRROR_INTERVAL_MS}"
    _afs_toml_set "${out}" ownerfs_mount "\"${AFS_OWNERFS_MOUNT}\""
    _afs_render_tls_toml "${out}"
    _afs_toml_set "${out}" cluster_nodes "${cluster_nodes_toml}"
    local peer_ip="" ip
    while IFS= read -r ip; do
        [ -n "${ip}" ] || continue
        if [ "${ip}" != "${BIND_IP}" ]; then peer_ip="${ip}"; break; fi
    done <<EOF
$(_afs_cluster_nodes 2>/dev/null || echo "")
EOF
    if [ -n "${peer_ip}" ]; then
        _afs_toml_set "${out}" peer_endpoint "\"${scheme}://${peer_ip}:${AFS_NODE_GRPC_PORT}\""
    fi
    # workspace API 段（AFS_WORKSPACE_API_ENABLED=yes 时）+ workspace 默认属主
    _afs_render_workspace_api "${out}"
    _afs_render_workspace_defaults "${out}"
    if [ "${AFS_WORKSPACE_INIT_ENABLED}" = "yes" ]; then
        _afs_toml_append_section "${out}" "[ownerfs_workspace_init]
enabled = true" || return 1
    fi
    chmod 644 "${out}"
    _afs_validate_toml "${AFS_ROOT}/bin/afs-node" "${out}" "afs-node" "${AFS_WORKSPACE_INIT_ENABLED}"
}

_afs_export_active() {
    command -v exportfs >/dev/null 2>&1 || return 1
    exportfs -v 2>/dev/null | grep -qF "${AFS_OUTLET_USERS_ROOT}"
}

_afs_ensure_nfs_server() {
    command -v exportfs >/dev/null 2>&1 \
        || error "nfs-utils not installed (exportfs missing); install it first (openEuler/RHEL: 'dnf install -y nfs-utils')"
    if _afs_should_use_systemd; then
        systemctl is-active --quiet rpcbind 2>/dev/null || systemctl start rpcbind 2>/dev/null \
            || warning "rpcbind not running (only fatal for NFSv3; NFSv4.1 pool mounts need only 2049/tcp)"
        systemctl enable --now nfs-server >/dev/null 2>&1 || systemctl start nfs-server 2>/dev/null \
            || error "failed to start nfs-server (required for AFS cross-node pool access); check 'systemctl status nfs-server'"
        [ -e /proc/fs/nfsd/threads ] || error "nfsd not running after start (check 'systemctl status nfs-server' and 'dmesg | grep -i nfs')"
    fi
    if ! _afs_export_active; then
        warning "NFS export for ${AFS_OUTLET_USERS_ROOT} is not active; re-rendering it (down withdraws it, up must restore)"
        _afs_render_nfs_export
        _afs_export_active \
            || error "NFS export for ${AFS_OUTLET_USERS_ROOT} still inactive after re-render; check 'exportfs -v' and ${_AFS_EXPORTS_FILE}"
    fi
    success "nfs-server is up (AFS pool exports active)"
}

# nfs-server 是否还在为 AFS 之外的导出服务（决定 uninstall 能否停它）。
# 返回 0 = 有别的导出在用，不能停。
_afs_nfs_server_shared() {
    # 1) 运行时导出表: exportfs -v 的路径行行首非空白；出现 AFS 路径以外的路径即共用。
    #    客户端列表是缩进行，不会被误判成第二个导出。
    if exportfs -v 2>/dev/null | awk -v p="${AFS_OUTLET_USERS_ROOT}" '
        /^[^[:space:]]/ && $1 != p { found = 1 }
        END { exit(found ? 0 : 1) }'; then
        return 0
    fi
    # 2) /etc/exports 里有非注释、非空行
    if grep -qv '^[[:space:]]*\(#\|$\)' /etc/exports 2>/dev/null; then
        return 0
    fi
    # 3) /etc/exports.d 下还有别的非空导出文件
    local f
    for f in /etc/exports.d/*; do
        [ -e "${f}" ] || continue
        [ "${f}" = "${_AFS_EXPORTS_FILE}" ] && continue
        [ -s "${f}" ] || continue
        return 0
    done
    return 1
}

# ===== nfs-server 回滚（uninstall 用）=====
# AFS 在 install 时 `enable --now nfs-server`，把系统级 nfsd 置为开机自启。
# 卸载时不能无条件停：宿主机可能仍有别的 NFS 导出共用同一个 nfsd，停了会打断别人的共享。
# 策略: 只有"AFS 是唯一导出方"时才 stop+disable，否则保留并明确告警。
_afs_release_nfs_server() {
    _afs_should_use_systemd || return 0
    systemctl is-active --quiet nfs-server 2>/dev/null || return 0
    if _afs_nfs_server_shared; then
        warning "nfs-server left running (enabled unchanged): other NFS exports still configured; stop/disable it manually if AFS was its only user"
        return 0
    fi
    systemctl disable --now nfs-server >/dev/null 2>&1 \
        || { systemctl stop nfs-server 2>/dev/null || true; systemctl disable nfs-server >/dev/null 2>&1 || true; }
    success "nfs-server stopped and disabled (AFS was its only export source)"
}

_afs_render_nfs_export() {
    local data_ownerfs="${AFS_OUTLET_USERS_ROOT}" export_line node cluster_nodes
    local options="(rw,sync,no_subtree_check,no_root_squash,insecure,fsid=${AFS_NFS_EXPORT_FSID})"
    cluster_nodes=$(_afs_cluster_nodes) || return 1
    export_line="${data_ownerfs}"
    while IFS= read -r node; do
        [ -n "${node}" ] || continue
        export_line+=" ${node}${options}"
    done <<EOF
${cluster_nodes}
EOF
    [ "${export_line}" != "${data_ownerfs}" ] \
        || error "AFS NFS export requires at least one cluster_nodes entry"
    install -d -m 755 /etc/exports.d
    {
        echo "# AFS OwnerFs internal NFS export (pool access only; managed by agentos deploy/afs)"
        echo "# fsid must be non-zero: fsid=0 is the NFSv4 pseudo-root"
        echo "# insecure: kernel NFSv4.1 clients may bind non-privileged source ports; secure exports get EPERM"
        echo "# Clients: cluster_nodes entries only"
        echo "${export_line}"
    } > "${_AFS_EXPORTS_FILE}"
    exportfs -rav 2>/dev/null || true
    command -v exportfs >/dev/null 2>&1 && exportfs -v 2>/dev/null | grep -qF "${data_ownerfs}" \
        || warning "export for ${data_ownerfs} not active yet (nfs-server started on 'up'?)"
}

# 撤销 AFS 导出：删配置 + 刷内核导出表。down / uninstall 共用。
_afs_withdraw_nfs_export() {
    local keep_config="no"
    case "${1:-}" in
        --keep-config) keep_config="yes" ;;
        "") ;;
        *) error "internal: _afs_withdraw_nfs_export: unknown arg '${1}'" ;;
    esac
    if [ "${keep_config}" = "yes" ]; then
        info "AFS NFS export config kept (${_AFS_EXPORTS_FILE}); refreshing kernel export table only"
    elif [ -f "${_AFS_EXPORTS_FILE}" ]; then
        rm -f "${_AFS_EXPORTS_FILE}"
        info "Withdrew AFS NFS export entry: ${_AFS_EXPORTS_FILE}"
    fi
    exportfs -rav 2>/dev/null || true
}

# ===== systemd unit 渲染 =====
_afs_resolve_exec_start() {
    if [ "${AFS_USE_ADXCTL}" = "yes" ]; then
        local adxctl="${ADXCTL_BIN:-}"
        [ -n "${adxctl}" ] || adxctl=$(command -v adxctl 2>/dev/null || true)
        [ -n "${adxctl}" ] || adxctl="${ADX_PACKAGE_DIR:-/opt/adx}/bin/adxctl"
        [ -x "${adxctl}" ] || error "AFS_USE_ADXCTL=yes but adxctl not found (${adxctl})"
        echo "${adxctl} -c ${AFS_ETC_DIR}/deployment-afs.yaml run"
    else
        echo "${AFS_ROOT}/bin/afs-node --config ${AFS_ETC_DIR}/node.toml"
    fi
}

# ===== 本地挂载面准备脚本 =====
# 源文件 afs-prepare-outlets.sh，install 时投放到 ${AFS_ROOT}/bin/，
# 供 node.service 的 ExecStartPre 与 up 共用。
_afs_prepare_outlets_path() { printf '%s\n' "${AFS_ROOT}/bin/afs-prepare-outlets.sh"; }

_afs_install_prepare_outlets() {
    local src="${SCRIPT_DIR}/afs-prepare-outlets.sh" dst
    dst="$(_afs_prepare_outlets_path)"
    [ -f "${src}" ] || error "afs-prepare-outlets.sh not found at ${src}
  node.service 的 ExecStartPre 依赖它；缺失会导致 node 无法启动。
  修复：确认 deploy/afs/afs-prepare-outlets.sh 随包交付。"
    install -d -m 755 "${AFS_ROOT}/bin"
    # 原子替换，避免 systemd 执行到写了一半的文件。
    local tmp="${dst}.new.$$"
    install -m 755 "${src}" "${tmp}" && mv -f -- "${tmp}" "${dst}" || {
        rm -f -- "${tmp}" 2>/dev/null || true
        error "failed to install ${src} → ${dst}"
    }
}

# ===== 工作区配额巡检（quota watchdog）=====
_afs_quota_watchdog_src()   { printf '%s\n' "${SCRIPT_DIR}/quota_watchdog.py"; }
_afs_quota_watchdog_path()  { printf '%s\n' "${AFS_ROOT}/bin/quota_watchdog.py"; }

_afs_install_quota_watchdog() {
    local src dst
    src="$(_afs_quota_watchdog_src)"
    dst="$(_afs_quota_watchdog_path)"
    [ -f "${src}" ] || error "quota_watchdog.py not found at ${src}
  agentos-afs-quota-watchdog.service 的 ExecStart 依赖它；缺失会导致 unit 起不来。
  修复：确认 deploy/afs/quota_watchdog.py 随包交付。"
    [ -x "${AFS_PYTHON_BIN}" ] || error "python not found (${AFS_PYTHON_BIN}); quota watchdog requires python3"
    install -d -m 755 "${AFS_ROOT}/bin"
    # 返回值是契约：0 = 内容已替换，1 = 内容相同未动。调用方据此决定是否 restart
    # （unit 与 env 都没变时脚本仍可能换版）。
    if [ -f "${dst}" ] && cmp -s "${src}" "${dst}"; then
        return 1
    fi
    # 原子替换（与 prepare-outlets 同模式）：避免 unit 执行到写一半的文件。
    local tmp="${dst}.new.$$"
    install -m 755 "${src}" "${tmp}" && mv -f -- "${tmp}" "${dst}" || {
        rm -f -- "${tmp}" 2>/dev/null || true
        error "failed to install ${src} → ${dst}"
    }
    return 0
}

# quota watchdog 的 EnvironmentFile（systemd 双引号语义；值在 load_config 已拒内嵌引号/换行）。
# 扫描根 = AFS 数据池根（跟随 AFS_OWNERFS_DATA_DIR）；egress 根仅用于终止时的挂载
# 路径匹配（create 请求挂载的是 egress 门牌路径）；ADX 地址/token 供终止链路。
_afs_render_quota_env() {
    install -d -m 755 "${AFS_ETC_DIR}"
    cat > "${_AFS_QUOTA_ENV_FILE}.new" <<EOF
# Generated by agentos afs_deploy.sh — do not edit manually (source: afs.conf)
AFS_QUOTA_SCAN_INTERVAL="${AFS_QUOTA_SCAN_INTERVAL}"
AFS_QUOTA_SCAN_ROOT="${AFS_QUOTA_SCAN_ROOT}"
AFS_QUOTA_SCAN_WORKERS="${AFS_QUOTA_SCAN_WORKERS}"
AFS_QUOTA_EGRESS_ROOT="${AFS_EGRESS_ROOT}"
AFS_QUOTA_LIMIT_BYTES="${AFS_QUOTA_LIMIT_BYTES}"
AFS_QUOTA_ESCALATION_STEP_BYTES="${AFS_QUOTA_ESCALATION_STEP_BYTES}"
AFS_QUOTA_ESCALATION_CAP_BYTES="${AFS_QUOTA_ESCALATION_CAP_BYTES}"
AFS_QUOTA_WINDOW_LADDER="${AFS_QUOTA_WINDOW_LADDER}"
AFS_QUOTA_WINDOW_POLL="${AFS_QUOTA_WINDOW_POLL}"
AFS_QUOTA_TERMINATE="${AFS_QUOTA_TERMINATE}"
AFS_QUOTA_ADX_URL="${AFS_QUOTA_ADX_URL}"
AFS_QUOTA_ADX_TOKEN="${AFS_QUOTA_ADX_TOKEN}"
AFS_QUOTA_ADX_TOKEN_FILE="${AFS_QUOTA_ADX_TOKEN_FILE}"
AFS_QUOTA_DENYLIST="${AFS_QUOTA_DENYLIST}"
AFS_QUOTA_STATE_DIR="${AFS_QUOTA_STATE_DIR}"
AFS_QUOTA_OWNER_SCAN_TIMEOUT="${AFS_QUOTA_OWNER_SCAN_TIMEOUT}"
EOF
    mv -f -- "${_AFS_QUOTA_ENV_FILE}.new" "${_AFS_QUOTA_ENV_FILE}"
    chmod 640 "${_AFS_QUOTA_ENV_FILE}"
}

_afs_write_wait_ready() {
    install -d -m 755 "${AFS_ROOT}/bin"
    cat > "${_AFS_WAIT_READY}" <<'EOF'
#!/usr/bin/env bash
# 轮询 HTTP /health 直至 2xx 或超时（systemd ExecStartPre 用）。
# 失败语义：非零退出 = 前置依赖没就绪，让 unit 明确失败（ExecStartPre 无 "-" 前缀）。
# 依赖方（node unit）靠 Restart=on-failure 重试：单次失败耗时 timeout+RestartSec，
# 大于 StartLimitIntervalSec 时 burst 不会累计，等价于"等到 meta 起来为止"。
set -u
url="$1"; timeout="${2:-60}"
deadline=$(( $(date +%s) + timeout ))
while [ "$(date +%s)" -lt "${deadline}" ]; do
    if command -v curl >/dev/null 2>&1; then
        curl -fsS --max-time 2 "${url}" >/dev/null 2>&1 && exit 0
    elif command -v wget >/dev/null 2>&1; then
        wget -q -T 2 -O /dev/null "${url}" >/dev/null 2>&1 && exit 0
    else
        # curl 是 install_deps.sh 的硬依赖；走到这里说明依赖没装全，不能静默放行
        echo "afs-wait-ready: neither curl nor wget found; install curl (deploy/install_deps.sh)" >&2
        exit 1
    fi
    sleep 1
done
echo "afs-wait-ready: timeout after ${timeout}s waiting ${url}" >&2
exit 1
EOF
    chmod 755 "${_AFS_WAIT_READY}"
}

# unit 内容指纹：up 里据此判断"重渲染后是否真的变了"。变了且服务已在跑时必须 restart
_afs_unit_fingerprint() {
    {
        cat "${_AFS_UNIT_NODE}" 2>/dev/null || true
        cat "${_AFS_UNIT_META}" 2>/dev/null || true
        cat "${_AFS_UNIT_QUOTA}" 2>/dev/null || true
    } | sha256sum | awk '{print $1}'
}

_afs_prepare_log_dir() {
    [ -n "${AFS_LOG_DIR}" ] || return 0
    # 降权：afs-meta 以 agentos 用户运行，日志目录与文件属主改为 agentos:agentos
    # （原 root:agentos 750 组只读授权随之失效，属预期；quota/node 仍以 root 运行，
    #  仅日志写入路径共享——写入按属主判定，root 经 CAP_DAC_OVERRIDE 不受影响）
    local owner="agentos"
    # 首选 install -d（建目录 + 收权限一步到位）；容器 overlay/无 chmod 权限的挂载点上
    # install 会因 chown/chmod 失败整体退出，此时退到 mkdir -p（目录存在即可，权限尽力而为）
    install -d -m 750 "${AFS_LOG_DIR}" 2>/dev/null \
        || mkdir -p "${AFS_LOG_DIR}" 2>/dev/null \
        || { warning "cannot create log dir ${AFS_LOG_DIR}"; return 1; }
    chown "${owner}:${owner}" "${AFS_LOG_DIR}" 2>/dev/null || true
    chmod 750 "${AFS_LOG_DIR}" 2>/dev/null || true
    local f
    for f in "$@"; do
        # 已存在的文件不重建（保留原有内容）；chown/chmod 用 || true 容忍只读挂载
        [ -e "${AFS_LOG_DIR}/afs-${f}.log" ] || install -m 640 /dev/null "${AFS_LOG_DIR}/afs-${f}.log" \
            || { warning "cannot create log file ${AFS_LOG_DIR}/afs-${f}.log"; return 1; }
        chown "${owner}:${owner}" "${AFS_LOG_DIR}/afs-${f}.log" 2>/dev/null || true
        chmod 640 "${AFS_LOG_DIR}/afs-${f}.log" 2>/dev/null || true
    done
    return 0
}

# 生成 logrotate 配置。目录缺失时只告警——不能让日志轮转的缺失阻断部署。
_afs_write_logrotate() {
    [ -n "${AFS_LOG_DIR}" ] || return 0
    local target="${_AFS_LOGROTATE_CONF}" dir
    dir="$(dirname "${target}")"
    if [ ! -d "${dir}" ]; then
        warning "logrotate directory ${dir} not found; skip logrotate (${AFS_LOG_DIR}/*.log will grow unbounded)"
        return 0
    fi
    cat > "${target}" <<EOF
# Generated by agentos afs deploy.sh — do not edit manually
${AFS_LOG_DIR}/*.log {
    daily
    maxsize 100M
    rotate 14
    missingok
    notifempty
    compress
    delaycompress
    copytruncate
}
EOF
    chmod 644 "${target}"
    return 0
}

_afs_unit_log_lines() {
    [ -n "${AFS_LOG_DIR}" ] || return 0
    local ver
    ver="$(systemctl --version 2>/dev/null | awk 'NR==1{print $2}' || true)"
    if ! [[ "${ver}" =~ ^[0-9]+$ ]] || [ "${ver}" -lt 240 ]; then
        info "systemd ${ver:-unknown} does not support StandardOutput=append; AFS logs go to journald"
        return 0
    fi
    printf 'StandardOutput=append:%s/afs-%s.log\nStandardError=append:%s/afs-%s.log\n' \
        "${AFS_LOG_DIR}" "$1" "${AFS_LOG_DIR}" "$1"
}

_afs_prepare_meta_data_dir() {
    # 降权：afs-meta 以 agentos 运行，local-file 元数据后端写 ${AFS_DATA_ROOT}/meta。
    # 顶目录 root:agentos 0750 只放组穿越、不交写权（quota/node 等其余子目录仍归
    # root 侧消费，防目录内文件被替换）；meta 子目录由部署预建并归 agentos——0750
    # 顶目录无 w 位，运行用户无法自建目录；升级场景递归恢复存量属主（幂等）。
    # etcd 后端不写本地 meta 数据，该对齐同样无害。
    chown root:agentos "${AFS_DATA_ROOT}" 2>/dev/null \
        && chmod 0750 "${AFS_DATA_ROOT}" 2>/dev/null \
        || warning "chown afs data root failed (meta runs as agentos): ${AFS_DATA_ROOT}"
    install -d -o agentos -g agentos -m 0750 "${AFS_DATA_ROOT}/meta" 2>/dev/null \
        || mkdir -p "${AFS_DATA_ROOT}/meta" 2>/dev/null \
        || warning "cannot create afs meta data dir: ${AFS_DATA_ROOT}/meta"
    chown -R agentos:agentos "${AFS_DATA_ROOT}/meta" 2>/dev/null || true
}

_afs_render_units() {
    local exec_start is_meta_owner=no prepare_outlets
    local node_log_lines meta_log_lines quota_log_lines=""
    exec_start=$(_afs_resolve_exec_start)
    _afs_is_meta_owner && is_meta_owner=yes
    install -d -m 755 "${AFS_ROOT}/bin"
    _afs_install_prepare_outlets
    prepare_outlets="$(_afs_prepare_outlets_path)"
    node_log_lines="$(_afs_unit_log_lines node)"
    meta_log_lines="$(_afs_unit_log_lines meta)"
    # quota unit 只要 enabled 就生成：枚举走数据目录（无 API 依赖），
    # 终止走本机 ADX apiserver（不可达时按发现失败跳过，不挡 unit 起来）
    if [ "${AFS_QUOTA_ENABLED}" = "yes" ]; then
        quota_log_lines="$(_afs_unit_log_lines quota)"
    fi
    # 日志落盘：目录/文件必须先建好——append: 在 ExecStartPre 之前打开 stdout，
    # 父目录不存在会让服务以 209/STDOUT 失败。建不出来就整段退回 journald（不能起不来）。
    if [ -n "${node_log_lines}${meta_log_lines}${quota_log_lines}" ]; then
        local _log_svcs=(node)
        if [ "${is_meta_owner}" = yes ]; then _log_svcs+=(meta); fi
        [ -n "${quota_log_lines}" ] && _log_svcs+=(quota)
        if _afs_prepare_log_dir "${_log_svcs[@]}"; then
            _afs_write_logrotate
        else
            warning "AFS log dir ${AFS_LOG_DIR} unusable; falling back to journald (logs won't survive reboot)"
            node_log_lines=""
            meta_log_lines=""
            quota_log_lines=""
        fi
    fi
    # Units are generated inline here (single source of truth; no units/ template files).
    # node unit: preparation runs locally. Meta readiness is checked by the
    # Node's authenticated gRPC registration after systemd starts the process.
    cat > "${_AFS_UNIT_NODE}" <<UNIT_EOF
[Unit]
Description=AgentOS AFS Data Node (OwnerFs)
After=network-online.target agentos-afs-meta.service
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
${node_log_lines}
# A mount unit was rejected by systemd ("Where= setting doesn't match unit name"
# unless the unit name equals the escaped mountpoint path) -> ExecStartPre instead.
# /run dirs are lost on reboot and afs-node only canonicalizes (never creates)
# mountpoints, so they are rebuilt unconditionally before every start.
ExecStartPre=${prepare_outlets} ${AFS_OWNERFS_MOUNT} ${AFS_OUTLET_IMPORT_ROOT} ${AFS_EGRESS_ROOT}
ExecStart=${exec_start}
Restart=on-failure
RestartSec=5s
KillMode=mixed
KillSignal=SIGTERM
TimeoutStopSec=60s
UMask=0022
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
UNIT_EOF
    chmod 644 "${_AFS_UNIT_NODE}"
    # meta unit: master node only.
    if [ "${is_meta_owner}" = yes ]; then
        # 降权前置：meta 数据目录属主对齐（仅 meta owner 节点需要）
        _afs_prepare_meta_data_dir
        cat > "${_AFS_UNIT_META}" <<UNIT_EOF
[Unit]
Description=AgentOS AFS Metadata (meta)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User=agentos
${meta_log_lines}
ExecStart=${AFS_ROOT}/bin/afs-meta --config ${AFS_ETC_DIR}/meta.toml
Restart=on-failure
RestartSec=5s
KillMode=mixed
KillSignal=SIGTERM
TimeoutStopSec=30s
UMask=0022
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
UNIT_EOF
        chmod 644 "${_AFS_UNIT_META}"
    elif [ -f "${_AFS_UNIT_META}" ]; then
        warning "this node is no longer the AFS Meta owner; disabling and removing stale ${_AFS_UNIT_META}"
        systemctl disable --now agentos-afs-meta.service >/dev/null 2>&1 || true
        rm -f "${_AFS_UNIT_META}"
    fi
    # quota watchdog unit：传感器 + 行刑人（扫描 + 阈值判定 + 经 ADX 终止）。
    # DELETE 带 WorkspaceQuotaExceeded 原因与 create 熔断属 ADX 侧扩展，落地后
    # 仅改脚本的 AdxClient 一处，unit 不变。放在 node 之后（After=，数据池目录
    # 已由 install 建立），无硬门禁——ADX 不可达按"发现失败跳过本轮"处理。
    if [ "${AFS_QUOTA_ENABLED}" = "yes" ]; then
        cat > "${_AFS_UNIT_QUOTA}" <<UNIT_EOF
[Unit]
Description=AgentOS AFS Workspace Quota Watchdog (scan + threshold + terminate)
After=network-online.target agentos-afs-node.service
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
${quota_log_lines}
EnvironmentFile=${_AFS_QUOTA_ENV_FILE}
ExecStart=${AFS_PYTHON_BIN} ${AFS_ROOT}/bin/quota_watchdog.py run
Restart=on-failure
RestartSec=10s
KillMode=mixed
KillSignal=SIGTERM
TimeoutStopSec=30s
UMask=0077
# 巡检 IO 用 idle 档：全量遍历的读 IO 不与业务沙箱争磁盘（设计 §4 的扫描预算约束）
IOSchedulingClass=idle
Nice=10

[Install]
WantedBy=multi-user.target
UNIT_EOF
        chmod 644 "${_AFS_UNIT_QUOTA}"
    elif [ -f "${_AFS_UNIT_QUOTA}" ] \
        || [ -L "/etc/systemd/system/multi-user.target.wants/agentos-afs-quota-watchdog.service" ] \
        || systemctl is-active --quiet agentos-afs-quota-watchdog.service 2>/dev/null; then
        # enabled=no 的语义是"这个节点不跑巡检"，不是"只删文件"。必须先停进程再删
        # unit：unit 一删 systemctl 就找不到它，但 systemd 仍托管着那个 cgroup，
        # 进程会带着旧参数继续扫描、继续终止沙箱——运维以为关掉了，实际还在执法。
        # 三个条件都要认：unit 文件、wants 软链、以及"文件已被删但进程还活着"的
        # 历史遗留态（旧版本只删文件，必须能被这版收敛掉）。顺带清 wants 软链，
        # 否则留下指向不存在 unit 的悬空链接，之后连 enable 都做不了。
        if command -v systemctl >/dev/null 2>&1; then
            systemctl disable --now agentos-afs-quota-watchdog.service >/dev/null 2>&1 || true
        fi
        rm -f "${_AFS_UNIT_QUOTA}" \
              "/etc/systemd/system/multi-user.target.wants/agentos-afs-quota-watchdog.service"
    fi
    if command -v systemctl >/dev/null 2>&1; then
        systemctl daemon-reload
    else
        # unit 已落盘但没人加载：非 systemd 主机上 up 本来就会 error，这里不静默也不崩
        warning "systemctl not found; unit files written but not loaded (AFS requires systemd: 'up' will fail)"
    fi
}

# ===== install =====
afs_do_install() {
    if _afs_should_skip; then
        info "AFS storage disabled (AFS_ENABLED=no), skipping"
        return 0
    fi
    _afs_resolve_tls_mode
    info "Installing AFS (OwnerFs) workspace storage"

    _afs_resolve_node_id
    _afs_check_binaries

    # 1. 目录规划（outlet 目录由 deploy 建，AFS 启动只校验；data 目录在此创建）
    install -d -m 755 "${AFS_ROOT}/bin" "${AFS_ROOT}/etc" "${AFS_ROOT}/run"
    install -d -m 700 "${AFS_DATA_ROOT}"
    install -d -m 755 "${AFS_ETC_DIR}"
    # outlet_users_root（物理层 = 数据卷挂载点，普通目录；与旧 .users 数据根重叠）
    install -d -m 755 "${AFS_OUTLET_USERS_ROOT}"
    # ownerfs 数据池根：与 outlet_users_root 同一处（配置层已强制一致）。
    # 权限收 0700——里面是各 workspace 的裸数据，不该被普通用户遍历。
    # 注意：若目录已存在（老数据接管场景），install -d 不改既有权限与内容。
    install -d -m 700 "${AFS_OWNERFS_DATA_DIR}"
    # 数据目录必须对 agentos 可穿透：跨节点访问由 NFS AUTH_SYS 在服务端按 uid/gid 判定，
    # 客户端的 CAP_DAC_OVERRIDE 不参与，缺 x 位会让远端读写用户 home 得到 EACCES。
    # 只授 --x（可穿不可列）；chmod 会把 ACL mask 收回 ---（条目失效），故每次 install 后重设。
    local _afs_agentos_uid
    _afs_agentos_uid="$(id -u agentos)" || error "Missing agentos account"
    if command -v setfacl >/dev/null 2>&1; then
        setfacl -m "u:${_afs_agentos_uid}:--x" "${AFS_OWNERFS_DATA_DIR}" 2>/dev/null \
            || warning "setfacl on ${AFS_OWNERFS_DATA_DIR} failed: cross-node home access needs CAP_DAC_OVERRIDE"
    else
        warning "setfacl not found (install 'acl'): cross-node home access needs CAP_DAC_OVERRIDE"
    fi
    # outlet_import_root（拓扑层父目录，普通目录）
    install -d -m 755 "${AFS_OUTLET_IMPORT_ROOT}"
    # outlet_public_root（表现层落点，tmpfs 由 node.service ExecStartPre / up 幂等挂载；预建挂载点目录）
    install -d -m 755 "${AFS_EGRESS_ROOT}"
    # ownerfs 工作挂载点（tmpfs；预建挂载点目录）
    install -d -m 755 "${AFS_OWNERFS_MOUNT}"

    # 2. 前置检查
    if ! command -v fusermount3 >/dev/null 2>&1; then
        error "fusermount3 not found; install fuse3 (install_deps.sh already covers it)"
    fi
    [ -e "/dev/fuse" ] || error "/dev/fuse missing; FUSE unavailable on this kernel"
    # 3. 证书由 enterprise 证书准备流程提供，AFS 只读取固定路径。
    _afs_require_tls_material

    # 4. 配置渲染（meta 仅 master_nodes[0]；node 全节点）
    if _afs_is_meta_owner; then
        _afs_render_meta_toml
        info "meta.toml rendered (node_id=${AFS_NODE_ID}, grpc=${AFS_META_GRPC_PORT}, rest=${AFS_META_REST_PORT})"
    fi
    _afs_render_node_toml
    info "node.toml rendered (node_id=${AFS_NODE_ID}, grpc=${AFS_NODE_GRPC_PORT}, outlet_public=${AFS_EGRESS_ROOT}, outlet_users=${AFS_OUTLET_USERS_ROOT}, workspace_api=$([ "${AFS_WORKSPACE_API_ENABLED}" = "yes" ] && echo "${AFS_WORKSPACE_API_LISTEN}" || echo off))"

    # 4b. 工作区配额巡检：脚本 + EnvironmentFile（须先于 _afs_render_units——
    # quota unit 引用 env 文件；unit 本身在 _afs_render_units 里内联生成）
    if [ "${AFS_QUOTA_ENABLED}" = "yes" ]; then
        local _quota_script_state="unchanged"
        _afs_install_quota_watchdog && _quota_script_state="updated" || true
        _afs_render_quota_env
        info "quota watchdog ${_quota_script_state} (${AFS_ROOT}/bin/quota_watchdog.py, env=${_AFS_QUOTA_ENV_FILE}, scan_root=${AFS_QUOTA_SCAN_ROOT}, default_limit=${AFS_QUOTA_LIMIT_BYTES} bytes, interval=${AFS_QUOTA_SCAN_INTERVAL}s, terminate=${AFS_QUOTA_TERMINATE})"
    fi

    # 5. mount units + NFS 导出（先确保 nfs-server 存活）
    _afs_ensure_nfs_server
    _afs_render_units
    _afs_render_nfs_export

    success "AFS install completed on this node (role=$(_afs_is_master && echo master || echo worker), node_id=${AFS_NODE_ID}); run 'up' to start services"
}

# ===== readiness 门禁（up 用）=====
_afs_wait_http() {
    local url="$1" tries="${2:-30}"
    local i
    if ! command -v curl >/dev/null 2>&1 && [[ "${url}" == https://* ]]; then
        warning "AFS mTLS readiness checks require curl"
        return 1
    fi
    if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
        warning "AFS readiness checks require curl or wget; neither is installed"
        return 1
    fi
    for i in $(seq 1 "${tries}"); do
        if command -v curl >/dev/null 2>&1; then
            _afs_curl "${url}" -fsS --max-time 2 >/dev/null 2>&1 && return 0
        elif command -v wget >/dev/null 2>&1; then
            wget -q -T 2 -O /dev/null "${url}" >/dev/null 2>&1 && return 0
        fi
        sleep 1
    done
    return 1
}

# ===== outlet 预校验（up 用；对齐 AFS node 启动 fail-fast 语义）=====
# 4 路径全部校验"存在 + 预期类型"：
#   outlet_users_root / outlet_import_root: 普通目录（deploy 建）
#   outlet_public_root:                     tmpfs 挂载（node.service ExecStartPre / up 幂等挂）
#   ownerfs_mount:                          FUSE 挂载点，启动前必须空闲（afs-node 自己挂）
_afs_check_outlets() {
    local p fstype
    for p in "${AFS_OUTLET_USERS_ROOT}" "${AFS_OUTLET_IMPORT_ROOT}"; do
        [ -d "${p}" ] || error "outlet check failed: ${p} must exist (plain directory; run install)"
    done
    for p in "${AFS_EGRESS_ROOT}"; do
        [ -d "${p}" ] || error "outlet check failed: ${p} must exist (tmpfs mountpoint; run install)"
        fstype=$(findmnt -no FSTYPE --target "${p}" 2>/dev/null || true)
        [ "${fstype}" = "tmpfs" ] || error "outlet check failed: ${p} must be a tmpfs mount (got: ${fstype:-not mounted})"
    done
    # ownerfs_mount: 挂载点必须存在且【未挂载】——afs-node 启动时自己挂（预挂会报 already mounted）
    # 例外: afs-node 运行态下 FUSE 自挂载存在是预期（幂等重跑 up 时服务已运行）
    [ -d "${AFS_OWNERFS_MOUNT}" ] || error "outlet check failed: ${AFS_OWNERFS_MOUNT} must exist (mountpoint dir; run install)"
    if mountpoint -q "${AFS_OWNERFS_MOUNT}" 2>/dev/null && ! _afs_node_holds_mount; then
        error "outlet check failed: ${AFS_OWNERFS_MOUNT} must NOT be pre-mounted (afs-node mounts it itself); umount it first"
    fi
}

# ===== ownerfs FUSE 挂载态校验（node 起来后；堵住"假目录=空 workspace"的丢数据路径）=====
_afs_ownerfs_mount_ok() {
    local p="${AFS_OWNERFS_MOUNT}" fstype
    [ -d "${p}" ] || return 1
    mountpoint -q "${p}" 2>/dev/null || return 1
    fstype=$(findmnt -no FSTYPE --target "${p}" 2>/dev/null || true)
    case "${fstype}" in
        fuse|fuse.*) return 0 ;;
        *) return 1 ;;
    esac
}

_afs_check_ownerfs_mount() {
    local p="${AFS_OWNERFS_MOUNT}" fstype
    if _afs_ownerfs_mount_ok; then
        fstype=$(findmnt -no FSTYPE --target "${p}" 2>/dev/null || true)
        success "ownerfs FUSE mounted at ${p} (fstype=${fstype})"
        return 0
    fi
    [ -d "${p}" ] || error "ownerfs mount check failed: ${p} missing (ExecStartPre mkdir did not run?)"
    mountpoint -q "${p}" 2>/dev/null \
        || error "ownerfs mount check failed: ${p} is NOT a mount point (afs-node failed to mount FUSE); refusing to treat an empty tmpfs dir as workspace storage"
    fstype=$(findmnt -no FSTYPE --target "${p}" 2>/dev/null || true)
    error "ownerfs mount check failed: ${p} has fstype '${fstype:-unknown}', expected fuse / fuse.afs-ownerfs"
}

# ===== up =====
afs_do_up() {
    local config_prevalidated=no
    case "${1:-}" in
        "") ;;
        --config-prevalidated) config_prevalidated=yes ;;
        *) error "internal: afs_do_up: unknown arg '$1'" ;;
    esac
    if _afs_should_skip; then
        info "AFS storage disabled (AFS_ENABLED=no), skipping"
        return 0
    fi
    _afs_resolve_tls_mode
    if ! _afs_should_use_systemd; then
        error "AFS requires systemd (nohup fallback not implemented in this pass; see afs_deploy.sh print_help)"
    fi
    # ===== install 产物前置检查 =====
    # up 只负责"把已安装好的东西拉起来"，产物缺失时必须在启动前就说清楚缺什么、
    local _missing=() _unit_f _cfg_f _bin_f
    _unit_f="${_AFS_UNIT_NODE}"
    _cfg_f="${AFS_ETC_DIR}/node.toml"
    _bin_f="${AFS_ROOT}/bin/afs-node"

    [ -f "${_unit_f}" ] || _missing+=("unit 文件: ${_unit_f}")
    [ -f "${_cfg_f}" ]  || _missing+=("渲染配置: ${_cfg_f}")
    if [ "${AFS_USE_ADXCTL}" != "yes" ]; then
        # adxctl 模式的可执行文件由 _afs_resolve_exec_start 单独校验，这里只查直连模式
        [ -x "${_bin_f}" ] || _missing+=("二进制: ${_bin_f}（可执行）")
    fi
    if [ "${#_missing[@]}" -gt 0 ]; then
        {
            echo -e "\033[31m❌ AFS 尚未安装完整，无法 up。缺少：\033[0m"
            local _m
            for _m in "${_missing[@]}"; do
                echo -e "\033[31m     - ${_m}\033[0m"
            done
            echo -e "\033[33m   up 不会自行生成这些产物，请先执行：\033[0m"
            echo -e "\033[33m     bash afs/afs_deploy.sh install\033[0m"
            echo -e "\033[33m   （二进制来自发行包，需经 'agentos.sh install' 的 afs 模块钩子投放）\033[0m"
        } >&2
        exit 1
    fi
    _afs_resolve_node_id

    # 与 node.service 的 ExecStartPre 共用同一实现。每次都重装：只在缺失时装
    # 会让升级后的机器一直跑旧版本，"缺失判断"并不等于"内容是最新的"。
    local _prep_outlets
    _prep_outlets="$(_afs_prepare_outlets_path)"
    _afs_install_prepare_outlets
    bash "${_prep_outlets}" "${AFS_OWNERFS_MOUNT}" "${AFS_OUTLET_IMPORT_ROOT}" "${AFS_EGRESS_ROOT}" \
        || error "afs-prepare-outlets.sh failed (egress tmpfs / ownerfs mount point not ready)"

    # nfs-server 存活保证（workspace-storage down 可能停过它；AFS 导出依赖 nfsd）
    _afs_ensure_nfs_server

    # outlet 校验（挂载后完整 fail-fast: 4 路径存在+预期类型）
    _afs_check_outlets

    if [ "${config_prevalidated}" = no ]; then
        # 配置幂等刷新（端点/证书可能随集群就绪变化）
        if _afs_is_meta_owner && [ -f "$(_afs_template_dir)/meta.toml" ]; then
            _afs_render_meta_toml
        fi
        _afs_render_node_toml
    fi

    # quota watchdog 幂等刷新（脚本 + EnvironmentFile；须先于 unit 渲染——unit 引用 env 文件）。
    # env 与脚本内容各记一个指纹：AFS_QUOTA_* 变更或脚本换版只 restart watchdog，
    # 不动 node/meta（unit 指纹不含这两者，避免配额改动连坐重启存储面）。
    local quota_env_before="" quota_env_after="" quota_script_changed=no
    if [ -f "${_AFS_QUOTA_ENV_FILE}" ]; then
        quota_env_before="$(sha256sum "${_AFS_QUOTA_ENV_FILE}" 2>/dev/null | awk '{print $1}')"
    fi
    if [ "${AFS_QUOTA_ENABLED}" = "yes" ]; then
        _afs_install_quota_watchdog && quota_script_changed=yes || true
        _afs_render_quota_env
    fi

    local unit_before unit_after unit_changed=no meta_was_active=no node_was_active=no
    unit_before="$(_afs_unit_fingerprint)"
    _afs_render_units
    unit_after="$(_afs_unit_fingerprint)"
    [ "${unit_before}" = "${unit_after}" ] || unit_changed=yes
    # 只有"本来就在跑"的 unit 才需要 restart：冷启动的 enable --now 已经加载新 unit
    systemctl is-active --quiet agentos-afs-meta.service 2>/dev/null && meta_was_active=yes
    systemctl is-active --quiet agentos-afs-node.service 2>/dev/null && node_was_active=yes

    # meta（仅 master_nodes[0]）
    if _afs_is_meta_owner && [ -f "${_AFS_UNIT_META}" ]; then
        info "Starting agentos-afs-meta..."
        systemctl reset-failed agentos-afs-meta.service 2>/dev/null || true
        systemctl enable --now agentos-afs-meta.service >/dev/null 2>&1 || systemctl start agentos-afs-meta.service
        if [ "${unit_changed}" = "yes" ] && [ "${meta_was_active}" = "yes" ]; then
            info "unit content changed since last run; restarting agentos-afs-meta to apply"
            systemctl restart agentos-afs-meta.service 2>/dev/null || true
        fi
        _afs_wait_http "http://127.0.0.1:${AFS_META_REST_PORT}/health" 30 \
            || error "afs-meta /health not ready on 127.0.0.1:${AFS_META_REST_PORT} (check 'systemctl status agentos-afs-meta')"
        success "afs-meta ready (http://127.0.0.1:${AFS_META_REST_PORT}/health)"
    fi

    # node
    info "Starting agentos-afs-node..."
    # 重试不被 StartLimitBurst 卡死: 上一轮 crash 累计 5 次后 systemd 拒绝再启
    systemctl reset-failed agentos-afs-node.service 2>/dev/null || true
    systemctl enable --now agentos-afs-node.service >/dev/null 2>&1 || systemctl start agentos-afs-node.service
    if [ "${unit_changed}" = "yes" ] && [ "${node_was_active}" = "yes" ]; then
        info "unit content changed since last run; restarting agentos-afs-node to apply"
        systemctl restart agentos-afs-node.service 2>/dev/null || true
    fi

    # readiness 门禁（systemd 只保顺序不保就绪）
    _afs_wait_http "http://127.0.0.1:${AFS_NODE_REST_PORT}/health" 30 \
        || error "afs-node /health not ready (check 'systemctl status agentos-afs-node')"
    # FUSE 在启动流程内同步挂载（mount_fuse，失败即 node 启动失败），不存在"首次 workspace 才懒挂"；
    # 必须校验真的挂上，否则空 tmpfs 目录会被当成可用 workspace 静默吞掉写入。
    _afs_check_ownerfs_mount
    # workspace API 探活（AFS_WORKSPACE_API_ENABLED=yes 时；路由 /healthz 已落地）。
    # listen 取 AFS_WORKSPACE_API_LISTEN 的 host:port（默认 127.0.0.1:18889）。
    if [ "${AFS_WORKSPACE_API_ENABLED}" = "yes" ]; then
        _afs_wait_http "$(_afs_workspace_base_url)/healthz" 20 \
            || error "afs-node workspace API /healthz not ready at ${AFS_WORKSPACE_API_LISTEN} (check 'systemctl status agentos-afs-node' and node.toml [ownerfs_workspace_api])"
    fi

    # quota watchdog：观测组件，启动失败不阻断 up（不能让巡检起不来拖住存储面）。
    # 必须用 if 包住：set -e 下 `a || b` 两侧都失败会让函数直接返回，巡检装不起来
    # 就整体中断 up——观测组件不该拖住存储面。
    # 刻意放在 workspace API 探活之后——首轮枚举大概率成功。
    if [ "${AFS_QUOTA_ENABLED}" = "yes" ] && [ -f "${_AFS_UNIT_QUOTA}" ]; then
        quota_env_after="$(sha256sum "${_AFS_QUOTA_ENV_FILE}" 2>/dev/null | awk '{print $1}')"
        local quota_was_active=no
        systemctl is-active --quiet agentos-afs-quota-watchdog.service 2>/dev/null && quota_was_active=yes
        info "Starting agentos-afs-quota-watchdog..."
        systemctl reset-failed agentos-afs-quota-watchdog.service 2>/dev/null || true
        if ! { systemctl enable --now agentos-afs-quota-watchdog.service || systemctl start agentos-afs-quota-watchdog.service; }; then
            warning "agentos-afs-quota-watchdog failed to start; AFS storage is up, quota scanning is not running (check 'systemctl status agentos-afs-quota-watchdog')"
        fi
        if [ "${quota_was_active}" = "yes" ] \
            && { [ "${unit_changed}" = "yes" ] || [ "${quota_script_changed}" = "yes" ] \
                 || [ "${quota_env_before}" != "${quota_env_after}" ]; }; then
            info "quota watchdog unit/env/script changed since last run; restarting agentos-afs-quota-watchdog to apply"
            systemctl restart agentos-afs-quota-watchdog.service 2>/dev/null || true
        fi
    fi

    success "AFS services are up (node_id=${AFS_NODE_ID})"
}

# ===== down =====
_afs_unmount_imports() {
    [ -d "${AFS_OUTLET_IMPORT_ROOT}" ] || return 0
    local _im _imports_umounted=0
    while IFS= read -r _im; do
        [ -n "${_im}" ] || continue
        umount -l "${_im}" 2>/dev/null && _imports_umounted=$((_imports_umounted + 1)) || true
    done < <(findmnt -rno TARGET 2>/dev/null | grep "^${AFS_OUTLET_IMPORT_ROOT}/" | sort -r || true)
    [ "${_imports_umounted}" -eq 0 ] \
        || info "unmounted ${_imports_umounted} import mount(s) under ${AFS_OUTLET_IMPORT_ROOT}"
    return 0
}

# down 路径的 best-effort 卸载：findmnt 缺失时跳过并返回 0，避免中断 down 后续收尾；
# clean 的挂载门禁由 _afs_clean_ready 单独 fail-closed 校验。
_afs_unmount_egress_tmpfs() {
    local _t=0 _top
    if ! command -v findmnt >/dev/null 2>&1; then
        warning "findmnt not available; skipping egress tmpfs unmount at ${AFS_EGRESS_ROOT:-<unset>}"
        return 0
    fi
    while [ "${_t}" -lt 5 ]; do
        _top="$(findmnt -rno FSTYPE --target "${AFS_EGRESS_ROOT}" 2>/dev/null | tail -1 || true)"
        case "${_top}" in
            ""|autofs|autofs4) break ;;   # 无挂载 / 只剩合法 autofs → 完成
            tmpfs*) umount -l "${AFS_EGRESS_ROOT}" 2>/dev/null || break ;;
            *) break ;;                    # 其他 fstype 不是我们叠的，不动
        esac
        _t=$((_t+1))
        sleep 1
    done
    return 0
}

# 仅由 clean 调用：egress 根（以及其下）完全无挂载时清空底层目录内容。
# down / 普通 uninstall 不得调用，避免停服或保留数据的卸载路径删除用户目录。
# 无法确认挂载状态（findmnt 缺失或执行失败）时必须 fail-closed，返回非零且不删除。
_afs_purge_egress_residue() {
    local _root="${AFS_EGRESS_ROOT:-}" _mounted=no _m _mounts
    [ -n "${_root}" ] && [ "${_root}" != "/" ] && [ -d "${_root}" ] || return 0
    if ! command -v findmnt >/dev/null 2>&1; then
        warning "findmnt not available; cannot verify egress mounts at ${_root}; skipping egress purge"
        return 1
    fi
    if ! _mounts="$(findmnt -rno TARGET 2>/dev/null)"; then
        warning "findmnt failed; cannot verify egress mounts at ${_root}; skipping egress purge"
        return 1
    fi
    _root="${_root%/}"
    while IFS= read -r _m; do
        [ -n "${_m}" ] || continue
        case "${_m}" in
            "${_root}"|"${_root}"/*) _mounted=yes; break ;;
        esac
    done <<< "${_mounts}"
    if [ "${_mounted}" = "yes" ]; then
        info "egress ${AFS_EGRESS_ROOT} still has active mount(s); skipping residue purge"
        return 0
    fi
    find "${AFS_EGRESS_ROOT}" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
}

# 只在 AFS 自己的挂载点动作，不碰宿主机其他 FUSE。
_afs_unmount_ownerfs() {
    findmnt -rno TARGET "${AFS_OWNERFS_MOUNT}" >/dev/null 2>&1 || return 0
    local _f=0
    while [ "${_f}" -lt 3 ]; do
        if fusermount3 -uz "${AFS_OWNERFS_MOUNT}" 2>/dev/null; then
            sleep 1
            findmnt -rno TARGET "${AFS_OWNERFS_MOUNT}" >/dev/null 2>&1 || {
                info "lazy-unmounted residual ownerfs FUSE mount at ${AFS_OWNERFS_MOUNT}"
                return 0
            }
        fi
        _f=$((_f+1))
    done
    warning "ownerfs FUSE mount at ${AFS_OWNERFS_MOUNT} still present after lazy unmount attempts; check 'mount | grep ${AFS_OWNERFS_MOUNT}'"
    return 0
}

afs_do_down() {
    if _afs_should_skip; then return 0; fi
    info "Stopping AFS services"
    _afs_unmount_imports
    _afs_unmount_egress_tmpfs
    if _afs_should_use_systemd; then
        # 先停巡检（它按 listdir 扫数据目录 + 调本机 ADX 反查），再停存储面
        systemctl stop agentos-afs-quota-watchdog.service 2>/dev/null || true
        systemctl stop agentos-afs-node.service 2>/dev/null || true
        systemctl stop agentos-afs-meta.service 2>/dev/null || true
        local _w=0
        while [ "${_w}" -lt 15 ]; do
            systemctl -q is-active agentos-afs-node.service 2>/dev/null \
                || systemctl -q is-active agentos-afs-meta.service 2>/dev/null || break
            sleep 1
            _w=$((_w+1))
        done
        # 兜底: systemd 追踪已丢失（unit 被删/daemon-reload 竞态）时按进程名强停
        pgrep -x afs-node >/dev/null 2>&1 && pkill -x afs-node 2>/dev/null || true
        pgrep -x afs-meta >/dev/null 2>&1 && pkill -x afs-meta 2>/dev/null || true
    fi
    _afs_unmount_ownerfs
    _afs_withdraw_nfs_export
    # down / 普通 uninstall 只停组件，不删除 egress 根内容；残留清理由显式 clean 执行。
    success "AFS services stopped"
}

afs_do_restart() {
    local preflight=no
    case "${1:-}" in
        "") ;;
        --preflight) preflight=yes ;;
        *) error "internal: afs_do_restart: unknown arg '$1'" ;;
    esac
    if _afs_should_skip; then
        return 0
    fi
    _afs_resolve_tls_mode
    _afs_check_binaries
    _afs_resolve_node_id

    local stage original_etc="${AFS_ETC_DIR}"
    stage=$(mktemp -d "${original_etc}/.restart.XXXXXX") \
        || error "cannot create AFS restart staging directory under ${original_etc}"
    trap 'rm -rf -- "${stage}"' EXIT
    AFS_ETC_DIR="${stage}"
    if _afs_is_meta_owner; then
        _afs_render_meta_toml "${original_etc}/meta.toml"
    fi
    _afs_render_node_toml
    AFS_ETC_DIR="${original_etc}"

    if [ "${preflight}" = yes ]; then
        rm -rf -- "${stage}"
        trap - EXIT
        success "AFS restart preflight passed"
        return 0
    fi

    afs_do_down
    if _afs_is_meta_owner; then
        mv -f -- "${stage}/meta.toml" "${AFS_ETC_DIR}/meta.toml"
    fi
    mv -f -- "${stage}/node.toml" "${AFS_ETC_DIR}/node.toml"
    rmdir -- "${stage}"
    trap - EXIT
    sleep 2
    afs_do_up --config-prevalidated
}

# ===== uninstall（保留 data/tls/bin/token）=====
afs_do_uninstall() {
    if _afs_should_skip; then return 0; fi
    info "Uninstalling AFS (data/certs/binaries preserved)"
    afs_do_down
    if _afs_should_use_systemd; then
        systemctl disable agentos-afs-node.service >/dev/null 2>&1 || true
        systemctl disable agentos-afs-meta.service >/dev/null 2>&1 || true
        systemctl disable agentos-afs-quota-watchdog.service >/dev/null 2>&1 || true
        # 清理历史遗留的非规范 mount unit（afs-pool.mount 等；现行方案走 ExecStartPre）
        systemctl disable afs-pool.mount afs-ownerfs.mount >/dev/null 2>&1 || true
        rm -f /etc/systemd/system/afs-pool.mount /etc/systemd/system/afs-ownerfs.mount
        rm -f "${_AFS_UNIT_NODE}" "${_AFS_UNIT_META}" "${_AFS_UNIT_QUOTA}"
        systemctl daemon-reload 2>/dev/null || true
    fi
    # down 已撤导出，这里再调一次保证幂等（uninstall 可能在 down 之外的路径上跑）
    _afs_withdraw_nfs_export
    # nfs-server 回滚: install 时我们 enable 了它，卸载要回滚这个副作用；
    # 但只在 AFS 是唯一导出方时才停，避免打断宿主上其他 NFS 共享。
    _afs_release_nfs_server
    rm -f "${_AFS_LOGROTATE_CONF}" 2>/dev/null || true
    success "AFS uninstall completed (data/tls/bin preserved; 'clean' purges)"
}

# clean 前置门禁：确认 AFS 服务/进程已停，且 ownerfs 挂载点与数据根下无残留挂载。
# 返回 0=可清理，1=存在阻塞（调用方应拒绝删数据）。
_afs_clean_ready() {
    local _blocked=0 _svc _root _m _mounts
    if ! command -v pgrep >/dev/null 2>&1; then
        warning "pgrep not available; cannot verify AFS processes, refusing to clean data"
        return 1
    fi
    if _afs_should_use_systemd; then
        for _svc in agentos-afs-quota-watchdog.service agentos-afs-node.service agentos-afs-meta.service; do
            if systemctl is-active --quiet "${_svc}" 2>/dev/null; then
                warning "AFS service ${_svc} is still active; refusing to clean data"
                _blocked=1
            fi
        done
    fi
    if pgrep -x afs-node >/dev/null 2>&1 || pgrep -x afs-meta >/dev/null 2>&1; then
        warning "AFS processes (afs-node/afs-meta) are still running; refusing to clean data"
        _blocked=1
    fi
    if [ -n "${AFS_ROOT:-}" ] && pgrep -f -- "${AFS_ROOT}/bin/quota_watchdog.py" >/dev/null 2>&1; then
        warning "AFS quota watchdog is still running; refusing to clean data"
        _blocked=1
    fi
    if ! command -v findmnt >/dev/null 2>&1; then
        warning "findmnt not available; cannot verify AFS mounts, refusing to clean data"
        return 1
    fi
    if ! _mounts="$(findmnt -rno TARGET 2>/dev/null)"; then
        warning "findmnt failed; cannot verify AFS mounts, refusing to clean data"
        return 1
    fi
    for _root in "${AFS_OWNERFS_MOUNT:-}" "${AFS_OWNERFS_DATA_DIR:-}"; do
        [ -n "${_root}" ] || continue
        if [ "${_root}" = "/" ]; then
            warning "unsafe path '/' for AFS mount check; refusing to clean data"
            _blocked=1
            continue
        fi
        _root="${_root%/}"
        while IFS= read -r _m; do
            [ -n "${_m}" ] || continue
            case "${_m}" in
                "${_root}"|"${_root}"/*)
                    warning "AFS mount still present at ${_m}; refusing to clean data"
                    _blocked=1
                    break
                    ;;
            esac
        done <<< "${_mounts}"
    done
    return "${_blocked}"
}

# ===== clean（彻底清理，交互确认；含 workspace 物理数据）=====
afs_do_clean() {
    if [ "${AFS_FORCE:-}" != "yes" ]; then
        warning "This will DELETE AFS data (${AFS_DATA_ROOT}), workspace data (${AFS_OWNERFS_DATA_DIR}), outlet egress residue (${AFS_EGRESS_ROOT}), TLS (${AFS_ROOT}/tls) and token; logs (${AFS_LOG_DIR:-journald}), rendered config in ${AFS_ETC_DIR} and binaries are kept"
        printf "Type 'yes' to confirm: "
        local reply; read -r reply
        [ "${reply}" = "yes" ] || { info "Aborted"; return 0; }
    fi
    afs_do_uninstall
    if ! _afs_clean_ready; then
        error "AFS services or mounts are still active; refusing to clean AFS data"
    fi
    # egress 清理放在删除数据之前：无法确认挂载状态时直接失败，避免部分清理。
    _afs_purge_egress_residue \
        || error "failed to verify or purge egress residue at ${AFS_EGRESS_ROOT:-<unset>}; refusing to clean AFS data"
    # 空值/根路径守卫：配置损坏或未加载时宁可不删，避免 `rm -rf` 落到空路径或 `/`。
    if [ -n "${AFS_DATA_ROOT:-}" ] && [ "${AFS_DATA_ROOT}" != "/" ]; then
        rm -rf -- "${AFS_DATA_ROOT}"
    fi
    if [ -n "${AFS_ROOT:-}" ] && [ "${AFS_ROOT}" != "/" ]; then
        rm -rf -- "${AFS_ROOT}/tls"
    fi
    if [ -n "${AFS_WORKSPACE_TOKEN_FILE:-}" ] && [ "${AFS_WORKSPACE_TOKEN_FILE}" != "/" ]; then
        rm -f -- "${AFS_WORKSPACE_TOKEN_FILE}"
    fi
    # workspace 物理数据根（ownerfs 数据池）一并清空。只删目录内容、保留根目录本身，
    # 避免误删根目录，同时保留目录权限与后续挂载点语义。
    if [ -n "${AFS_OWNERFS_DATA_DIR:-}" ] && [ "${AFS_OWNERFS_DATA_DIR}" != "/" ] && [ -d "${AFS_OWNERFS_DATA_DIR}" ]; then
        find "${AFS_OWNERFS_DATA_DIR}" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
    fi
    # 日志目录保留：clean 只清理数据/workspace/TLS/token，历史日志由运维/日志系统管理。
    success "AFS data/workspace/tls/token purged (logs preserved)"
}

# ===== status（输出 `组件|服务|状态|详情` 行，接入 agentos.sh status 表格）=====
afs_do_status() {
    if _afs_should_skip; then
        echo "afs|-|disabled|AFS_ENABLED=no|-"
        return 0
    fi
    _afs_resolve_node_id
    local rc=0 state
    # meta
    if _afs_is_meta_owner && _afs_should_use_systemd && systemctl list-unit-files 2>/dev/null | grep '^agentos-afs-meta\.service' >/dev/null; then
        if systemctl is-active --quiet agentos-afs-meta.service 2>/dev/null; then
            _afs_wait_http "http://127.0.0.1:${AFS_META_REST_PORT}/health" 1 \
                && echo "afs|afs-meta|running|/health ok" \
                || { echo "afs|afs-meta|failed|/health not ready"; rc=1; }
        else
            echo "afs|afs-meta|stopped|-"; rc=1
        fi
    fi
    # node
    if _afs_should_use_systemd && systemctl list-unit-files 2>/dev/null | grep '^agentos-afs-node\.service' >/dev/null; then
        if systemctl is-active --quiet agentos-afs-node.service 2>/dev/null; then
            _afs_wait_http "http://127.0.0.1:${AFS_NODE_REST_PORT}/health" 1 \
                && echo "afs|afs-node|running|/health ok" \
                || { echo "afs|afs-node|failed|/health not ready"; rc=1; }
        else
            echo "afs|afs-node|stopped|-"; rc=1
        fi
    fi
    if _afs_ownerfs_mount_ok; then
        echo "afs|ownerfs-mount|running|$(findmnt -no FSTYPE --target "${AFS_OWNERFS_MOUNT}" 2>/dev/null || echo fuse) at ${AFS_OWNERFS_MOUNT}"
    elif systemctl is-active --quiet agentos-afs-node 2>/dev/null; then
        echo "afs|ownerfs-mount|failed|node active but ${AFS_OWNERFS_MOUNT} is not a FUSE mount (writes would land in tmpfs and be lost)"; rc=1
    else
        echo "afs|ownerfs-mount|stopped|node not running"
    fi
    # workspace API（enabled 时；路由 /healthz 已落地）。node 未跑时不出行（与
    # afs-meta/afs-node 行口径一致），enabled 且 node active 但探不活必须 failed。
    if [ "${AFS_WORKSPACE_API_ENABLED}" = "yes" ] && systemctl is-active --quiet agentos-afs-node 2>/dev/null; then
        ( _afs_resolve_tls_mode && _afs_wait_http "$(_afs_workspace_base_url)/healthz" 1 ) \
            && echo "afs|workspace-api|running|/healthz ok at ${AFS_WORKSPACE_API_LISTEN}" \
            || { echo "afs|workspace-api|failed|/healthz not ready at ${AFS_WORKSPACE_API_LISTEN}"; rc=1; }
    fi
    # quota watchdog（enabled 时；unit 未落盘不出行，与其他行口径一致）
    # 巡检不提供 HTTP，存活只能看 systemd 状态。
    if [ "${AFS_QUOTA_ENABLED}" = "yes" ] && systemctl list-unit-files 2>/dev/null | grep '^agentos-afs-quota-watchdog\.service' >/dev/null; then
        if systemctl is-active --quiet agentos-afs-quota-watchdog.service 2>/dev/null; then
            echo "afs|quota-watchdog|running|active (see events.jsonl for enforcement trail)"
        else
            echo "afs|quota-watchdog|stopped|-"; rc=1
        fi
    fi
    # 负载均衡状态提醒（迁移窗口遗留 → 新 workspace 单点热点）
    if _afs_is_meta_owner && grep -Eq '^ownerfs_mkdir_load_balance *= *("?)false("?)' "${AFS_ETC_DIR}/meta.toml" 2>/dev/null; then
        warning "meta.toml: ownerfs_mkdir_load_balance=false — new workspaces pile up on the entry node; set AFS_MKDIR_LOAD_BALANCE=true in afs.conf and re-run 'up' to restore"
    fi
    return ${rc}
}

_afs_fuse_mount() { echo "${AFS_OWNERFS_MOUNT}"; }

_afs_create_workspace() {
    local owner="$1"
    _AFS_CREATE_ACCESS_PATH="${AFS_EGRESS_ROOT}/${owner}"
    if [ "${AFS_CREATE_MODE}" = "fuse" ]; then
        local fuse_dir uid gid
        uid="${AFS_WORKSPACE_DEFAULT_UID:-$(id -u agentos)}" \
            || error "Cannot resolve agentos UID for FUSE workspace; set AFS_WORKSPACE_DEFAULT_UID"
        gid="${AFS_WORKSPACE_DEFAULT_GID:-$(id -g agentos)}" \
            || error "Cannot resolve agentos GID for FUSE workspace; set AFS_WORKSPACE_DEFAULT_GID"
        fuse_dir="$(_afs_fuse_mount)/${owner}"
        _afs_ownerfs_mount_ok \
            || error "OwnerFs FUSE not mounted at $(_afs_fuse_mount) (afs-node / fuse mount not ready?); refusing to create workspace '${owner}' on an unmounted tmpfs dir"
        if [ ! -d "${fuse_dir}" ]; then
            # FUSE uses the caller's identity for the whole tree. Only mkdir
            # needs permission to write the root-owned 0755 mount point.
            if [ "${AFS_WORKSPACE_INIT_ENABLED}" = "yes" ]; then
                setpriv --reuid="$uid" --regid="$gid" --clear-groups \
                    --inh-caps=+dac_override --ambient-caps=+dac_override \
                    -- /usr/bin/mkdir -m 0700 -- "$fuse_dir"
            else
                mkdir "${fuse_dir}" 2>/dev/null
            fi || error "FUSE mkdir failed for '${owner}' at ${fuse_dir} (EBUSY = same-name claim in progress; retry)"
        fi
        if [ "$(stat -c %u:%g "$fuse_dir")" != "$uid:$gid" ]; then
            chown "$uid:$gid" "$fuse_dir" || error "Cannot set owner of $fuse_dir to $uid:$gid"
        fi
        local i ready=0
        for i in $(seq 1 "${AFS_EGRESS_PUBLISH_WAIT}"); do
            if [ -L "${_AFS_CREATE_ACCESS_PATH%/}" ] && [ -e "${_AFS_CREATE_ACCESS_PATH%/}" ]; then
                ready=1
                break
            fi
            sleep 1
        done
        [ "${ready}" -eq 1 ] \
            || warning "egress name for '${owner}' not published after ${AFS_EGRESS_PUBLISH_WAIT}s (${_AFS_CREATE_ACCESS_PATH}); outlet mirror publishes asynchronously — write data to the FUSE path, not the egress path"
        _AFS_CREATE_NODE_OK="yes"
        # 两行输出: dst_dir + access_path（M-16: 全局变量在命令替换子 shell 里传不回父 shell）
        printf '%s\n%s\n' "${fuse_dir}" "${_AFS_CREATE_ACCESS_PATH%/}"
        return 0
    fi
    local api_url="$(_afs_workspace_base_url)/v1/workspaces" body resp
    body="{\"owner\":\"${owner}\"}"
    command -v curl >/dev/null 2>&1 \
        || error "AFS_CREATE_MODE=api requires curl (POST ${api_url})"
    resp=$(_afs_curl "${api_url}" -fsS --max-time 30 -H "Content-Type: application/json" -d "${body}" 2>&1) \
        || error "workspace API create failed for '${owner}' (POST ${api_url}): ${resp}"
    # 解析 access_path + node_id（python 解析最稳，脚本自身已依赖 python 推导角色）
    local access_path node_id
    access_path=$(printf '%s' "${resp}" | "${AFS_PYTHON_BIN}" -c 'import json,sys; print(json.load(sys.stdin)["access_path"])' 2>/dev/null) \
        || error "cannot parse access_path from workspace API response: ${resp}"
    node_id=$(printf '%s' "${resp}" | "${AFS_PYTHON_BIN}" -c 'import json,sys; print(json.load(sys.stdin).get("node_id",""))' 2>/dev/null || true)
    _AFS_CREATE_NODE_OK="yes"
    [ -n "${node_id}" ] && [ "${node_id}" != "${AFS_NODE_ID}" ] \
        && warning "workspace '${owner}' homed on ${node_id} (this node: ${AFS_NODE_ID}); access via egress path only"
    # dst_dir 只取已发布为 symlink 的 egress 名：写入会穿透到真实位置（本机数据
    # 目录或对端 NFS import）。未发布时返回空，交由调用方失败 —— 直接对它 mkdir
    # 会在 tmpfs 上建出真目录并遮蔽后续 symlink。
    local data_dir="" i
    for i in $(seq 1 "${AFS_EGRESS_PUBLISH_WAIT}"); do
        if [ -L "${access_path%/}" ] && [ -e "${access_path%/}" ]; then
            data_dir="${access_path%/}"
            break
        fi
        sleep 1
    done
    [ -n "${data_dir}" ] \
        || warning "egress name for '${owner}' not published after ${AFS_EGRESS_PUBLISH_WAIT}s (${access_path}); refusing to write there"
    printf '%s\n%s\n' "${data_dir}" "${access_path}"
    return 0
}

# ===== create-user 工作区供给钩子（agentos.sh create-user 调用）=====
afs_do_user_init() {
    local owner="" home_dir="" print_data_dir=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --home) home_dir="$2"; shift 2 ;;
            # 只把数据目录吐到 stdout（一行 AFS_DATA_DIR=<path>），供调用方在
            # FUSE 路径上落数据；不加此开关时行为完全不变。
            --print-data-dir) print_data_dir=1; shift ;;
            *) owner="$1"; shift ;;
        esac
    done
    [ -n "${owner}" ] || error "user-init requires <owner>"
    _afs_require_create_mode_ready
    _afs_resolve_node_id
    local dst_dir access_path _crt
    _crt=$(_afs_create_workspace "${owner}")
    dst_dir="${_crt%%$'\n'*}"
    access_path="${_crt##*$'\n'}"
    if [ -z "${dst_dir}" ]; then
        # egress 名在超时内仍未发布为 symlink。此时不能退化成写 egress 名 ——
        # 那会在 tmpfs 上建出真目录并遮蔽后续 symlink。
        error "egress name for '${owner}' not published within ${AFS_EGRESS_PUBLISH_WAIT}s (${access_path}); refusing to write into the egress tmpfs.
  排查：systemctl status agentos-afs-node；确认 outlet mirror 正常收敛（node.toml: outlet_mirror_interval_ms）。"
    fi
    [ -d "${dst_dir}" ] || error "workspace dir not ready after create: ${dst_dir}"
    if [ -n "${home_dir}" ]; then
        if [ "${AFS_CREATE_MODE}" = "api" ]; then
            [ "${home_dir%/}" = "${access_path%/}" ] || error "home_dir (${home_dir}) != access_path (${access_path}); AGENTOS_HOME_BASE/egress contract broken"
        else
            [ "${home_dir%/}" = "${access_path%/}" ] \
                || warning "home_dir (${home_dir}) != agreed egress path (${access_path}); verify AGENTOS_HOME_BASE manually (no API response to compare in fuse mode)"
        fi
    fi
    if [ "${AFS_CREATE_MODE}" = "fuse" ]; then
        chmod 0700 "${dst_dir}" \
            || warning "chmod 0700 failed on ${dst_dir}; directory may be readable by other local users"
    elif [ -d "${access_path}" ]; then
        chmod 0700 "${access_path}" \
            || warning "chmod 0700 failed on ${access_path}; directory may be readable by other local users"
    fi
    # egress 名字未就绪时不谎报 ready（fuse 模式名字由 mirror 异步发布）
    if [ "${AFS_CREATE_MODE}" = "fuse" ] && [ ! -e "${access_path%/}" ]; then
        success "Workspace created (owner=${owner}): data dir ${dst_dir}; egress name ${access_path} not published yet by outlet mirror"
    else
        success "Workspace ready via ${AFS_CREATE_MODE}: ${access_path} (owner=${owner}; data dir=${dst_dir})"
    fi
    if [ "${print_data_dir}" -eq 1 ]; then
        printf 'AFS_DATA_DIR=%s\n' "${dst_dir}"
        printf 'AFS_CREATE_MODE=%s\n' "${AFS_CREATE_MODE}"
    fi
}

# ===== user-exists（create-user 判存在性）=====
# 退出码：0 = 存在，1 = 不存在，2 = 判不出来（前置条件不满足/API 异常/挂载不可用）。
# 调用方主要按 stdout 的 AFS_WORKSPACE= 判定；2 用于区分"不确定"，避免与
# "不存在"混淆（error() 是 exit 1，故这里一律走 error_exit）。
afs_do_user_exists() {
    local owner="${1:-}"
    [ -n "${owner}" ] || error_exit 2 "user-exists requires <owner>"
    if ! _afs_create_mode_ready; then
        error_exit 2 "$_AFS_CREATE_MODE_READY_ERR"
    fi
    if [ "${AFS_CREATE_MODE}" = "api" ]; then
        # 归属对端的 root 不在本机 FUSE 里，须问 meta。
        local api_url="$(_afs_workspace_base_url)/v1/workspaces/${owner}" code body
        command -v curl >/dev/null 2>&1 \
            || error "AFS_CREATE_MODE=api requires curl (GET ${api_url})"
        body=$(_afs_curl "${api_url}" -sS -w '\n%{http_code}' --max-time 10 2>/dev/null) || body=$'\n000'
        code="${body##*$'\n'}"
        case "${code}" in
            200)
                printf 'AFS_WORKSPACE=present\n'
                # 附带 access_path，供调用方在破坏性操作（--force 删除）之前
                # 校验 home_dir == access_path 契约。
                printf 'AFS_ACCESS_PATH=%s\n' \
                    "$(printf '%s' "${body%$'\n'*}" \
                        | sed -n 's/.*"access_path" *: *"\([^"]*\)".*/\1/p')"
                return 0
                ;;
            404)
                printf 'AFS_WORKSPACE=absent\n'
                _AFS_ERROR_EMITTED="yes"
                return 1
                ;;
            *)
                # 不猜：当成"不存在"会重复创建或覆盖既有 workspace。
                error_exit 2 "workspace API lookup failed for '${owner}' (GET ${api_url} -> HTTP ${code}); refusing to guess whether it exists (is agentos-afs-node running?)"
                ;;
        esac
    fi
    _afs_ownerfs_mount_ok \
        || error_exit 2 "OwnerFs FUSE not mounted at $(_afs_fuse_mount); cannot determine whether workspace '${owner}' exists (run 'up' first)"
    if [ -d "$(_afs_fuse_mount)/${owner}" ]; then
        printf 'AFS_WORKSPACE=present\n'
        # 与 api 分支对齐：fuse 模式下 egress 名同样是按固定规则得到的，
        # 供调用方在 --force 删除前校验 home_dir 契约。
        printf 'AFS_ACCESS_PATH=%s\n' "${AFS_EGRESS_ROOT%/}/${owner}"
        return 0
    fi
    printf 'AFS_WORKSPACE=absent\n'
    # "不存在"是正常语义，压掉 ERR trap 以免调用方看到假故障堆栈。
    _AFS_ERROR_EMITTED="yes"
    return 1
}

# ===== user-delete（create-user --force 用）=====
afs_do_user_delete() {
    local owner="${1:-}"
    [ -n "${owner}" ] || error "user-delete requires <owner>"
    _afs_require_create_mode_ready
    if [ "${AFS_CREATE_MODE}" = "fuse" ]; then
        local fuse_dir
        fuse_dir="$(_afs_fuse_mount)/${owner}"
        _afs_ownerfs_mount_ok \
            || error "OwnerFs FUSE not mounted at $(_afs_fuse_mount); refusing to delete '${owner}' on an unmounted tmpfs dir"
        [ -d "${fuse_dir}" ] || error "workspace '${owner}' not found under FUSE mount ($(_afs_fuse_mount))"
        # 非空目录: 先经 FUSE 清空内容再 rmdir（workspace API 递归删除落地前的
        # 全 FUSE 删除路径；顶层 rmdir 触发完整 catalog 删除链）
        if [ -n "$(ls -1A "${fuse_dir}" 2>/dev/null)" ]; then
            warning "purging contents of '${owner}' via FUSE (physical delete, no trash)"
            rm -rf "${fuse_dir}"/* "${fuse_dir}"/.[!.]* "${fuse_dir}"/..?* 2>/dev/null
        fi
        rmdir "${fuse_dir}" 2>/dev/null \
            || error "FUSE rmdir failed for '${owner}' (residual entries? check ${fuse_dir})"
        success "workspace removed via FUSE rmdir (full delete chain incl. catalog)"
        return 0
    fi
    # ---- api 模式: DELETE /v1/workspaces/<owner>?force=true ----
    # force=true: 非空 workspace 一并删除（数据入 .ownerfs-trash）；不带 force 只删
    # 空 workspace，非空返回错误。create-user --force 语义对应 force=true。
    local api_url="$(_afs_workspace_base_url)/v1/workspaces/${owner}?force=true" resp
    command -v curl >/dev/null 2>&1 \
        || error "AFS_CREATE_MODE=api requires curl (DELETE ${api_url})"
    resp=$(_afs_curl "${api_url}" -fsS --max-time 60 -X DELETE 2>&1) \
        || error "workspace API delete failed for '${owner}' (DELETE ${api_url}): ${resp}"
    success "workspace removed via API (data archived to .ownerfs-trash): ${resp}"
    return 0
}

# ===== 参数解析 =====
parse_args() {
    local i=0 args=("$@")
    while [ $i -lt ${#args[@]} ]; do
        case "${args[$i]}" in
            install|up|down|restart|uninstall|status|clean|user-init|user-delete|user-exists)
                CMD="${args[$i]}"; i=$((i+1)) ;;
            --ip) BIND_IP="${args[$((i+1))]}"; export BIND_IP; i=$((i+2)) ;;
            --home)
                if [ $((i+1)) -ge ${#args[@]} ]; then
                    error "--home requires a value"
                fi
                EXTRA_ARGS+=("--home" "${args[$((i+1))]}"); i=$((i+2)) ;;
            -h|--help) print_help ;;
            *) EXTRA_ARGS+=("${args[$i]}"); i=$((i+1)) ;;
        esac
    done
    [ -n "${CMD}" ] || error "Command required: install/up/down/restart/uninstall/status/clean/user-init/user-exists/user-delete"
    info "CMD=${CMD}${BIND_IP:+ BIND_IP=${BIND_IP}}"
}

print_help() {
    # 引号定界 heredoc：帮助文本含反引号（`afs|<svc>|...` 等），不得做命令替换
    cat <<'EOF'
Usage: ./afs_deploy.sh <COMMAND> [OPTIONS]

AFS (OwnerFs) workspace storage deployment (replaces workspace-storage autofs+NFS).
Contract: agent-dx issue #91. Plan: afs-deploy-adaptation-plan.md.

Commands:
  install    render config (meta/node toml) + TLS + units + NFS export (no start)
  up         start meta (master) + node, local readiness gates (meta/node /health)
  down       stop node + meta (ExecStop drains mounts)
  restart    down + up
  uninstall  remove units/export; KEEP data/tls/binaries
  status     `afs|<svc>|<state>|<detail>` lines for agentos.sh status
  clean      purge data/workspace/tls/token (logs/config/binaries kept; interactive confirm; AFS_FORCE=yes skips)
  user-init <owner> [--home <dir>] [--print-data-dir]
             create-user hook: create the workspace through AFS_CREATE_MODE.
             api mode POSTs /v1/workspaces (synchronous egress + node_id check);
             fuse mode mkdirs via the ownerfs mount. Either way chmod 0700 the
             data dir, and in api mode verify home_dir == access_path.
             --print-data-dir: emit machine-readable lines on stdout —
             `AFS_DATA_DIR=<dir>` and `AFS_CREATE_MODE=<api|fuse>` — so the
             caller writes data to the data path rather than to a
             not-yet-published egress name, and reports the mode actually used.
  user-exists <owner>
             create-user probe (read-only): exit 0 = workspace present, 1 = absent;
             stdout AFS_WORKSPACE=present|absent, plus AFS_ACCESS_PATH=<path> in
             api mode. api mode asks Meta (cluster-wide), so a root homed on a
             peer is still reported present; fuse mode judges the local FUSE dir
             and therefore cannot see peer-owned roots.
  user-delete <owner>
             create-user --force hook: delete through AFS_CREATE_MODE.
             api mode DELETE /v1/workspaces (data archived to .ownerfs-trash);
             fuse mode purges contents then rmdir (full delete chain incl. catalog).

Options:
  --ip IP    bind IP for multi-NIC hosts (BIND_IP)
  -h         this help

Notes:
  - AFS binaries/templates come from the --with-afs release package (install it first);
    runtime certificates are prepared by the enterprise deployment flow
  - ExecStart runs afs-meta/afs-node directly by default; AFS_USE_ADXCTL=yes switches
    the node unit to `adxctl -c deployment-afs.yaml run` (systemd wraps adxctl either way)
  - AFS_QUOTA_ENABLED=yes deploys agentos-afs-quota-watchdog (data-pool-root scan +
    threshold judgment + termination of live environments mounting over-limit
    workspaces via the ADX workspace-quota governance contract: reason-carrying
    DELETE + host-path denylist + host_path lookup;
    per-owner limits via `quota_watchdog.py set-limit`)
  - The egress root is AFS_EGRESS_ROOT in afs.conf (/home/agentos/users). It is NOT
    cross-checked against AGENTOS_HOME_BASE or the ADX defaults; keep all three equal
EOF
    exit 0
}

main() {
    parse_args "$@"
    _afs_load_config
    if [[ "${CMD}" == user-* && "${AFS_CREATE_MODE}" == api ]]; then
        _afs_resolve_tls_mode
    fi
    case "${CMD}" in
        install)   afs_do_install ;;
        up)        afs_do_up ;;
        down)      afs_do_down ;;
        restart)   afs_do_restart ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} ;;
        uninstall) afs_do_uninstall ;;
        status)    afs_do_status ;;
        clean)     afs_do_clean ;;
        user-init) afs_do_user_init "${EXTRA_ARGS[@]}" ;;
        user-exists) afs_do_user_exists "${EXTRA_ARGS[@]}" ;;
        user-delete) afs_do_user_delete "${EXTRA_ARGS[@]}" ;;
        *) error "Unknown command: ${CMD}" ;;
    esac
}

# 仅直接执行时进入 main；被 source 时只加载函数（供测试/外部复用渲染与迁移逻辑）
if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
    main "$@"
fi
