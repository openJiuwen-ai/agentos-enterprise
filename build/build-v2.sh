#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
set -e

# AgentOS b050 交付产物打包脚本。详细说明（产物清单/archive 结构/路径规则/重构要点/依赖）见 README-v2.zh.md。
# daily/release 共用 OBS archive.tar.gz 获取 jiuwenswarm/agent-gateway/agent-dx/agent-protocol，client 包不区分架构（含全平台 jiuwenswarm_tui），server 包按 ${ARCH} 打。
# Conch 代码/脚本随 server 包保留；Conch 运行时产物（conch/stratovirt/virtiofsd/erofs-utils RPM、根级 oe2203*/erofs.ko）不进入 server 包。
# EROFS 作为独立产物打入 server 包的 erofs/<variant>/erofs.ko；默认从 Agent-DX OBS erofs.tar.gz 获取。

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BUILD_DIR="${PROJECT_ROOT}/build/dist"
DOWNLOAD_DIR="${BUILD_DIR}/downloads"
DEPLOY_DIR="${PROJECT_ROOT}/deploy"

# build parameters（命令行必填，见 usage；parse_args 校验非空与取值）
BUILD_TYPE=""
BUILD_TARGET=""
# 目标产物架构；可用 ARCH=aarch64 覆盖（非交叉编译，仅下载对应 arch 预编译 wheel 打包）
ARCH="${ARCH:-$(uname -m)}"
# ./ build parameters

JIUWENSWARM_BASE=""             # jiuwenswarm archive 下载基址（configure_* 设置）
JIUWENSWARM_ARCHIVE_ROOT=""     # jiuwenswarm archive.tar.gz 解压根目录（pack 取 wheel）
JIUWENSWARM_DEPLOY_DIR=""       # selected application deployment scripts from the Swarm archive

SELECTED_CORE_WHEEL=""
A4P_WHEELHOUSE=""

AGENT_DX_BASE=""                # agent-dx archive 下载基址（configure_* 设置）
AGENT_DX_ARCHIVE_ROOT=""        # agent-dx archive.tar.gz 解压根目录（pack 取 ${ARCH}/adx-release.tar.gz）

AGENT_GATEWAY_BASE=""           # agent-protocol archive 下载基址（configure_* 设置）
AGENT_GATEWAY_ARCHIVE_ROOT=""    # agent-protocol archive.tar.gz 解压根目录（pack 取 wheel）
AGENT_GATEWAY_WHL_ARCHIVE_ROOT="" # 拆仓 agent-gateway（独立 Gateway 包）archive.tar.gz 解压根目录（pack 取 wheel）

CONCH_BASE=""                   # conch archive 下载基址（configure_* 设置）
CONCH_ARCHIVE_ROOT=""           # conch archive.tar.gz 解压根目录（pack 取 rpm，沙箱模块）

ETCD_ARCHIVE_ROOT=""            # 固定版本 etcd 下载目录（含目标架构压缩包及来源信息）
ETCD_ARCHIVE=""

CREDENTIAL_ROUTER_BASE=""       # credential_router archive 下载基址（configure_* 设置）
CREDENTIAL_ROUTER_ARCHIVE_ROOT=""  # credential_router archive.tar.gz 解压根目录（pack 取 credential-router*.tar.gz，平台相关）

ETCD_ARCHIVE_ROOT=""            # 固定版本 etcd 下载目录（含目标架构压缩包及来源信息）
ETCD_ARCHIVE=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Options:
  --build-type=TYPE      daily or release (必填)
  --build-target=TARGET  交付产品线分支 (必填)
  -h, --help             Show this help

Environment:
  A4P_BUILD_PYTHON       Python 3.11+ executable for A4P packaging (default: python3.11)
  OPENJIUWEN_VERSION     Core wheel version directory to download (required, e.g. 26.3.0.50)
  AGENT_CORE_BASE_URL    Core wheel download base (default: AgentOS OBS dependencies/agent-core)
  AGENT_GATEWAY_PKG_BASE_URL  拆仓 agent-gateway wheel 的 OBS archive 下载基址
                         （default: AgentOS OBS agent-gateway/package/<build_type>/<build_target>/last_successful_build）

Examples:
  $(basename "$0") --build-type=daily --build-target=agentos_b050
  $(basename "$0") --build-type=release --build-target=agentos_b050

详见 README-v2.zh.md（archive 结构/路径规则/构建流程）。
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --build-type=*)
        BUILD_TYPE="${1#*=}"
        shift
        ;;
      --build-target=*)
        BUILD_TARGET="${1#*=}"
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "error: unknown argument: $1" >&2
        echo "  (hint: use --key=value form, e.g. --build-type=release)" >&2
        usage >&2
        exit 1
        ;;
    esac
  done

  if [[ -z "${BUILD_TYPE}" ]]; then
    echo "error: --build-type is required (daily or release)" >&2
    exit 1
  fi
  if [[ "${BUILD_TYPE}" != "daily" && "${BUILD_TYPE}" != "release" ]]; then
    echo "error: BUILD_TYPE must be daily or release, got: ${BUILD_TYPE}" >&2
    exit 1
  fi

  if [[ -z "${BUILD_TARGET}" ]]; then
    echo "error: --build-target is required" >&2
    exit 1
  fi
}

