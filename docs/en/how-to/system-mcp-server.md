# Provision system-mcp-server

The preview `agentos-mcp` installation is not migrated automatically: old service units or its authentication file block startup, and an old connector blocks enrollment. Before upgrading, revoke the old credential with the old script, stop and retire the old service, remove its workspace connector, and archive the old authentication file and units securely. Verify that the old credential is rejected before starting the new version. Do not delete the authentication file to bypass revocation.

`agentos.sh install` installs scripts from the Server package. `up` starts a Streamable HTTP server with a single connectivity check on the first management node. This requires systemd, the AgentOS business Python with `mcp` and `uvicorn` and curl. Default modules need no extra command. If overriding `AGENTOS_MODULES`, keep `agent-runtime` before `system-mcp-server`. Check that the remote AgentServer can reach TCP 9722; HTTP 204 from `GET /healthz` only confirms readiness.

## HTTP access scope

Like the default RAG connector, MCP uses `http://<management-node-private-ip>:9722/mcp` on a trusted, isolated network only. HTTP exposes the long-lived bearer token in transit and does not authenticate the server. Restrict TCP 9722 to trusted AgentServer nodes. Do not expose it publicly or route through untrusted proxies. Existing HTTPS bindings are not silently downgraded; use `rotate` to issue a fresh token and reload the instance when switching. The separate `--platform` workspace lookup still requires mTLS.

## Default: asynchronous enrollment on the management node

After checking HTTP `/healthz` for status 204, `up` queues `system-mcp-server-preset.service` with `systemctl --no-block restart`. This root background task uses `Type=simple` and `RemainAfterExit=yes`. It also runs at boot and does not block Manager installation. It is skipped when `/usr/local/mindagent/.venv/bin/python` is not executable locally. Enable only on a trusted MindAgent installation.

`auto` retries unavailable dependencies every 10 seconds for 600 seconds, then every 120 seconds, releasing the lock while waiting. `status` shows `n/a` while waiting, not failure. Polling ends on success. Later runs verify existing bindings without resetting disconnected entries. Revocation, including before first enrollment, skips provisioning. Conflicts are not overwritten. `active (exited)` may mean a revoked binding was skipped; inspect the journal. Preserve `/etc/system-mcp-server/auth.json` and administrator `state.json` together with their permissions and administrator UUID on upgrade. A new Manager UUID, changed URL or inconsistent records will not trigger automatic rebinding. The old digest is not automatically invalidated: revoke before remediation. Never delete files to bypass revocation.

```bash
systemctl status system-mcp-server.service system-mcp-server-preset.service
journalctl -u system-mcp-server-preset.service -b --no-pager
```

## Maintenance: manual checks and enrollment

Stop the preset unit and quiesce other workspace writers before manual changes. The first Python command only checks; use the second only for manual provisioning. Neither retries in the background. Do not delete `auth.json` to recover a revoked binding. Coordinate automatic execution before using non-default paths with explicit arguments.

```bash
systemctl stop system-mcp-server-preset.service
```

```bash
python3 /usr/local/lib/system-mcp-server/preset-connector.py install --check
python3 /usr/local/lib/system-mcp-server/preset-connector.py install
```

- Read the IPv4 address and port from the installed unit of the active `system-mcp-server.service`. Loopback and wildcard addresses are rejected. `--check` does not verify sandbox connectivity.
- Require one local Docker container for Compose project `agentos-manager`, service `agentos`. Use Manager's database module inside that container for a read-only lookup of UUID, username, role and active status by `AGENTOS_ADMIN_USERNAME`. This depends on Manager's internal schema. No login token or other user records are requested.
- Run `/usr/local/mindagent/.venv/bin/python` as `agentos` and reuse Platform's `preset_assets_pending` and ownership checks. This is not a cross-process lock. For a non-default home root, set `--home-base` to match Platform instead of `/home/agentos/users`.
- Automatic discovery requires local Manager, Platform and MCP components. The administrator workspace may live on a different node. All modes first query Workspace API ownership, then verify owner, ready state, access path, UID and mount. Explicit inputs do not bypass ownership checks.
- autofs-nfs requires a dedicated user mount. AFS accepts only the published link to `<import root>/<owner node ID>/users/<username>` and verifies the `users` mount. NFS must match the owning IP and export; a local bind must match the local address and backing directory. Use `--storage-root` and `--afs-import-root` to override `/home/agentos/.users` and `/run/afs/imports`. Missing, stale or read-only mounts stop provisioning; no fallback home is created.
- A single explicitly disconnected RAG record is preserved and allowed. A missing RAG or other pending assets block provisioning.

