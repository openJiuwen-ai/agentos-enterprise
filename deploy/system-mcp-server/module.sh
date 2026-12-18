#!/usr/bin/env bash
# AgentOS sources this module. install persists deploy/; up has the resolved
# node IP. No user workspace is touched here.
_mcp_unit=/etc/systemd/system/system-mcp-server.service
_mcp_preset_unit=/etc/systemd/system/system-mcp-server-preset.service
_mcp_dir=/usr/local/lib/system-mcp-server
_mcp_conf=/etc/system-mcp-server
_mcp_legacy_unit=/etc/systemd/system/agentos-mcp.service
_mcp_legacy_preset_unit=/etc/systemd/system/agentos-mcp-preset.service
_mcp_legacy_auth=/etc/agentos-mcp/auth.json

system-mcp-server_install() {
    install -d -m 0755 "${_mcp_dir}" || return 1
    install -m 0644 "${SCRIPT_DIR}/system-mcp-server/server.py" "${_mcp_dir}/server.py" || return 1
    install -m 0644 "${SCRIPT_DIR}/system-mcp-server/preset-connector.py" "${_mcp_dir}/preset-connector.py" || return 1
}

system-mcp-server_down() {
    if [[ -f "${_mcp_preset_unit}" ]]; then
        systemctl disable --now system-mcp-server-preset.service || return 1
    fi
    if [[ -f "${_mcp_unit}" ]]; then
        systemctl disable --now system-mcp-server.service || return 1
    fi
}

# Do not make the server (or multi-user.target) wait for Manager. The latter
# may be deployed independently only after agentos.sh up has returned.
_mcp_start_preset() {
    local unit
    unit=$(mktemp "${_mcp_preset_unit}.XXXXXX") || return 1
    cat > "$unit" <<EOF || return 1
[Unit]
Description=Provision MindAgent administrator MCP connector
ConditionFileIsExecutable=/usr/local/mindagent/.venv/bin/python
After=system-mcp-server.service
Requires=system-mcp-server.service

[Service]
Type=simple
RemainAfterExit=yes
TimeoutStopSec=30
ExecStart=/usr/bin/python3 -I -B -u ${_mcp_dir}/preset-connector.py auto
NoNewPrivileges=yes
UMask=0077

[Install]
WantedBy=multi-user.target
EOF
    chmod 0644 "$unit" && mv -f "$unit" "${_mcp_preset_unit}" || return 1
    systemctl daemon-reload || return 1
    systemctl enable system-mcp-server-preset.service || return 1
    systemctl --no-block restart system-mcp-server-preset.service
}

system-mcp-server_up() {
    local py coordinator single unit active_config
    local -a config=(python3 -B "${SCRIPT_DIR}/scripts/config.py" --ip "${BIND_IP:?node IP required}")
    if declare -F _security_config_path >/dev/null; then
        active_config=$(_security_config_path) || return 1
        config+=(--config "$active_config")
    fi
    coordinator=$("${config[@]}" coordinator-ip) || return 1
    single=$("${config[@]}" single-node) || return 1
    if [[ "${single}" != 1 && "${coordinator}" != "${BIND_IP}" ]]; then
        system-mcp-server_down
        return $?
    fi
    if [[ -e "$_mcp_legacy_unit" || -e "$_mcp_legacy_preset_unit" || -e "$_mcp_legacy_auth" ]]; then
        echo 'Legacy agentos-mcp deployment detected; revoke and retire it before starting system-mcp-server' >&2
        return 1
    fi
    py=$(command -v "${ADX_BUSINESS_PYTHON:-python${PYTHON_VERSION:-3.11}}") || return 1
    [[ -f "${_mcp_dir}/server.py" && -f "${_mcp_dir}/preset-connector.py" ]] || return 1
    [[ "$py" =~ ^/[a-zA-Z0-9_./+-]+$ ]] || return 1
    "$py" -B -c 'import uvicorn; from mcp.server.fastmcp import FastMCP' || return 1
    getent group system-mcp-server >/dev/null || groupadd --system system-mcp-server || return 1
    id -u system-mcp-server >/dev/null 2>&1 || useradd --system --no-create-home --shell /sbin/nologin --gid system-mcp-server system-mcp-server || return 1
    install -d -o root -g system-mcp-server -m 0750 "${_mcp_conf}" || return 1
    unit=$(mktemp "${_mcp_unit}.XXXXXX") || return 1
    cat > "$unit" <<EOF || return 1
[Unit]
Description=AgentOS MCP server
After=network-online.target
Wants=network-online.target

[Service]
User=system-mcp-server
Group=system-mcp-server
ExecStart=${py} -B ${_mcp_dir}/server.py --host ${BIND_IP} --port 9722
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
UMask=0077

[Install]
WantedBy=multi-user.target
EOF
    chmod 0644 "$unit" && mv -f "$unit" "${_mcp_unit}" || return 1
    if [[ -f "${_mcp_preset_unit}" ]]; then
        systemctl disable --now system-mcp-server-preset.service || return 1
    fi
    systemctl daemon-reload || return 1
    systemctl enable system-mcp-server.service || return 1
    systemctl restart system-mcp-server.service || return 1
    # Check that this service has finished binding, not just that systemd forked it.
    local attempt code
    for attempt in {1..15}; do
        if systemctl is-active --quiet system-mcp-server.service &&
            code=$(curl -q -fsS -o /dev/null -w '%{http_code}' --noproxy '*' --max-time 2 \
                "http://${BIND_IP}:9722/healthz" 2>/dev/null) && [[ "$code" == 204 ]]; then
            _mcp_start_preset || return 1
            return 0
        fi
        sleep 1
    done
    echo 'system-mcp-server: HTTP readiness failed; check port 9722 and journal' >&2
    system-mcp-server_down || return 1
    return 1
}

system-mcp-server_uninstall() {
    system-mcp-server_down || return 1
    rm -f -- "${_mcp_unit}" "${_mcp_preset_unit}" "${_mcp_dir}/server.py" "${_mcp_dir}/preset-connector.py" || return 1
    systemctl daemon-reload || return 1
    # Keep the administrator binding across upgrade/uninstall. Revoke explicitly before retirement.
}

system-mcp-server_status() {
    if [[ ! -f "${_mcp_unit}" ]]; then
        echo 'system-mcp-server|system-mcp-server|n/a|not configured on this node|-'
    elif systemctl is-active --quiet system-mcp-server.service; then
        echo 'system-mcp-server|system-mcp-server|running|HTTP :9722/mcp|-'
    else
        echo 'system-mcp-server|system-mcp-server|stopped|unit inactive|-'
    fi
    if [[ -f "${_mcp_preset_unit}" ]]; then
        local state status
        state=$(systemctl show -p SubState --value system-mcp-server-preset.service) || state=unknown
        # The AgentOS summary counts unrecognized systemd states as failed.
        case "$state" in
            exited) status=running ;;
            running|start*|stop*|auto-restart) status=n/a ;;
            dead) status=stopped ;;
            *) status=failed ;;
        esac
        echo "system-mcp-server|system-mcp-server-preset|${status}|preset ${state:-unknown}; see journal for result|-"
    fi
}