configure_daily() {
  JIUWENSWARM_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/jiuwenswarm/package/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"
  AGENT_DX_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-dx/artifacts/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"
  AGENT_GATEWAY_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-protocol/package/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"
  CONCH_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/conch/package/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"
  CREDENTIAL_ROUTER_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/credential_router/package/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"

}

configure_release() {
  JIUWENSWARM_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/jiuwenswarm/package/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"
  AGENT_DX_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-dx/artifacts/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"
  AGENT_GATEWAY_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-protocol/package/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"
  CONCH_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/conch/package/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"
  CREDENTIAL_ROUTER_BASE="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/credential_router/package/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build"

}

configure_build() {
  case "${BUILD_TYPE}" in
    daily)
      configure_daily
      ;;
    release)
      configure_release
      ;;
  esac
}

download_file() {
  local url="$1"
  local dest="$2"
  local name attempt max_attempts=5
  name="$(basename "${dest}")"

  if [[ -f "${dest}" ]]; then
    echo "  skip (exists): ${name}"
    return 0
  fi

  echo "  download: ${name}"
  echo "    url: ${url}"

  local tmp="${dest}.part"

  for ((attempt = 1; attempt <= max_attempts; attempt++)); do
    if command -v curl >/dev/null 2>&1; then
      if curl -fsSL --no-progress-meter \
        -C - \
        --connect-timeout 30 \
        --max-time 0 \
        -o "${tmp}" "${url}"; then
        break
      fi
    elif command -v wget >/dev/null 2>&1; then
      if wget -c --tries=1 --timeout=30 -O "${tmp}" "${url}"; then
        break
      fi
    else
      echo "error: curl or wget is required" >&2
      return 1
    fi

    if (( attempt < max_attempts )); then
      echo "  retry (${attempt}/${max_attempts}): ${name}" >&2
      sleep $((attempt * 3))
    else
      rm -f "${tmp}"
      echo "error: failed to download ${name}" >&2
      echo "  url: ${url}" >&2
      return 1
    fi
  done

  if [[ ! -s "${tmp}" ]]; then
    rm -f "${tmp}"
    echo "error: downloaded file is empty: ${name}" >&2
    echo "  url: ${url}" >&2
    return 1
  fi

  mv "${tmp}" "${dest}"
}

build_jiuwenswarm() {
  echo "==> build_jiuwenswarm (${BUILD_TYPE})"

  # 下载 archive.tar.gz 到带时间戳的临时目录解压，避免同名覆盖
  local timestamp tmp_dir archive_url
  timestamp="$(date +%Y%m%d%H%M%S)"
  tmp_dir="${BUILD_DIR}/tmp_jiuwenswarm_${timestamp}"
  archive_url="${JIUWENSWARM_BASE}/archive.tar.gz"

  mkdir -p "${tmp_dir}"
  download_file "${archive_url}" "${tmp_dir}/archive.tar.gz"

  tar --atime-preserve -xzf "${tmp_dir}/archive.tar.gz" -C "${tmp_dir}"
  rm -f "${tmp_dir}/archive.tar.gz"

  # archive.tar.gz 可能含 archive/ 顶层目录，也可能直接是平台目录
  JIUWENSWARM_ARCHIVE_ROOT="${tmp_dir}"
  if [[ -d "${tmp_dir}/archive" ]]; then
    JIUWENSWARM_ARCHIVE_ROOT="${tmp_dir}/archive"
  fi
  if [[ ! -f "${JIUWENSWARM_ARCHIVE_ROOT}/deploy.tar.gz" ]]; then
    echo "error: Swarm archive is missing deploy.tar.gz" >&2
    return 1
  fi
  JIUWENSWARM_DEPLOY_DIR="${tmp_dir}/swarm-deploy"
  mkdir -p "${JIUWENSWARM_DEPLOY_DIR}"
  tar --atime-preserve -xzf "${JIUWENSWARM_ARCHIVE_ROOT}/deploy.tar.gz" -C "${JIUWENSWARM_DEPLOY_DIR}"
  # Prefer the renamed entrypoint while accepting previously released layouts.
  if [[ -f "${JIUWENSWARM_DEPLOY_DIR}/deploy/adx/gateway_handler.sh" ]] \
      && { grep -q -- 'agentos_handler.sh' "${JIUWENSWARM_DEPLOY_DIR}/deploy/adx/deploy.sh" \
          || grep -q -- '--require-adx-router' "${JIUWENSWARM_DEPLOY_DIR}/deploy/adx/gateway_handler.sh"; }; then
    JIUWENSWARM_DEPLOY_DIR="${JIUWENSWARM_DEPLOY_DIR}/deploy/adx"
  else
    JIUWENSWARM_DEPLOY_DIR="${JIUWENSWARM_DEPLOY_DIR}/deploy/yuanrong"
  fi
  [[ -f "${JIUWENSWARM_DEPLOY_DIR}/deploy.sh" && -f "${JIUWENSWARM_DEPLOY_DIR}/gateway_handler.sh" && -f "${JIUWENSWARM_DEPLOY_DIR}/web_handler.sh" ]] \
    && { grep -q -- 'agentos_handler.sh' "${JIUWENSWARM_DEPLOY_DIR}/deploy.sh" \
        || grep -q -- '--require-adx-router' "${JIUWENSWARM_DEPLOY_DIR}/gateway_handler.sh"; } || {
    echo "error: Swarm deploy artifact does not provide ADX-capable deploy/yuanrong or deploy/adx" >&2
    return 1
  }

}

