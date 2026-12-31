# Deployment Configuration Reference

AgentOS configuration has two layers: `deploy/config.yaml` declares the cluster topology; per-module runtime parameters come from module config files or environment variables. This page lists the core items; for the full parameter tables see the [Deployment Guide](../../../deploy/README.zh.md).

## Cluster topology: deploy/config.yaml

`config.yaml` is persisted to `~/.agentos/deploy/config.yaml` on `install`; role derivation (etcd node, master node, VIP holder) is resolved by `deploy/scripts/config.py`. Apply changes through the relevant lifecycle command to render configuration and start services; systemctl restart alone does not guarantee regeneration. init manages etcd/Redis, up manages applications, and topology changes also require migration and data-compatibility checks.

| Field | Description |
|-------|-------------|
| `etcd_nodes` | etcd cluster node IPs (1 node single-machine / 3 nodes HA, odd for raft consensus). Must be real IPs reachable between nodes — etcd's advertise address comes from this field |
| `cluster_nodes` | Concrete IPv4 addresses of all deployment nodes; required and nonempty for the default AFS backend, without duplicates and including the local IP |
| `master_nodes` | Master nodes (1 single-machine / 2 HA). The VIP holder starts Gateway and Registry. In clusters with workers, standby masters and workers also run a local Gateway but not Registry |
| `ingress_virtual_ip` | Determines the ingress role and advertised address. Registry binds to this address. Gateway Web listeners are configured separately. Use the machine's LAN IP on a single node or a dedicated VIP for multiple nodes |
| `agent_memory.remote_url` | Optional shared Agent Memory HTTP service URL (empty by default = disabled; non-loopback hosts must use `https://`, without credentials, query, or fragment). When set, `up` syncs `memory.plugin.remote_url` to the Swarm template and existing user configs and adds the non-loopback origin to AgentServer `allowed_internal_origins` |

Address fields must contain real, reachable IPs. Loopback and unspecified addresses are unsuitable for node inventory or external ingress, and default AFS rejects invalid node addresses. Gateway listener addresses are configured separately below.

Single-node example:

```yaml
cluster:
  etcd_nodes:
    - "192.168.100.1"
  master_nodes:
    - "192.168.100.1"
  cluster_nodes:
    - "192.168.100.1"
  ingress_virtual_ip: "192.168.100.1"
```

The installer uses `agentos_user.uid` and `agentos_user.gid` in each node's `deploy/config.yaml` only when creating a missing `agentos` account. The UID defaults to 2000 and the GID defaults to the UID. ID conflicts cause installation to fail.

Existing accounts keep their UID and GID. If the `agentos` group is missing, the installer creates it with the account's current primary GID. If the group exists but is not the account's primary group, installation fails. Run `usermod -g agentos agentos` and retry. Verify that the actual UID and GID match across nodes before sharing workspaces. Missing accounts cause runtime errors.

## Module configuration overview