## Compatibility: explicit inputs

Prepare two freshly verified root-owned JSON files in a root-controlled directory, neither group- nor world-writable:

- `admin.json`: the default administrator's individual trusted Manager user-list record with `username`, `user_id` (UUID), `role` (`admin`), and `is_active` (`true`). The script trusts operator input; it does not check the live role or freshness.
- `workspace.json`: the matching full `GET /api/v1/workspace` response including `data`. Home, workspace and config must exist and `assets.preset_pending` must be an empty object except for a disconnected RAG. Use this for B050. For machine-authenticated Platform versions, replace `--workspace-record` and its value with `--platform https://192.0.2.10:8088 --ca CA_FILE --cert CLIENT_CERT --key CLIENT_KEY`. Do not include login credentials.

Replace the example IP with the private address of the first management node. Use `--home-base` to override `/home/agentos/users`.

```bash
python3 /usr/local/lib/system-mcp-server/preset-connector.py install \
  --admin-record /run/ops/admin.json \
  --workspace-record /run/ops/workspace.json \
  --url http://192.0.2.10:9722/mcp
```

First provisioning generates a random 256-bit bearer token in owner-only workspace `state.json`. `/etc/system-mcp-server/auth.json` holds the SHA-256 digest and binding metadata. Restrict access to the workspace, connector editor, backups and exports. Other connectors are preserved; conflicts stop provisioning. Resolve readiness errors before retrying. Repeating `install` keeps the same token. Reload any running AgentServer during maintenance.

In a new appliance session, verify that `initialize` succeeds and `tools/list` includes `system_mcp_server_ping`. Ask the assistant to call it directly with `{}`, without a script. `tools/call` should return `{"service":"system-mcp-server","status":"ok","version":"0.1.0"}`. This authenticated check has no side effects and reads no host information. The version identifies the test service, not Platform. If the tool list is stale after an upgrade, refresh the connector and open a new session. Check ordinary workspaces have no preset, invalid credentials receive 401, restarts preserve access and a message sent immediately after login behaves as expected.

The server validates possession on every request, without tracking login, role changes or expiry. Before disabling the administrator or retiring the service, run `python3 /usr/local/lib/system-mcp-server/preset-connector.py revoke`, then remove the old connector. Revocation works offline and leaves workspace state intact. For the same administrator replace `install` with `rotate` above and reload the instance.

To change administrators, stop the preset task and quiesce workspace writers, run `revoke`, verify that the old credential is rejected, and manually remove the `system-mcp-server` entry from the old workspace. Confirm that Manager's default administrator has changed and the new workspace is ready. Inspect and resolve any same-name entry in the new workspace; it will not be overwritten. Then run:

```bash
python3 /usr/local/lib/system-mcp-server/preset-connector.py rebind --check
python3 /usr/local/lib/system-mcp-server/preset-connector.py rebind
```

`rebind` requires a revoked binding and reads the current default administrator from local Manager; it does not accept `--admin-record`. It updates the new workspace and server digest, but does not remove the old workspace entry. `--check` generates no credential and writes nothing. Reload the remote AgentServer and verify the old and new credentials. If interruption leaves a new workspace entry behind, inspect it before removing it and retrying; do not delete the revocation record. `down` stops and disables the preset unit before the server. `uninstall` removes both units and scripts but preserves the binding and revocation record for upgrades. There is no automatic failover.