build_etcd() {
  case "${ARCH}" in
    amd64) ARCH=x86_64 ;;
    arm64) ARCH=aarch64 ;;
    x86_64|aarch64) ;;
    *) echo "error: unsupported architecture: ${ARCH}" >&2; return 1 ;;
  esac
  echo "==> build_etcd (${ARCH})"
  ETCD_ARCHIVE_ROOT="${DOWNLOAD_DIR}/etcd/${ARCH}"
  ETCD_ARCHIVE="${ETCD_ARCHIVE_ROOT}/etcd-linux-${ARCH}.tar.gz"
  mkdir -p "${ETCD_ARCHIVE_ROOT}"
  local url
  url=$(python3 - "${DEPLOY_DIR}/etcd/artifacts.json" "${ARCH}" "${ETCD_ARCHIVE_ROOT}/etcd-buildinfo.json" <<'PY'
import json
import sys
from pathlib import Path

registry = json.loads(Path(sys.argv[1]).read_text())
record = registry["artifacts"][sys.argv[2]]
Path(sys.argv[3]).write_text(json.dumps({"version": registry["version"], "arch": sys.argv[2], **record}, indent=2) + "\n")
print(record["url"])
PY
  ) || return 1
  download_file "${url}" "${ETCD_ARCHIVE}" || return 1
  python3 "${DEPLOY_DIR}/etcd/install.py" --verify-only --arch "${ARCH}" --archive "${ETCD_ARCHIVE}"
}

build_agent_dx() {
  echo "==> build_agent_dx (${BUILD_TYPE})"

  # 下载 archive.tar.gz 到带时间戳的临时目录解压（与 build_jiuwenswarm 同模式）
  # agent-dx 产物为整包 tar.gz：archive/<arch>/adx-release.tar.gz（平台相关，按 ${ARCH} 取）+ archive/agent-dx_buildinfo
  local timestamp tmp_dir archive_url
  timestamp="$(date +%Y%m%d%H%M%S)"
  tmp_dir="${BUILD_DIR}/tmp_agent_dx_${timestamp}"
  archive_url="${AGENT_DX_BASE}/archive.tar.gz"

  mkdir -p "${tmp_dir}"
  download_file "${archive_url}" "${tmp_dir}/archive.tar.gz"

  tar --atime-preserve -xzf "${tmp_dir}/archive.tar.gz" -C "${tmp_dir}"
  rm -f "${tmp_dir}/archive.tar.gz"

  # archive.tar.gz 含 archive/ 顶层目录
  AGENT_DX_ARCHIVE_ROOT="${tmp_dir}"
  if [[ -d "${tmp_dir}/archive" ]]; then
    AGENT_DX_ARCHIVE_ROOT="${tmp_dir}/archive"
  fi

  # 校验平台目录存在（按 ${ARCH} 取平台相关 adx-release.tar.gz）
  if [[ ! -d "${AGENT_DX_ARCHIVE_ROOT}/${ARCH}" ]]; then
    echo "error: ${ARCH} directory not found in ${AGENT_DX_ARCHIVE_ROOT}" >&2
    return 1
  fi
  if [[ ! -f "${AGENT_DX_ARCHIVE_ROOT}/${ARCH}/adx-release.tar.gz" ]]; then
    echo "error: adx-release.tar.gz not found in ${AGENT_DX_ARCHIVE_ROOT}/${ARCH}" >&2
    return 1
  fi
}

