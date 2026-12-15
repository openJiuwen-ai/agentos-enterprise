#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# ============================================================
# 模块: credsvault
# 钩子: credsvault_install / credsvault_up / credsvault_down
#       credsvault_status / credsvault_uninstall
#
# CredVault 直接安装到 /opt/credsvault。
# CA、节点身份、配置和数据都不随包覆盖；uninstall 默认保留现场数据。
# ============================================================

CREDSVAULT_ROOT="${CREDSVAULT_ROOT:-/opt/credsvault}"
CREDSVAULT_ETC="${CREDSVAULT_ETC:-/etc/credsvault}"
CREDSVAULT_DATA="${CREDSVAULT_DATA:-/var/lib/cvstore}"
CREDSVAULT_LOG="${CREDSVAULT_LOG:-/var/log/credsvault}"
CREDSVAULT_RUN="${CREDSVAULT_RUN:-/run/credsvault}"
# Normalize trailing slashes so derived names and socket paths stay canonical.
while [ "$CREDSVAULT_RUN" != "/" ] && [ "${CREDSVAULT_RUN%/}" != "$CREDSVAULT_RUN" ]; do
    CREDSVAULT_RUN="${CREDSVAULT_RUN%/}"
done
# systemd's RuntimeDirectory is relative to /run.
CREDSVAULT_RUN_NAME="${CREDSVAULT_RUN#/run/}"
[ "$CREDSVAULT_RUN_NAME" != "$CREDSVAULT_RUN" ] || CREDSVAULT_RUN_NAME="$(basename "$CREDSVAULT_RUN")"
CREDSVAULT_STORE_SOCKET="${CREDSVAULT_RUN}/store.sock"
CREDSVAULT_MGMT_SOCKET="${CREDSVAULT_RUN}/mgmt.sock"
CREDSVAULT_ETCD_PORT="${CREDSVAULT_ETCD_PORT:-32379}"
CREDSVAULT_PROXY_PORT="4100"
CREDSVAULT_SANDBOX_NETWORK_DEFAULT="${CREDSVAULT_SANDBOX_NETWORK_DEFAULT:-10.88.0.1/22}"
CREDSVAULT_SANDBOX_GATEWAY_DEFAULT="${CREDSVAULT_SANDBOX_NETWORK_DEFAULT%%/*}"
CREDSVAULT_CA_NAME="${CREDSVAULT_CA_NAME:-credsvault-ca}"
CREDSVAULT_SANDBOXD_CONFIG="${CREDSVAULT_SANDBOXD_CONFIG:-/etc/agentos/sandboxd/sandboxd.toml}"
CREDSVAULT_PYTHON="${CREDSVAULT_PYTHON:-$(command -v "python${PYTHON_VERSION:-3.11}" 2>/dev/null || command -v python3 2>/dev/null || true)}"

_cv_config_file() {
    local persisted="${HOME:-/root}/.agentos/deploy/config.yaml"
    if [ -r "$persisted" ]; then
        printf '%s\n' "$persisted"
    else
        printf '%s\n' "${SCRIPT_DIR}/config.yaml"
    fi
}

_cv_etcd_nodes() {
    local cfg
    cfg="$(_cv_config_file)"
    "$CREDSVAULT_PYTHON" "${SCRIPT_DIR}/scripts/config.py" --config "$cfg" etcd-nodes
}

_cv_version() {
    if [ -r "${CREDSVAULT_ROOT}/VERSION" ]; then
        cat "${CREDSVAULT_ROOT}/VERSION"
    else
        printf '%s\n' "-"
    fi
}

_cv_check_root() {
    [ "$(id -u)" -eq 0 ] || {
        error_noexit "credsvault install/up/down/uninstall must run as root"
        return 1
    }
}

_cv_check_env() {
    _cv_check_root || return 1
    [ -n "$CREDSVAULT_PYTHON" ] || {
        error_noexit "Python interpreter not found"
        return 1
    }
}

