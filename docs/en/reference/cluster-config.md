# Deployment Configuration Reference

AgentOS configuration has two layers: `deploy/config.yaml` declares the cluster topology; per-module runtime parameters come from module config files or environment variables. This page lists the core items; for the full parameter tables see the [Deployment Guide](../../../deploy/README.zh.md).

## Cluster topology: deploy/config.yaml

`config.yaml` is persisted to `~/.agentos/deploy/config.yaml` on `install`; role derivation (etcd node, master node, VIP holder) is resolved by `deploy/scripts/config.py`. Apply changes through the relevant lifecycle command to render configuration and start services; systemctl restart alone does not guarantee regeneration. init manages etcd/Redis, up manages applications, and topology changes also require migration and data-compatibility checks.

| Field | Description |
|-------|-------------|
| `etcd_nodes` | etcd cluster node IPs (1 node single-machine / 3 nodes HA, odd for raft consensus). Must be real IPs reachable between nodes — etcd's advertise address comes from this field |
| `cluster_nodes` | Concrete IPv4 addresses of all deployment nodes; required and nonempty for the default AFS backend, without duplicates and including the local IP |
| `master_nodes` | Master nodes (1 single-machine / 2 HA). gateway / registry start only on the node holding the VIP |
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
| jiuwenbox | `deploy/jiuwenbox/default-policy.yaml` | policy template (`__JIUWENSWARM_EXTENSIONS_DIR__` replaced at start) |
| agent-runtime | `.env.custom` and `config.yaml` | `PYTHON_VERSION` (default 3.11), tool inputs below, and `trace_otlp_endpoints` for tracing; see the [ADX runtime guide](../../../deploy/agent-runtime/README.adx.zh.md) |
| etcd | env vars | `YR_ETCD_CLIENT_PORT` (default 32379) |
| agent-gateway | env vars | `A2X_REGISTRY_PORT` (default 4003), `A2X_REGISTRY_TLS_*` (mTLS enabled when all three are set) |
| agent-memory (optional) | `/etc/agentos/agent-memory/config.yaml` + env vars | Opt in via `AGENTOS_MODULES` (before `jiuwenswarm`); defaults to `127.0.0.1:8137` (behind a TLS reverse proxy) and `AGENT_MEMORY_AUTH_MODE=required`, with secrets injected via `/etc/agentos/agent-memory/env` (`0600`); KV/grant/delegation/audit persist to SQLite, while 0.2.0 `key_store` and standalone fulltext index are in-memory (re-issue principal keys after restart) |
| jiuwenswarm | `deploy/jiuwenswarm/.env.custom` | see below |

## jiuwenswarm key configuration (.env.custom)

| Variable | Description |
|----------|-------------|
| `MODEL_PROVIDER` / `MODEL_NAME` / `API_BASE` / `API_KEY` | LLM endpoint configuration (`API_KEY`: replace with your own key) |
| `EMBED_MODEL` / `EMBED_API_BASE` / `EMBED_API_KEY` | embedding model endpoint configuration |
| `GATEWAY_HOST` / `GATEWAY_PORT` | Gateway TUI/ACP listen address / port; `0.0.0.0:19001` without an installed value or explicit override |
| `WEB_HOST` / `WEB_PORT` | A single HTTP/WS listener without certificates, defaulting to `0.0.0.0:19000`. With certificates, HTTPS/WSS binds to `127.0.0.1` on the configured `WEB_PORT` |
| `AGENT_GATEWAY_WEB_PLAINTEXT_HOST` | With certificates, legacy clients can use HTTP/WS on the same port. Leave empty for the current node's business IPv4 address (`ADX_NODE_IP`), specify a local IPv4 address or set `off` to disable |
| `WEB_STATIC_HOST` / `WEB_STATIC_PORT` | Optional static Web listener settings, default port 5173; started only by explicitly running Swarm `deploy.sh up web` |
| `ETCD_ENDPOINTS` | Cron etcd endpoints; left empty it is derived from `config.yaml` |
| `TOOL_SANDBOX_ENABLE` / `TOOL_SANDBOX_EXECUTOR` | enable tools / select their runtime; defaults are `true` and `runsc`; historical `docker` selects runsc |
| `TOOL_SANDBOX_IMAGE` | deployment tool image; prepared by `agentos.sh up` as described below |
| `TOOL_SANDBOX_CPU` / `TOOL_SANDBOX_MEMORY` / `TOOL_SANDBOX_IDLE_TIMEOUT` | tool CPU (millicores), memory (MiB), and idle timeout (seconds) |
| `TOOL_SANDBOX_USER` / `TOOL_SANDBOX_GROUP` | tool execution identity |
| `AGENTOS_AGENT_NETWORK_PROFILE` / `TOOL_SANDBOX_NETWORK_PROFILE` | independent AgentServer and tool network profiles; N0/N1/N2, subject to runtime support |
| `AGENTOS_ALLOWED_INTERNAL_ORIGINS` / `TOOL_SANDBOX_ALLOWED_ORIGINS` | extra network origins as JSON arrays |

The legacy endpoint transmits plaintext and does not check TLS client certificates. Restrict access to trusted networks. After upgrading clients, set `AGENT_GATEWAY_WEB_PLAINTEXT_HOST=off` in `~/.agentos/deploy/jiuwenswarm/.env.custom` on each master and restart through AgentOS to regenerate the configuration. This setting ignores previously generated addresses in `.env`. Update probes that target a VIP if it differs from the node IP.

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