build_agent_gateway() {
  echo "==> build_agent_gateway (${BUILD_TYPE})"

  # 下载 archive.tar.gz 到带时间戳的临时目录解压（与 build_agent_dx/build_jiuwenswarm 同模式）
  local timestamp tmp_dir archive_url
  timestamp="$(date +%Y%m%d%H%M%S)"
  tmp_dir="${BUILD_DIR}/tmp_agent_gateway_${timestamp}"
  archive_url="${AGENT_GATEWAY_BASE}/archive.tar.gz"

  mkdir -p "${tmp_dir}"
  download_file "${archive_url}" "${tmp_dir}/archive.tar.gz"

  tar --atime-preserve -xzf "${tmp_dir}/archive.tar.gz" -C "${tmp_dir}"
  rm -f "${tmp_dir}/archive.tar.gz"

  # archive.tar.gz 含 archive/ 顶层目录
  AGENT_GATEWAY_ARCHIVE_ROOT="${tmp_dir}"
  if [[ -d "${tmp_dir}/archive" ]]; then
    AGENT_GATEWAY_ARCHIVE_ROOT="${tmp_dir}/archive"
  fi
}

build_agent_gateway_whl() {
  echo "==> build_agent_gateway_whl (${BUILD_TYPE})"

  # 拆仓后的独立 agent-gateway 包（swarm whl 的 jiuwenswarm-gateway 入口转发
  # agent_gateway.app_gateway:main）。与 build_agent_gateway 取的 agent-protocol/a2x_registry
  # 是两个不同组件；本函数取 gateway 本体 wheel。OBS 路径与各 sibling 组件同构，
  # 流水线路径不一致时用 AGENT_GATEWAY_PKG_BASE_URL 覆盖（同 AGENT_CORE_BASE_URL 先例）。
  local timestamp tmp_dir archive_url base
  timestamp="$(date +%Y%m%d%H%M%S)"
  tmp_dir="${BUILD_DIR}/tmp_agent_gateway_whl_${timestamp}"
  base="${AGENT_GATEWAY_PKG_BASE_URL:-https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-gateway/package/${BUILD_TYPE}/${BUILD_TARGET}/last_successful_build}"
  archive_url="${base}/archive.tar.gz"

  mkdir -p "${tmp_dir}"
  download_file "${archive_url}" "${tmp_dir}/archive.tar.gz"

  tar --atime-preserve -xzf "${tmp_dir}/archive.tar.gz" -C "${tmp_dir}"
  rm -f "${tmp_dir}/archive.tar.gz"

  # archive.tar.gz 含 archive/ 顶层目录
  AGENT_GATEWAY_WHL_ARCHIVE_ROOT="${tmp_dir}"
  if [[ -d "${tmp_dir}/archive" ]]; then
    AGENT_GATEWAY_WHL_ARCHIVE_ROOT="${tmp_dir}/archive"
  fi

  # 校验 wheel 存在（平台无关，位于 archive 根目录；与 a2x_registry 同布局约定）
  local -a gateway_wheels=("${AGENT_GATEWAY_WHL_ARCHIVE_ROOT}"/agent_gateway-*-py3-none-any.whl)
  if [[ "${#gateway_wheels[@]}" -ne 1 || ! -f "${gateway_wheels[0]}" ]]; then
    echo "error: expected exactly one agent_gateway wheel in ${AGENT_GATEWAY_WHL_ARCHIVE_ROOT}" >&2
    return 1
  fi
}

build_conch() {
  echo "==> build_conch (${BUILD_TYPE})"

  # 下载 archive.tar.gz 到带时间戳的临时目录解压（与 build_agent_dx/build_jiuwenswarm 同模式）
  # conch 为沙箱相关模块，产物为 rpm：archive/<arch>/*.rpm（平台相关）+ archive/*.rpm（平台无关 none）
  # 同时可作为 EROFS 离线/联调来源；EROFS 独立产物由 build_erofs 生成。
  local timestamp tmp_dir archive_url
  timestamp="$(date +%Y%m%d%H%M%S)"
  tmp_dir="${BUILD_DIR}/tmp_conch_${timestamp}"
  archive_url="${CONCH_BASE}/archive.tar.gz"

  mkdir -p "${tmp_dir}"
  download_file "${archive_url}" "${tmp_dir}/archive.tar.gz"

  tar --atime-preserve -xzf "${tmp_dir}/archive.tar.gz" -C "${tmp_dir}"
  rm -f "${tmp_dir}/archive.tar.gz"

  # archive.tar.gz 含 archive/ 顶层目录
  CONCH_ARCHIVE_ROOT="${tmp_dir}"
  if [[ -d "${tmp_dir}/archive" ]]; then
    CONCH_ARCHIVE_ROOT="${tmp_dir}/archive"
  fi

  # 校验平台目录存在（按 ${ARCH} 取平台相关 rpm）
  if [[ ! -d "${CONCH_ARCHIVE_ROOT}/${ARCH}" ]]; then
    echo "error: ${ARCH} directory not found in ${CONCH_ARCHIVE_ROOT}" >&2
    return 1
  fi
}

