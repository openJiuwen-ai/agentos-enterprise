#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# AFS (OwnerFs) workspace 存储模块 — 薄适配层（对齐 moosefs/module.sh 模式）
AFS_DEPLOY_DIR="${SCRIPT_DIR}/afs"

# 内部工具：调用 afs_deploy.sh
_afs_run() {
    local afs_script="${AFS_DEPLOY_DIR}/afs_deploy.sh"
    if [ ! -f "${afs_script}" ]; then
        error "afs deploy script not found: ${afs_script}"
    fi
    bash "${afs_script}" "$@"
}

afs_up() {
    _afs_run up "$@"
}

afs_down() {
    _afs_run down "$@"
}

afs_restart_preflight() {
    _afs_run restart --preflight "$@"
}

# ADX 包根（--with-afs 构建产物）。解析优先级与 afs_deploy.sh 的 _afs_template_dir 一致，
# 保证二进制与配置模板来自同一个 release：
#   ADX_PACKAGE_DIR 环境 > /opt/adx/config/deployment.env 落盘值 > /opt/adx/current
# 注意：afs_deploy.sh 是独立子进程，ADX_PACKAGE_DIR 未必传进来，所以必须读 deployment.env。
_afs_adx_package_root() {
    local pkg="${ADX_PACKAGE_DIR:-}" envf
    envf="${ADX_CONFIG_DIR:-/opt/adx/config}/deployment.env"
    if [ -z "${pkg}" ] && [ -f "${envf}" ]; then
        pkg=$(sed -n 's/^ADX_PACKAGE_DIR="\(.*\)"$/\1/p' "${envf}" | tail -1)
    fi
    printf '%s\n' "${pkg:-/opt/adx/current}"
}

# 定位实际包根：ADX_PACKAGE_DIR 可能直接指向 releases/<commit>，也可能指到上一层级 /opt/adx。
# 优先返回 bin/afs-* 齐全的层级；否则退回含 manifest.json 的层级（便于用 with_afs 给出准确报错）；
# 两者都没有时原样返回，让调用方的错误信息能打印出探测过的路径。
_afs_resolve_package_dir() {
    local pkg="$1" cand
    for cand in "${pkg}" "${pkg}/current"; do
        if [ -x "${cand}/bin/afs-meta" ] && [ -x "${cand}/bin/afs-node" ]; then
            printf '%s\n' "${cand}"
            return 0
        fi
    done
    for cand in "${pkg}" "${pkg}/current"; do
        [ -f "${cand}/manifest.json" ] && { printf '%s\n' "${cand}"; return 0; }
    done
    printf '%s\n' "${pkg}"
}

# manifest.json 的 with_afs —— "这个 release 到底有没有打 AFS"的权威标记。
# 输出: true | false | absent（字段缺失）| invalid（读不了/不是合法 JSON）
# 用 python3 而非 sed：manifest 是打包脚本 json.dumps 的产物，但字段顺序/缩进不该成为解析前提。
_afs_package_with_afs() {
    python3 - "$1" <<'PY' 2>/dev/null || echo invalid
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        manifest = json.load(handle)
except Exception:
    print("invalid")
    sys.exit(0)
print({True: "true", False: "false"}.get(manifest.get("with_afs"), "absent"))
PY
}

# 生效的 AFS_ROOT：环境变量 > afs.conf > 默认。必须与 afs_deploy.sh 的
# _afs_load_config 一致——它 source afs.conf，本模块若只看环境变量，改了 conf 里的
# AFS_ROOT 就会把二进制装到旧路径，而 afs_deploy.sh 在 ${AFS_ROOT}/bin 找不到二进制
# 后报"先装 --with-afs 包"，方向完全错。
# 用子 shell source：afs.conf 是普通赋值（非 export），不能污染调用方环境。
_afs_effective_root() {
    if [ -n "${AFS_ROOT:-}" ]; then
        printf '%s\n' "${AFS_ROOT}"
        return 0
    fi
    local conf="${AFS_DEPLOY_DIR}/afs.conf" v=""
    if [ -f "${conf}" ]; then
        v=$( set +u +e; . "${conf}" >/dev/null 2>&1; printf '%s' "${AFS_ROOT:-}" )
    fi
    printf '%s\n' "${v:-/opt/agentos/afs}"
}

# 读 afs.conf 里的单个键（不 source，避免污染调用方环境；afs.conf 是普通赋值）
_afs_conf_value() {
    local key="$1" conf="${AFS_DEPLOY_DIR}/afs.conf"
    [ -f "${conf}" ] || return 0
    sed -n "s/^${key}=\"\{0,1\}\([^\"]*\)\"\{0,1\}[[:space:]]*$/\1/p" "${conf}" | tail -1
}

# 原子替换二进制：先写同目录临时文件再 rename。直接 install 会以 O_TRUNC 打开目标，
# 若此刻 systemd 正好重启服务，可能 exec 到写了一半的文件。
_afs_install_binary() {
    local src="$1" dst="$2" tmp="${2}.new.$$"
    if ! install -m 755 "${src}" "${tmp}" 2>/dev/null || ! mv -f -- "${tmp}" "${dst}" 2>/dev/null; then
        rm -f -- "${tmp}" 2>/dev/null || true
        error "failed to install AFS binary: ${src} → ${dst} (check permissions/disk space)"
    fi
}