_cv_has_systemd() {
    command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]
}

_cv_wait_socket() {
    local sock="$1" label="$2" attempts="$3" i
    for ((i = 0; i < attempts; i++)); do
        [ -S "$sock" ] && return 0
        sleep 0.5
    done
    error_noexit "${label} did not create ${sock}"
    return 1
}

_cv_supervisor() {
    local cmd="$1"
    shift
    local script="${CREDSVAULT_ROOT}/scripts/credsvault-supervisor.sh"
    [ -x "$script" ] || {
        error_noexit "CredVault supervisor is missing: ${script}"
        return 1
    }
    "$script" "$cmd" --systemd no \
        --bin-dir "${CREDSVAULT_ROOT}/bin" \
        --config-dir "${CREDSVAULT_ETC}" \
        --run-dir "${CREDSVAULT_RUN}" \
        --log-dir "${CREDSVAULT_LOG}" \
        --data-dir "${CREDSVAULT_DATA}" \
        --store-socket "${CREDSVAULT_STORE_SOCKET}" \
        --mgmt-socket "${CREDSVAULT_MGMT_SOCKET}" "$@"
}

_cv_node_id() {
    local host mid
    host="$(hostname -s 2>/dev/null || hostname)"
    host="$(printf '%s' "$host" | tr -cs 'A-Za-z0-9_.-' '-')"
    mid="$(tr -d '\n' </etc/machine-id 2>/dev/null | cut -c1-12)"
    [ -n "$mid" ] || mid="${host:-node}"
    printf 'node-%s-%s\n' "${host:-node}" "$mid"
}

_cv_endpoint_json() {
    local nodes="$1" port="$2" out="" ip
    for ip in $nodes; do
        [ -n "$out" ] && out="${out},"
        out="${out}\"http://${ip}:${port}\""
    done
    printf '[%s]\n' "$out"
}

_cv_sed_escape() {
    printf '%s' "$1" | sed 's/[&|]/\\&/g'
}