build_erofs() {
  echo "==> build_erofs (${ARCH})"

  local dest="${BUILD_DIR}/erofs"
  local -a args=(--dest "${dest}")
  rm -rf "${dest}"
  mkdir -p "${dest}"

  # 默认使用 erofs.sh 的 OBS 地址；显式提供 conch archive 时优先用于离线/测试。
  if [[ -n "${CONCH_ARCHIVE_ROOT}" && -d "${CONCH_ARCHIVE_ROOT}/${ARCH}" ]]; then
    args+=(--from-dir "${CONCH_ARCHIVE_ROOT}/${ARCH}")
  fi

  if ! bash "${DEPLOY_DIR}/erofs.sh" fetch "${args[@]}"; then
    if [[ -n "${CONCH_ARCHIVE_ROOT}" && -d "${CONCH_ARCHIVE_ROOT}/${ARCH}" ]]; then
      echo "warning: EROFS OBS/archive unavailable; falling back to conch archive for validation" >&2
      bash "${DEPLOY_DIR}/erofs.sh" fetch --dest "${dest}" --from-dir "${CONCH_ARCHIVE_ROOT}/${ARCH}" || return 1
    else
      return 1
    fi
  fi
  echo "  erofs artifact staged: ${dest}"
}

build_credential_router() {
  echo "==> build_credential_router (${BUILD_TYPE})"

  # 下载 archive.tar.gz 到带时间戳的临时目录解压（与 build_agent_dx/build_jiuwenswarm 同模式）
  # credential_router 产物为 tar.gz：archive/<arch>/credential-router*.tar.gz（平台相关，按 ${ARCH} 取）
  local timestamp tmp_dir archive_url
  timestamp="$(date +%Y%m%d%H%M%S)"
  tmp_dir="${BUILD_DIR}/tmp_credential_router_${timestamp}"
  archive_url="${CREDENTIAL_ROUTER_BASE}/archive.tar.gz"

  mkdir -p "${tmp_dir}"
  download_file "${archive_url}" "${tmp_dir}/archive.tar.gz"

  tar --atime-preserve -xzf "${tmp_dir}/archive.tar.gz" -C "${tmp_dir}"
  rm -f "${tmp_dir}/archive.tar.gz"

  # archive.tar.gz 含 archive/ 顶层目录
  CREDENTIAL_ROUTER_ARCHIVE_ROOT="${tmp_dir}"
  if [[ -d "${tmp_dir}/archive" ]]; then
    CREDENTIAL_ROUTER_ARCHIVE_ROOT="${tmp_dir}/archive"
  fi

  # 校验平台目录存在（按 ${ARCH} 取平台相关 credential-router*.tar.gz）
  if [[ ! -d "${CREDENTIAL_ROUTER_ARCHIVE_ROOT}/${ARCH}" ]]; then
    echo "error: ${ARCH} directory not found in ${CREDENTIAL_ROUTER_ARCHIVE_ROOT}" >&2
    return 1
  fi
}

prepare_core_wheel() {
  SELECTED_CORE_WHEEL=""
  if [[ -z "${OPENJIUWEN_VERSION}" ]]; then
    echo "error: OPENJIUWEN_VERSION is required to download the Core wheel (e.g. 26.3.0.50)" >&2
    return 1
  fi
  # OBS 路径比原来多一层版本目录：<base>/<OPENJIUWEN_VERSION>/dist/
  local core_base
  core_base="${AGENT_CORE_BASE_URL:-https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-os/dependencies/agent-core}"
  mkdir -p "${DOWNLOAD_DIR}/agent-core"
  SELECTED_CORE_WHEEL="${DOWNLOAD_DIR}/agent-core/openjiuwen-${OPENJIUWEN_VERSION}-py3-none-any.whl"
  download_file "${core_base%/}/${OPENJIUWEN_VERSION}/dist/$(basename "${SELECTED_CORE_WHEEL}")" "${SELECTED_CORE_WHEEL}"
}

build_a4p_wheels() {
  local python_version
  local build_python="${A4P_BUILD_PYTHON:-python3.11}"
  if ! command -v "${build_python}" >/dev/null 2>&1; then
    echo "error: A4P build Python not found: ${build_python} (set A4P_BUILD_PYTHON to a Python 3.11+ executable)" >&2
    return 1
  fi
  "${build_python}" -c '
import sys

print("A4P build Python: {} ({})".format(sys.executable, sys.version.split()[0]))
if sys.version_info < (3, 11):
    sys.exit("error: A4P packaging requires Python 3.11 or newer")
' || return 1
  A4P_WHEELHOUSE="${DOWNLOAD_DIR}/a4p"
  mkdir -p "${A4P_WHEELHOUSE}"
  # Keep dependency versions in the release requirements rather than duplicating
  # an older A4P Git tag here. The wheelhouse supports the deployed Linux baseline.
  for python_version in 3.11 3.12 3.13; do
    "${build_python}" -m pip download --only-binary=:all: \
      --platform "manylinux_2_28_${ARCH}" --platform "manylinux2014_${ARCH}" \
      --implementation cp --python-version "${python_version}" --abi "cp${python_version/./}" \
      --dest "${A4P_WHEELHOUSE}" --constraint "${DEPLOY_DIR}/requirements.txt" \
      a4p webauthn cbor2 pyOpenSSL tzdata || return 1
  done
}