| Module | Configuration | Key items |
|--------|---------------|-----------|
| afs | `deploy/afs/afs.conf` | [Workspace initialization](#afs-workspace-initialization) |
| jiuwenbox | `deploy/jiuwenbox/default-policy.yaml` | policy template (`__JIUWENSWARM_EXTENSIONS_DIR__` replaced at start) |
| agent-runtime | `.env.custom` and `config.yaml` | `PYTHON_VERSION` (default 3.11), tool inputs below, and `trace_otlp_endpoints` for tracing; see the [ADX runtime guide](../../../deploy/agent-runtime/README.adx.zh.md) |
| etcd | env vars | `YR_ETCD_CLIENT_PORT` (default 32379) |
| agent-gateway | env vars | `A2X_REGISTRY_PORT` (default 4003), `A2X_REGISTRY_TLS_*` (mTLS enabled when all three are set) |
| agent-memory (optional) | `/etc/agentos/agent-memory/config.yaml` + env vars | Opt in via `AGENTOS_MODULES` (before `jiuwenswarm`); defaults to `127.0.0.1:8137` (behind a TLS reverse proxy) and `AGENT_MEMORY_AUTH_MODE=required`, with secrets injected via `/etc/agentos/agent-memory/env` (`0600`); KV/grant/delegation/audit persist to SQLite, while 0.2.0 `key_store` and standalone fulltext index are in-memory (re-issue principal keys after restart) |
| jiuwenswarm | `deploy/jiuwenswarm/.env.custom` | see below |

## AFS workspace initialization

New packages enable local initialization in `deploy/afs/afs.conf`. A nonempty environment variable of the same name takes precedence.

```bash
AFS_WORKSPACE_INIT_ENABLED="yes"
```

The deployment script writes `enabled = true` under `[ownerfs_workspace_init]` in each node’s `node.toml`. Setting the switch to `no` or using a legacy configuration without the switch omits the whole section. AFS defaults to disabled.

Only when creating a workspace, the Home node reads from its local `/root/.jiuwenswarm/` and populates the workspace’s `.jiuwenswarm/` as follows.

- Copy `config/agentos-user-template.yaml` to `config/config.yaml` and `config/agentos-user-template.env` to `config/.env`.
- Recursively copy `agent/workspace/`, including hidden files. Check that its contents are suitable for all users.
- Create empty `agent/sessions/`, `agent/.checkpoint/`, `agent/.logs/`, `.agent_teams/agent_groups/built_in/` and `.agent_teams/agent_groups/local/` directories. Skip everything else.

Prepare both user templates and `agent/workspace/` on every eligible Home node. If any are missing or the selected content includes symbolic links or special files, creation fails. Correct the source and retry. With `AFS_CREATE_MODE=fuse`, the deployment script uses util-linux `setpriv` to create the workspace with the target UID and GID.

Reinstalling replaces the existing `afs.conf` with the copy in the new package. For a staged upgrade, set the switch to `no` in the new package’s `deploy/afs/afs.conf`. Once all nodes are upgraded and templates are ready, enable it in `~/.agentos/deploy/afs/afs.conf` and restart AgentOS. Disable the switch and regenerate the configuration before rolling back to an older binary.

## jiuwenswarm key configuration (.env.custom)

| Variable | Description |
|----------|-------------|
| `MODEL_PROVIDER` / `MODEL_NAME` / `API_BASE` / `API_KEY` | LLM endpoint configuration (`API_KEY`: replace with your own key) |
| `EMBED_MODEL` / `EMBED_API_BASE` / `EMBED_API_KEY` | embedding model endpoint configuration |
| `GATEWAY_HOST` / `GATEWAY_PORT` | Gateway TUI/ACP listen address / port; `0.0.0.0:19001` without an installed value or explicit override |
| `WEB_HOST` / `WEB_PORT` | Without certificates, HTTP/WS listens on `WEB_HOST:WEB_PORT`, defaulting to `0.0.0.0:19000`. With certificates, deployment preserves the saved `WEB_HOST` value and binds HTTPS/WSS only to `127.0.0.1:WEB_PORT` |
| `WEB_STATIC_HOST` / `WEB_STATIC_PORT` | Optional static Web listener settings, default port 5173; started only by explicitly running Swarm `deploy.sh up web` |
| `ETCD_ENDPOINTS` | Cron etcd endpoints; left empty it is derived from `config.yaml` |
| `TOOL_SANDBOX_ENABLE` / `TOOL_SANDBOX_EXECUTOR` | enable tools / select their runtime; defaults are `true` and `runsc`; historical `docker` selects runsc |
| `TOOL_SANDBOX_IMAGE` | deployment tool image; prepared by `agentos.sh up` as described below |
| `TOOL_SANDBOX_CPU` / `TOOL_SANDBOX_MEMORY` / `TOOL_SANDBOX_IDLE_TIMEOUT` | tool CPU (millicores), memory (MiB), and idle timeout (seconds) |
| `TOOL_SANDBOX_USER` / `TOOL_SANDBOX_GROUP` | tool execution identity |
| `AGENTOS_AGENT_NETWORK_PROFILE` / `TOOL_SANDBOX_NETWORK_PROFILE` | independent AgentServer and tool network profiles; N0/N1/N2, subject to runtime support |
| `AGENTOS_ALLOWED_INTERNAL_ORIGINS` / `TOOL_SANDBOX_ALLOWED_ORIGINS` | extra network origins as JSON arrays |

With certificates, the deployment scripts pass `WEB_HOST=127.0.0.1` to Gateway. If the third-party Web proxy is enabled, the scripts set `web_proxy.listen_host=127.0.0.1` and preserve `advertise_host`. The retired `AGENT_GATEWAY_WEB_PLAINTEXT_HOST` setting has no effect.

In certificate mode, external users connect to Nginx over HTTPS/WSS. Before upgrading, verify that Nginx connects to the local `WEB_PORT` and dynamic third-party ports over TLS and that third-party pages open through Nginx. Upgrade or roll back Gateway and its deployment scripts together. To regenerate the configuration, run `agentos.sh restart` if the service is running or `agentos.sh up` if it is stopped.

Other deployment inputs come from nonempty `.env.custom` values, then the installed `.env`,
then deployment defaults. Node addresses, mounts, credentials and Local rootfs metadata
are derived during deployment. The prepare-env step uses these inputs to prepare images
and generate the ADX provider configuration for new users and retained workspaces.

The registry listener and the Gateway registry endpoint share the deployment environment
variable `A2X_REGISTRY_PORT` (default 4003). Apply the same value on the relevant nodes;
restart the registry and Gateway after changing it so both use the new port.

### Tool sandbox images are prepared by the deployment

`TOOL_SANDBOX_IMAGE` selects the deployment tool image; its default is
`swr.cn-southwest-2.myhuaweicloud.com/yuanrong-dev/tool-sandbox:latest`.
During `agentos.sh up`, prepare-env:

1. loads the fixed offline tar `/root/resources/MindAgent-image/<arch>/tool-sandbox_latest.tar` when present;
2. inspects the local Docker image;
3. always runs `docker pull` when absent;
4. exports a Local rootfs and registers it for sandboxd/runsc.

After changing the deployment image, run `up` to prepare it and recreate the affected
tool environments to apply it. Other explicitly selected Agent/user images must already
exist locally; their preparation does not pull from a registry.

```bash
# offline: export on a connected machine -> transfer -> import on the target host
docker save -o tool-sandbox_latest.tar \
  swr.cn-southwest-2.myhuaweicloud.com/yuanrong-dev/tool-sandbox:latest
docker load -i tool-sandbox_latest.tar
```

## Optional business SSH

ADX lifecycle and tool execution do not require SSH keys. If a business component separately provides SSH access, follow its instructions for keys, mounts and permissions; generating keys alone does not enable a platform SSH entry point. Distribute private keys only to nodes that need them, and keep `authorized_keys` and its directory non-writable by group/others.

## Installation artifact sources

`install` reads wheels and binary assets from the package root beside `deploy/`; A4P offline dependencies are under `wheels/a4p/`. ADX uses `adx-release.tar.gz` there; override it with `ADX_RELEASE_TARBALL=/other/path/adx-release.tar.gz bash deploy/agentos.sh install`.