_cv_install_configs() {
    local nodes node_id endpoint_json tmp gateway subnet sandbox_network env_file
    local current_origin
    local -a origin_args
    nodes="$(_cv_etcd_nodes)" || return 1
    [ -n "$nodes" ] || {
        error_noexit "etcd_nodes is empty in deployment config"
        return 1
    }
    endpoint_json="$(_cv_endpoint_json "$nodes" "$CREDSVAULT_ETCD_PORT")" || return 1
    node_id="$(_cv_node_id)"

    # cvstore.json and cvproxyd.json are generated output: always regenerate
    # them from the packaged templates and the current deployment settings.
    tmp="$(mktemp "${CREDSVAULT_ETC}/.cvstore.json.XXXXXX")" || return 1
    install -m 0600 "${CREDSVAULT_ROOT}/config/cvstore.sg.template.json" "$tmp" || {
        rm -f "$tmp"
        return 1
    }
    sed -i \
        -e "s|\"__ENDPOINTS__\"|$(_cv_sed_escape "$endpoint_json")|g" \
        -e "s|__NODE_ID__|$(_cv_sed_escape "$node_id")|g" \
        -e "s|__CONFIG__|$(_cv_sed_escape "$CREDSVAULT_ETC")|g" \
        -e "s|__PYTHON__|$(_cv_sed_escape "$CREDSVAULT_PYTHON")|g" \
        -e "s|__EXEC__|$(_cv_sed_escape "$CREDSVAULT_ROOT")|g" \
        -e "s|__DATA__|$(_cv_sed_escape "$CREDSVAULT_DATA")|g" \
        "$tmp" || {
        rm -f "$tmp"
        return 1
    }
    chmod 0600 "$tmp"
    mv -f "$tmp" "${CREDSVAULT_ETC}/cvstore.json"

    # cvproxyd.json is generated output: always regenerate it from the
    # packaged template and the current sandboxd network settings.
    sandbox_network="$("$CREDSVAULT_PYTHON" "${SCRIPT_DIR}/credsvault/configure.py" sandbox-network \
        --config "$CREDSVAULT_SANDBOXD_CONFIG" --default "$CREDSVAULT_SANDBOX_NETWORK_DEFAULT")" || return 1
    read -r gateway subnet <<< "$sandbox_network"
    [ -n "$gateway" ] && [ -n "$subnet" ] || {
        error_noexit "Failed to derive sandboxd bridge IP/CIDR"
        return 1
    }

    # Keep the sandbox allowlist aligned with the actual bridge gateway.
    current_origin="http://${gateway}:${CREDSVAULT_PROXY_PORT}"
    for env_file in "${SCRIPT_DIR}/jiuwenswarm/.env.custom" \
                    "${HOME:-/root}/.agentos/deploy/jiuwenswarm/.env.custom"; do
        [ -f "$env_file" ] || continue
        origin_args=(--file "$env_file" --origin "$current_origin"
                     --remove-http-port "$CREDSVAULT_PROXY_PORT")
        "$CREDSVAULT_PYTHON" "${SCRIPT_DIR}/credsvault/configure.py" ensure-tool-origin \
            "${origin_args[@]}" || return 1
    done

    tmp="$(mktemp "${CREDSVAULT_ETC}/.cvproxyd.json.XXXXXX")" || return 1
    install -m 0600 "${CREDSVAULT_ROOT}/config/cvproxyd.deploy.template.json" "$tmp" || {
        rm -f "$tmp"
        return 1
    }
    sed -i \
        -e "s|__CONFIG__|$(_cv_sed_escape "$CREDSVAULT_ETC")|g" \
        -e "s|__RUN__|$(_cv_sed_escape "$CREDSVAULT_RUN")|g" \
        -e "s|__GVISOR_GATEWAY__|$(_cv_sed_escape "$gateway")|g" \
        -e "s|__GVISOR_SUBNET__|$(_cv_sed_escape "$subnet")|g" \
        "$tmp" || {
        rm -f "$tmp"
        return 1
    }
    # The packaged template carries the fixed non-public ranges. Append the
    # deployment's cluster/ingress addresses so a gVisor destination blocked
    # by the sandboxd ACL is not redirected into the proxy.
    "$CREDSVAULT_PYTHON" "${SCRIPT_DIR}/credsvault/configure.py" merge-capture-skip \
        --file "$tmp" --config "$(_cv_config_file)" \
        --node-ip "${BIND_IP:-}" || {
        rm -f "$tmp"
        return 1
    }
    chmod 0600 "$tmp"
    mv -f "$tmp" "${CREDSVAULT_ETC}/cvproxyd.json"
}

_cv_render_unit() {
    local template="$1" dest="$2" tmp
    tmp="$(mktemp "${dest}.XXXXXX")" || {
        error_noexit "Failed to create temporary systemd unit for ${dest}"
        return 1
    }
    if ! sed \
        -e "s|__EXEC__|$(_cv_sed_escape "$CREDSVAULT_ROOT")|g" \
        -e "s|__CONFIG__|$(_cv_sed_escape "$CREDSVAULT_ETC")|g" \
        -e "s|__RUN__|$(_cv_sed_escape "$CREDSVAULT_RUN")|g" \
        -e "s|__RUN_NAME__|$(_cv_sed_escape "$CREDSVAULT_RUN_NAME")|g" \
        -e "s|__DATA__|$(_cv_sed_escape "$CREDSVAULT_DATA")|g" \
        "$template" > "$tmp"; then
        rm -f "$tmp"
        error_noexit "Failed to render systemd unit from ${template}"
        return 1
    fi
    if grep -qE '__[A-Z][A-Z0-9_]*__' "$tmp"; then
        rm -f "$tmp"
        error_noexit "Unresolved placeholder in ${template}"
        return 1
    fi
    chmod 0644 "$tmp" || {
        rm -f "$tmp"
        return 1
    }
    mv -f "$tmp" "$dest" || {
        rm -f "$tmp"
        return 1
    }
}