afs_install() {
    # agent-runtime install 已解包 ADX release；此时再校验 internal 证书，
    # 才能从随包 sandboxd.toml 取得网桥 IP，并在 AFS 写入任何安装产物前拿到 material.env。
    _prepare_node_config
    _prepare_security_certs

    # 二进制分发: --with-afs release 包 ${root}/bin/{afs-meta,afs-node} → ${AFS_ROOT}/bin
    local dst_bin; dst_bin="$(_afs_effective_root)/bin"
    local pkg root with_afs b src_ok=no have_target=no
    pkg="$(_afs_adx_package_root)"
    root="$(_afs_resolve_package_dir "${pkg}")"
    install -d -m 755 "${dst_bin}"

    [ -x "${dst_bin}/afs-meta" ] && [ -x "${dst_bin}/afs-node" ] && have_target=yes
    if [ -f "${root}/manifest.json" ]; then
        with_afs="$(_afs_package_with_afs "${root}/manifest.json")"
    else
        with_afs="nomanifest"
    fi
    # 源可用 = manifest 明确声明 with_afs=true **且** 二进制齐全。
    # 只看文件存在是不够的：with_afs=false 的包也可能残留 bin/afs-*（打包未清理），
    # 用它覆盖等于把"A 包"降级成未验证的残留产物。
    if [ "${with_afs}" = "true" ] && [ -x "${root}/bin/afs-meta" ] && [ -x "${root}/bin/afs-node" ]; then
        src_ok=yes
    fi

    # 目标缺二进制 = 首次安装：源必须齐全且 manifest 明确声明 with_afs=true，否则四类硬失败。
    # 目标已就位 = 重跑/升级：源不可用时保留现状（离线、回滚、包本身没打 AFS），不误杀。
    if [ "${have_target}" = "no" ]; then
        case "${with_afs}" in
            nomanifest)
                error "ADX release manifest not found: ${root}/manifest.json (ADX_PACKAGE_DIR=${pkg})
  install the ADX release first (agent-runtime module), then rerun 'install'"
                ;;
            true)
                [ "${src_ok}" = "yes" ] || error "AFS binaries missing from ${root}/bin although manifest declares with_afs=true
  the release package is incomplete — reinstall it (expect ${root}/bin/{afs-meta,afs-node})"
                ;;
            absent|invalid)
                error "cannot confirm AFS support in ${root}/manifest.json (with_afs=${with_afs})
  the release may be damaged or not an adx-release package — reinstall it"
                ;;
            *)
                error "ADX release at ${root} was built without AFS (manifest with_afs=${with_afs})
  reinstall a release built with ADX_WITH_AFS=1 (CI default), then rerun 'install'"
                ;;
        esac
    elif [ "${src_ok}" = "no" ]; then
        case "${with_afs}" in
            true) error "manifest declares with_afs=true but ${root}/bin/{afs-meta,afs-node} is missing
  the release package is incomplete — reinstall it" ;;
            nomanifest) info "no ADX release manifest at ${root}; keeping existing AFS binaries at ${dst_bin} (offline re-run)" ;;
            absent|invalid) warning "cannot confirm AFS support in ${root}/manifest.json (with_afs=${with_afs}); keeping existing binaries at ${dst_bin}" ;;
            *) warning "release at ${root} was built without AFS (with_afs=${with_afs}); keeping existing binaries at ${dst_bin} — install a --with-afs release to upgrade" ;;
        esac
    fi

    # 升级：内容不同才覆盖。旧实现只要目标有可执行文件就整段跳过，换新 release 包重装
    # 仍是旧二进制（TLS 脚本早用 cmp 处理，二进制漏了）。
    if [ "${src_ok}" = "yes" ]; then
        for b in afs-meta afs-node; do
            if [ -x "${dst_bin}/${b}" ] && cmp -s "${root}/bin/${b}" "${dst_bin}/${b}"; then
                continue
            fi
            if [ -f "${dst_bin}/${b}" ]; then
                _afs_install_binary "${root}/bin/${b}" "${dst_bin}/${b}"
                info "AFS binary updated: ${dst_bin}/${b} (from ${root}/bin/${b})"
            else
                _afs_install_binary "${root}/bin/${b}" "${dst_bin}/${b}"
                info "AFS binary installed: ${dst_bin}/${b} (from ${root}/bin/${b})"
            fi
        done
    fi

    _afs_run install "$@"
}

afs_uninstall() {
    _afs_run uninstall "$@"
}

afs_status() {
    _afs_run status "$@"
}

# migrate 钩子（显式 no-op）：AFS 后端不再做数据搬迁。
afs-migrate() {
    # 不依赖 agentos.sh 的 info()：本文件也可能被单独 source 做测试。
    # 输出走 stderr，避免污染调用方的 stdout 契约。
    printf '%s\n' "AFS backend: no workspace data migration is performed (adoption happens on afs-node startup)" >&2
    printf '%s\n' "  -> existing directories are adopted in place (zero-copy, inode preserved)" >&2
    printf '%s\n' "  -> ensure they share the OwnerFs storage root and stop the autofs map first" >&2
    return 0
}