pack() {
  echo "==> pack"
  prepare_core_wheel || return 1
  local -a a4p_wheels=("${A4P_WHEELHOUSE}"/a4p-*-py3-none-any.whl)
  [[ -n "${A4P_WHEELHOUSE}" && "${#a4p_wheels[@]}" -eq 1 && -f "${a4p_wheels[0]}" ]] || {
    echo "error: A4P wheelhouse is missing" >&2
    return 1
  }
  mkdir -p "${BUILD_DIR}"

  if [[ ! -d "${DEPLOY_DIR}" ]]; then
    echo "error: deploy directory not found: ${DEPLOY_DIR}" >&2
    exit 1
  fi

  local server_staging="${BUILD_DIR}/staging/server"

  rm -rf "${BUILD_DIR}/staging"
  mkdir -p "${server_staging}/deploy"

  # ---- client 打包（不区分架构：把全平台 jiuwenswarm_tui 打到一起，命名/逻辑同 build.sh 的 AgentOS-Client.tgz；daily/release 同逻辑）----
  local client_staging="${BUILD_DIR}/staging/client"
  mkdir -p "${client_staging}"

  # jiuwenswarm_tui：OBS archive 按 CPU 架构族归类（x86_64/ 含 linux_x86_64+win_amd64，aarch64/ 含 linux_aarch64+macosx_arm64）
  # 收齐两个架构目录下的 jiuwenswarm_tui wheel，一并打入 client 包。
  local tui_whl tui_found=0
  for tui_whl in "${JIUWENSWARM_ARCHIVE_ROOT}"/{x86_64,aarch64}/jiuwenswarm_tui-*.whl; do
    [[ -e "${tui_whl}" ]] || continue
    cp -p "${tui_whl}" "${client_staging}/"
    tui_found=1
  done
  if [[ "${tui_found}" -eq 0 ]]; then
    echo "error: no jiuwenswarm_tui wheel found in ${JIUWENSWARM_ARCHIVE_ROOT}/{x86_64,aarch64}" >&2
    exit 1
  fi

  tar --atime-preserve -czf "${BUILD_DIR}/AgentOS-Client.tgz" -C "${client_staging}" .
  echo "  created: ${BUILD_DIR}/AgentOS-Client.tgz"

  # ---- server 打包 ----
  # Swarm 平台无关 wheel 从 archive 根目录取。
  local server_whl found=0
  for server_whl in "${JIUWENSWARM_ARCHIVE_ROOT}"/jiuwenswarm-*-py3-none-any.whl; do
    [[ -e "${server_whl}" ]] || continue
    cp -p "${server_whl}" "${server_staging}/"
    found=1
  done
  if [[ "${found}" -eq 0 ]]; then
    echo "error: no platform-independent jiuwenswarm wheel found in ${JIUWENSWARM_ARCHIVE_ROOT}" >&2
    exit 1
  fi

  if [[ -n "${SELECTED_CORE_WHEEL}" ]]; then
    cp -p "${SELECTED_CORE_WHEEL}" "${server_staging}/"
  fi
  mkdir -p "${server_staging}/wheels/a4p"
  cp -p "${A4P_WHEELHOUSE}"/*.whl "${server_staging}/wheels/a4p/"

  # 拆仓 agent-gateway（独立 Gateway 包）wheel：与 swarm/Core wheel 同级打入 server 包根目录，
  # install 时随 jiuwenswarm 模块一并 --no-deps 安装（build_agent_gateway_whl 已校验存在，
  # 此处再校验一次防御 archive 变更）。
  local -a agent_gateway_wheels=("${AGENT_GATEWAY_WHL_ARCHIVE_ROOT}"/agent_gateway-*-py3-none-any.whl)
  [[ "${#agent_gateway_wheels[@]}" -eq 1 && -f "${agent_gateway_wheels[0]}" ]] || {
    echo "error: agent-gateway wheel missing from ${AGENT_GATEWAY_WHL_ARCHIVE_ROOT}" >&2
    return 1
  }
  cp -p "${agent_gateway_wheels[0]}" "${server_staging}/"

  # agent-dx：平台相关整包 adx-release.tar.gz 从 agent-dx archive ${ARCH} 目录取（build_agent_dx 已校验），打入 server 包根目录与各 whl/rpm 同级
  cp -p "${AGENT_DX_ARCHIVE_ROOT}/${ARCH}/adx-release.tar.gz" "${server_staging}/"
  cp -p "${ETCD_ARCHIVE}" "${server_staging}/"


  cp -p "${AGENT_GATEWAY_ARCHIVE_ROOT}"/*.whl "${server_staging}/"

  # AgentOS-Server 不交付 Conch 运行时产物：
  #   - conch/stratovirt/virtiofsd/erofs-utils RPM（Conch 及其依赖）；
  #   - Conch archive 的根级 oe2203*/erofs.ko 副本；
  #   - deploy/conch 代码/脚本保留；EROFS 只使用独立的 erofs/<variant>/erofs.ko。
  # build_conch 仍下载 Conch 发布 archive（RPM + 旧 oe2203*/erofs.ko），
  # 仅作为 build_erofs 的离线 fallback（OBS erofs.tar.gz 不可用时）；
  # 其 RPM/根级 oe2203* 不会进入 AgentOS-Server。
  rm -f "${server_staging}"/conch-*.rpm "${server_staging}"/conch-*.whl \
        "${server_staging}"/stratovirt-*.rpm "${server_staging}"/virtiofsd-*.rpm \
        "${server_staging}"/erofs-utils-*.rpm
  rm -rf "${server_staging}"/oe2203*

  # EROFS：独立目录，供 ADX bootstrap 使用；不包含 Conch 根目录 oe2203*/erofs.ko。
  if [[ ! -d "${BUILD_DIR}/erofs" ]]; then
    echo "error: EROFS staging directory not found: ${BUILD_DIR}/erofs" >&2
    return 1
  fi
  mkdir -p "${server_staging}/erofs"
  cp -a "${BUILD_DIR}/erofs/." "${server_staging}/erofs/"

  # credential_router：平台相关 credential-router 开头的 .tar.gz 从 credential_router archive ${ARCH} 目录取（build_credential_router 已校验目录），打入 server 包根目录与各 whl/rpm 同级
  cp -p "${CREDENTIAL_ROUTER_ARCHIVE_ROOT}/${ARCH}"/credential-router*.tar.gz "${server_staging}/"
  # 平台无关（none）credential-router*.tar.gz 在 archive 根目录，如有则一并打入（当前 credential_router archive 无 none tar.gz，跳过）
  local none_credential_router
  for none_credential_router in "${CREDENTIAL_ROUTER_ARCHIVE_ROOT}"/credential-router*.tar.gz; do
    [[ -e "${none_credential_router}" ]] || continue
    cp -p "${none_credential_router}" "${server_staging}/"
  done

  cp -a "${DEPLOY_DIR}/." "${server_staging}/deploy/"
  [[ -f "${JIUWENSWARM_DEPLOY_DIR:-}/deploy.sh" && -f "${JIUWENSWARM_DEPLOY_DIR:-}/gateway_handler.sh" && -f "${JIUWENSWARM_DEPLOY_DIR:-}/web_handler.sh" ]] \
    && { grep -q -- 'agentos_handler.sh' "${JIUWENSWARM_DEPLOY_DIR}/deploy.sh" \
        || grep -q -- '--require-adx-router' "${JIUWENSWARM_DEPLOY_DIR}/gateway_handler.sh"; } || {
    echo "error: an ADX-capable Swarm deploy artifact is required" >&2
    return 1
  }
  cp -a "${JIUWENSWARM_DEPLOY_DIR}/." "${server_staging}/deploy/jiuwenswarm/"
  # AgentOS owns configuration preparation, including when repacking older Swarm artifacts.
  cp -a "${DEPLOY_DIR}/jiuwenswarm/." "${server_staging}/deploy/jiuwenswarm/"
  # Historical artifacts carried these runtime helpers in the application directory.
  rm -f "${server_staging}/deploy/jiuwenswarm/configure.py" \
        "${server_staging}/deploy/jiuwenswarm/migration.py"

  local server_tgz="${BUILD_DIR}/AgentOS-Server-${ARCH}.tgz"

  tar --atime-preserve -czf "${server_tgz}" -C "${server_staging}" .

  echo "  created: ${server_tgz}"
}