_cv_write_units() {
    # Unit templates ship inside the CredVault release archive
    # (config/systemd/*.service.tmpl), so deployment paths stay in one place.
    local unit_dir="${CREDSVAULT_ROOT}/config/systemd" unit template dest
    for unit in cvstore.service cvproxyd.service; do
        template="${unit_dir}/${unit}.tmpl"
        dest="/etc/systemd/system/${unit}"
        [ -r "$template" ] || {
            error_noexit "CredVault unit template not found: ${template}; rebuild the CredVault package with config/systemd templates"
            return 1
        }
        _cv_render_unit "$template" "$dest" || return 1
    done
}

_cv_install() {
    # 1. 检查 root 权限和 Python 解释器
    _cv_check_env || return 1

    # 2. 定位 release tar 包
    local archive="${CREDSVAULT_ARCHIVE:-${AGENTOS_ROOT}/credsvault-linux-$(uname -m).tar.gz}"
    local tmp src
    [ -f "$archive" ] || { error_noexit "CredVault archive not found: $archive"; return 1; }

    # 3. 准备临时目录并解包 release
    mkdir -p "$(dirname "$CREDSVAULT_ROOT")" || return 1
    tmp="$(mktemp -d "${CREDSVAULT_ROOT}.install.XXXXXX")" || return 1
    if ! tar -xzf "$archive" -C "$tmp"; then
        rm -rf "$tmp"
        error_noexit "Failed to extract CredVault archive: $archive"
        return 1
    fi

    shopt -s nullglob dotglob
    local -a entries=("$tmp"/*)
    shopt -u nullglob dotglob
    if [ "${#entries[@]}" -eq 1 ] && [ -d "${entries[0]}" ]; then
        src="${entries[0]}"
    else
        src="$tmp"
    fi

    # 4. 替换 /opt/credsvault 程序目录
    rm -rf "$CREDSVAULT_ROOT"
    if ! mv "$src" "$CREDSVAULT_ROOT"; then
        rm -rf "$tmp"
        error_noexit "Failed to install CredVault under ${CREDSVAULT_ROOT}"
        return 1
    fi
    chmod 0755 "$CREDSVAULT_ROOT" || {
        rm -rf "$CREDSVAULT_ROOT"
        error_noexit "Failed to set permissions on ${CREDSVAULT_ROOT}"
        return 1
    }
    rm -rf "$tmp"

    # 5. 创建配置、数据和日志目录
    install -d -m 0700 -o root -g root \
        "$CREDSVAULT_ETC" "$CREDSVAULT_ETC/tls" "$CREDSVAULT_ETC/etcd" \
        "$CREDSVAULT_DATA" "$CREDSVAULT_DATA/vault-sg" "$CREDSVAULT_LOG"

    # 6. 生成新的 CA
    CVCTL_BIN="${CREDSVAULT_ROOT}/bin/cvctl" \
        "${CREDSVAULT_ROOT}/scripts/credsvault-ca.sh" generate \
        --newkey --out "${CREDSVAULT_ETC}/tls" || return 1

    # 7. 把 CA 加入系统 trust
    "${CREDSVAULT_ROOT}/scripts/credsvault-ca.sh" install-trust \
        --ca-file "${CREDSVAULT_ETC}/tls/ca.crt" --name "$CREDSVAULT_CA_NAME" || return 1

    # 8. 完整复用节点身份，否则重新生成
    if [ ! -s "${CREDSVAULT_ETC}/etcd/node.key" ] \
        || [ ! -s "${CREDSVAULT_ETC}/etcd/node.crt" ] \
        || [ ! -s "${CREDSVAULT_ETC}/etcd/node-ca.pem" ]; then
        "${CREDSVAULT_ROOT}/scripts/generate-node-identity.sh" --force \
            --out-dir "${CREDSVAULT_ETC}/etcd" --cn "$(hostname -s 2>/dev/null || hostname)" || return 1
    fi

    # 9. 生成 cvstore.json 和 cvproxyd.json
    _cv_install_configs || return 1

    # 10. 创建 /usr/local/bin/cvctl 软链
    ln -sfn "${CREDSVAULT_ROOT}/bin/cvctl" /usr/local/bin/cvctl

    # 11. 配置 systemd 或检查 supervisor
    if _cv_has_systemd; then
        _cv_write_units || return 1
        systemctl daemon-reload || return 1
        systemctl enable cvstore.service cvproxyd.service >/dev/null 2>&1 || {
            error_noexit "Failed to enable CredVault systemd services"
            return 1
        }
    else
        [ -x "${CREDSVAULT_ROOT}/scripts/credsvault-supervisor.sh" ] || {
            error_noexit "CredVault supervisor is missing and systemd is unavailable"
            return 1
        }
    fi
    success "CredVault installed under ${CREDSVAULT_ROOT}"
}

_cv_up() {
    _cv_check_env || return 1

    [ -x "${CREDSVAULT_ROOT}/bin/cvstore" ] || {
        error_noexit "CredVault is not installed; run agentos.sh install first"
        return 1
    }
    [ -s "${CREDSVAULT_ETC}/cvstore.json" ] && [ -s "${CREDSVAULT_ETC}/cvproxyd.json" ] || {
        error_noexit "CredVault configuration is missing; run agentos.sh install first"
        return 1
    }
    [ -s "${CREDSVAULT_ETC}/tls/ca.crt" ] || {
        error_noexit "CredVault CA is missing; run agentos.sh install first"
        return 1
    }

    local nodes ip reachable=0
    nodes="$(_cv_etcd_nodes)" || {
        error_noexit "Failed to read etcd_nodes from deployment config"
        return 1
    }
    for ip in $nodes; do
        if timeout 2 bash -c "echo >/dev/tcp/${ip}/${CREDSVAULT_ETCD_PORT}" 2>/dev/null; then
            reachable=1
            break
        fi
    done
    [ "$reachable" -eq 1 ] || {
        error_noexit "etcd is not reachable; run agentos.sh init first"
        return 1
    }

    local env_file="${SCRIPT_DIR}/jiuwenswarm/.env.custom"
    local sandbox_network gateway
    sandbox_network="$("$CREDSVAULT_PYTHON" "${SCRIPT_DIR}/credsvault/configure.py" sandbox-network \
        --config "$CREDSVAULT_SANDBOXD_CONFIG" --default "$CREDSVAULT_SANDBOX_NETWORK_DEFAULT" 2>/dev/null)" || true
    gateway="${sandbox_network%% *}"
    gateway="${gateway:-$CREDSVAULT_SANDBOX_GATEWAY_DEFAULT}"
    if [ ! -r "$env_file" ]; then
        warning "TOOL_SANDBOX_ALLOWED_ORIGINS file not found: ${env_file}; gVisor sandboxes may not reach http://${gateway}:${CREDSVAULT_PROXY_PORT}"
    elif ! grep -Fq "http://${gateway}:${CREDSVAULT_PROXY_PORT}" "$env_file"; then
        warning "TOOL_SANDBOX_ALLOWED_ORIGINS does not contain http://${gateway}:${CREDSVAULT_PROXY_PORT}; gVisor sandboxes will not reach cvproxyd"
    fi

    if _cv_has_systemd; then
        systemctl start cvstore.service || {
            error_noexit "Failed to start cvstore.service"
            return 1
        }
        _cv_wait_socket "$CREDSVAULT_STORE_SOCKET" cvstore 60 || return 1

        systemctl start cvproxyd.service || {
            error_noexit "Failed to start cvproxyd.service"
            return 1
        }
        _cv_wait_socket "$CREDSVAULT_MGMT_SOCKET" cvproxyd 30 || return 1
    else
        _cv_supervisor up || return 1
    fi
    success "CredVault services started"
}

_cv_down() {
    _cv_check_root || return 1
    if _cv_has_systemd; then
        systemctl stop cvproxyd.service 2>/dev/null || true
        systemctl stop cvstore.service 2>/dev/null || true
    else
        _cv_supervisor down || return 1
    fi
    success "CredVault services stopped"
}

_cv_status() {
    local version rc=0 svc sock sock_label sock_state
    version="$(_cv_version)"
    if _cv_has_systemd; then
        for svc in cvstore cvproxyd; do
            case "${svc}" in
                cvstore)   sock="$CREDSVAULT_STORE_SOCKET"; sock_label="store.sock" ;;
                cvproxyd)  sock="$CREDSVAULT_MGMT_SOCKET";  sock_label="mgmt.sock" ;;
            esac
            if systemctl is-active --quiet "${svc}.service" 2>/dev/null; then
                # The socket, not the unit state, tells whether the daemon is
                # ready: cvstore/cvproxyd are "active" before they bind.
                if [ -S "$sock" ]; then
                    echo "credsvault|${svc}|running|active; ${sock_label} ok|${version}"
                else
                    echo "credsvault|${svc}|failed|active; ${sock_label} missing (${sock})|${version}"
                    rc=1
                fi
            elif systemctl is-failed --quiet "${svc}.service" 2>/dev/null; then
                echo "credsvault|${svc}|failed|failed|${version}"
                rc=1
            else
                sock_state="inactive"
                [ -S "$sock" ] && sock_state="inactive; ${sock_label} stale"
                echo "credsvault|${svc}|stopped|${sock_state}|${version}"
            fi
        done
    else
        for svc in cvstore cvproxyd; do
            case "${svc}" in
                cvstore)   sock="$CREDSVAULT_STORE_SOCKET"; sock_label="store.sock" ;;
                cvproxyd)  sock="$CREDSVAULT_MGMT_SOCKET";  sock_label="mgmt.sock" ;;
            esac
            [ -S "$sock" ] && sock_state="running" || sock_state="stopped"
            echo "credsvault|${svc}|${sock_state}|non-systemd; ${sock_label} ${sock}|${version}"
        done
    fi
    return "$rc"
}

_cv_uninstall() {
    _cv_check_root || return 1
    if _cv_has_systemd; then
        systemctl disable --now cvproxyd.service 2>/dev/null || true
        systemctl disable --now cvstore.service 2>/dev/null || true
        rm -f /etc/systemd/system/cvstore.service /etc/systemd/system/cvproxyd.service
        systemctl daemon-reload 2>/dev/null || true
    else
        _cv_supervisor down || true
    fi

    if [ -x "${CREDSVAULT_ROOT}/scripts/credsvault-ca.sh" ]; then
        "${CREDSVAULT_ROOT}/scripts/credsvault-ca.sh" remove-trust --name "$CREDSVAULT_CA_NAME" || \
            warning "Failed to remove CredVault CA from system trust"
    fi

    rm -f /usr/local/bin/cvctl
    rm -rf "$CREDSVAULT_ROOT"

    warning "CredVault configuration preserved: ${CREDSVAULT_ETC}"
    warning "CredVault data preserved: ${CREDSVAULT_DATA}"
    warning "If agentos.sh up has already run, regenerate /etc/agentos/adx-ca-bundle.pem or run agentos.sh up again"
    success "CredVault uninstalled"
}

# ── Public module hooks ──────────────────────────────────────
# agentos.sh calls these by name; keep the contract thin and put the
# implementation in the _cv_* helpers above.

credsvault_install() {
    _cv_install "$@"
}

credsvault_up() {
    _cv_up "$@"
}

credsvault_down() {
    _cv_down "$@"
}

credsvault_status() {
    _cv_status "$@"
}

credsvault_uninstall() {
    _cv_uninstall "$@"
}