collect_buildinfo() {
  echo "==> collect_buildinfo"

  # 收集各部件 archive 内名字含 buildinfo 关键字的构建信息文件到 AgentOS-Buildinfo 目录，
  # 再压缩为 AgentOS-Buildinfo.tgz（与 AgentOS-Server/AgentOS-Client 同级，位于 ${BUILD_DIR}）。
  # cp -p + tar --atime-preserve 保留各 buildinfo 源文件时间戳不变，便于版本回溯。
  # 仅收集下载拉取的各部件 archive。
  local buildinfo_staging="${BUILD_DIR}/staging/AgentOS-Buildinfo"
  rm -rf "${buildinfo_staging}"
  mkdir -p "${buildinfo_staging}"

  # 各部件名称与其 archive 根目录（名称仅用于同名冲突时加前缀，避免覆盖丢失）
  local -a components=(
    "jiuwenswarm|${JIUWENSWARM_ARCHIVE_ROOT}"
    "agent-dx|${AGENT_DX_ARCHIVE_ROOT}"
    "agent-gateway|${AGENT_GATEWAY_ARCHIVE_ROOT}"
    "agent-gateway-whl|${AGENT_GATEWAY_WHL_ARCHIVE_ROOT}"
    "conch|${CONCH_ARCHIVE_ROOT}"
    "credential-router|${CREDENTIAL_ROUTER_ARCHIVE_ROOT}"
    "etcd|${ETCD_ARCHIVE_ROOT}"
  )

  local entry comp_name archive_root buildinfo_file dest_name found=0

  for entry in "${components[@]}"; do
    comp_name="${entry%%|*}"
    archive_root="${entry#*|}"
    # archive 根目录在对应 build_* 阶段已设置并校验；此处额外判空兜底
    [[ -z "${archive_root}" || ! -d "${archive_root}" ]] && continue

    # 递归查找名字含 buildinfo 关键字的文件（-iname 不区分大小写，兼容 buildinfor 命名）
    while IFS= read -r -d '' buildinfo_file; do
      dest_name="$(basename "${buildinfo_file}")"
      # 同名冲突时加部件名前缀，避免覆盖丢失
      if [[ -e "${buildinfo_staging}/${dest_name}" ]]; then
        dest_name="${comp_name}-${dest_name}"
      fi
      cp -p "${buildinfo_file}" "${buildinfo_staging}/${dest_name}"
      echo "  collected: ${dest_name} (from ${comp_name})"
      found=1
    done < <(find "${archive_root}" -type f -iname '*buildinfo*' -print0)
  done

  # 纳入 agent-os 主仓 buildinfo（CI 流水线生成于 build/ 目录，模糊匹配 build/ 下所有名字含 buildinfo 关键字的文件）
  # 只扫 ${SCRIPT_DIR} 顶层（非递归），避免误纳入 build/dist/ 等子目录
  while IFS= read -r -d '' buildinfo_file; do
    local main_dest_name
    main_dest_name="$(basename "${buildinfo_file}")"
    if [[ -e "${buildinfo_staging}/${main_dest_name}" ]]; then
      main_dest_name="agent-os-${main_dest_name}"
    fi
    cp -p "${buildinfo_file}" "${buildinfo_staging}/${main_dest_name}"
    echo "  collected: ${main_dest_name} (from agent-os)"
    found=1
  done < <(find "${SCRIPT_DIR}" -maxdepth 1 -type f -iname '*buildinfo*' -print0)

  if [[ "${found}" -eq 0 ]]; then
    echo "  warning: no buildinfo file found in any component archive" >&2
  fi

  # 压缩为 AgentOS-Buildinfo.tgz，与 AgentOS-Server-${ARCH}.tgz / AgentOS-Client.tgz 同级目录
  local buildinfo_tgz="${BUILD_DIR}/AgentOS-Buildinfo.tgz"
  tar --atime-preserve -czf "${buildinfo_tgz}" -C "${BUILD_DIR}/staging" AgentOS-Buildinfo
  echo "  created: ${buildinfo_tgz}"
}

clean() {
  echo "==> clean"
  rm -rf "${BUILD_DIR}"
  rm -rf "${DOWNLOAD_DIR}"
}

main() {
  parse_args "$@"
  configure_build
  case "${ARCH}" in
    amd64) ARCH=x86_64 ;;
    arm64) ARCH=aarch64 ;;
    x86_64|aarch64) ;;
    *) echo "error: unsupported architecture: ${ARCH}" >&2; return 1 ;;
  esac

  echo "AgentOS build (build_type=${BUILD_TYPE}, build_target=${BUILD_TARGET}, arch=${ARCH})"
  clean                                # 清空 build/dist/（含 downloads 和 staging）
  build_etcd                           # 下载并校验固定版本 etcd，供部署离线安装
  build_agent_dx                       # 下载并解压 OBS archive.tar.gz（agent-dx adx-release.tar.gz）
  build_jiuwenswarm                    # 下载并解压 OBS archive.tar.gz（jiuwenswarm wheels + deploy）
  build_agent_gateway_whl              # 下载并解压 OBS archive.tar.gz（拆仓后的独立 agent-gateway wheel）
  build_agent_gateway                  # 下载并解压 OBS archive.tar.gz（a2x_registry wheel）
  build_a4p_wheels                      # 构建 A4P 并下载目标架构的离线依赖
  build_conch                          # 下载并解压 OBS archive.tar.gz（conch 沙箱模块 rpm）
  build_erofs                          # 生成独立的 server 包 erofs/<variant>/erofs.ko
  build_credential_router             # 下载并解压 OBS archive.tar.gz（credential-router 平台相关 tar.gz）
  pack                                 # 组装 client/server 两个 tgz 产物
  collect_buildinfo                    # 收集各子模块 buildinfo + agent-os 主仓 buildinfo(CI 生成) 一起打包到 AgentOS-Buildinfo.tgz
  echo "done"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
