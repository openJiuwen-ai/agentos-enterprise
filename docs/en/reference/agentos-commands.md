# agentos Command Reference

`deploy/agentos.sh` is the unified deployment entry point; it orchestrates components in the order declared by the `MODULES` array. Currently registered modules: `etcd`, `workspace-storage` / `afs` (one storage backend), `jiuwenbox`, `agent-runtime`, `redis`, `agent-gateway`, `jiuwenswarm`, `skillscan`, [system-mcp-server](../how-to/system-mcp-server.md).

## Lifecycle

Three pairs of inverse operations, nested like brackets:

```
install  ↔  uninstall     install/uninstall wheels and binaries (outermost)
  init   ↔  deinit        bootstrap / stop etcd + Redis (middle, preserves data)
    up   ↔  down          start/stop application services (innermost, repeatable)
```

Teardown naturally runs in reverse: `down → deinit → uninstall`.

## Commands

```bash
bash deploy/agentos.sh <COMMAND> [OPTIONS]
```

| Command | Description |
|---------|-------------|
| `install` | Install all component wheels on this machine (no services started; deploy dir persisted to `~/.agentos/`) |
| `init` | Start etcd + Redis through their independent scripts (skipped on nodes without the corresponding role). Existing etcd data is preserved for smooth upgrades; to wipe data completely, run `./etcd.sh clean` explicitly |
| `up` | Deploy all application components in declaration order (checks etcd / Redis reachability first; prompts to run `init` if unreachable) |
| `down` | Stop all application components in reverse order (etcd / Redis untouched) |
| `restart` | Restart all application components (down then up; no init / deinit) |
| `status` | Query the running state of all components (read-only probe, includes etcd / Redis; exit code 0 = all running/stopped, 1 = any failed) |
| `deinit` | Stop Redis + etcd and remove their units through the independent scripts, preserving data |
| `check` / `preflight` | Read-only certificate deployment checks; currently not full security or functional acceptance |
| `migrate` | Run from a fresh package: autofs-nfs migrates data before down; AFS adopts in place and only runtime configuration is migrated |
| `create-user <username>` | Create user home and template; --force deletes and recreates, requiring a separate data-impact decision |
| `uninstall` | Remove installed component assets according to their hooks, retaining documented data/binary directories. **Must use the same Python environment as install (default python3.11, must be in PATH)**; failed hooks are summarized and return nonzero. With `--clean`, also stop etcd/Redis and purge local etcd, Redis, AFS metadata and workspace data (`autofs-nfs` purges the workspace-storage data root), and clear AFS outlet egress residue (`/home/agentos/users`, only when unmounted); interactive confirmation, `--yes` skips it, run on every node of a multi-node deployment |

## Options

| Option | Description |
|--------|-------------|
| `--clean` | Supported by `uninstall` only: after uninstalling, purge local data (etcd `/var/lib/agentos/etcd`, Redis `/var/lib/agentos/redis`, AFS metadata/TLS/token and workspace `/home/agentos/.users`; `autofs-nfs` purges the workspace-storage data root), and clear AFS outlet egress residue (`/home/agentos/users`, only when unmounted); logs are preserved. Data is preserved when omitted |
| `-y`, `--yes` | Supported by `uninstall --clean` only: skip interactive confirmation (required by non-interactive scripts) |
| `--ip IP` | Local non-loopback node IPv4 address for role selection and node configuration; listener and advertise addresses still follow their component settings. When `cluster.cluster_nodes` is configured, it must belong to that list. Otherwise it must be locally owned and non-unspecified. May be placed before or after the command |
| `--etcd-inherit-node IP` | Supported by `init` only. On a multi-node upgrade or scale-out, specifies the node IP that holds the old etcd data (must be in `etcd_nodes`); pass the same value on every etcd node. When omitted, the previous behaviour is unchanged: nodes with a data directory recover with `existing`, and empty nodes bootstrap with `new` |
| `-h`, `--help` | Show help |

`cluster.cluster_nodes` is optional, but an AFS deployment requires a non-empty list of unique concrete non-loopback IPv4 addresses, and the local IP must belong to it; `--ip` cannot replace this field. When it is omitted and `--ip` is unset, query IPv4 routes to `master_nodes` followed by `etcd_nodes` and select the first locally owned, non-loopback, non-unspecified `src` address. These control-node lists provide route destinations; a worker's source address need not appear in them. If no suitable route source exists, check the peer routes or specify `--ip`. With `cluster_nodes` configured, automatic selection remains restricted to the intersection of that list and local interface addresses.

## Common environment variables

| Variable | Description | Default |
|----------|-------------|---------|
| `AGENTOS_STORAGE_BACKEND` | Workspace storage backend: `afs` / `autofs-nfs` | `afs` |
| `AFS_META_STORE` | AFS Meta backend. The default uses `${AFS_DATA_ROOT}/meta` on the first master. Set `etcd` explicitly to keep using etcd on upgrade. Switching backends does not migrate metadata. | `local-file` |
| `PYTHON_VERSION` | Python version | `3.11` |
| `ADX_RELEASE_TARBALL` | Offline ADX archive | adx-release.tar.gz beside deploy |
| `AGENTOS_MODULES` | Explicit install/up modules and phase order | Derived from storage backend |

## Tracing configuration

The shared input is top-level trace_otlp_endpoints in the persisted ~/.agentos/deploy/config.yaml. Run up to regenerate configuration and start affected services. Editing package templates and editing the persisted copy are different operations; inspect preservation rules before reinstalling.

```yaml
trace_otlp_endpoints: ["10.0.0.1:4317"]
# trace_otlp_endpoints: []  # disable
```

```bash
bash deploy/agentos.sh up
```

Use host:port. Current deployment injects the first address; additional entries do not provide automatic failover. Python components use OTLP/gRPC. ADX converts to OTLP/HTTP and maps 4317 to 4318. Enable the corresponding Collector protocols and ensure reachability from sandbox Execd; host-only localhost is unsuitable.

up synchronizes relevant templates and existing-user trace fields; running Agents need restarting. With ADX shutdown_mode=preserve, existing Environments/sandboxes need recreation to change sandbox tracing. Collector reachability and actual span reception require separate validation.

## etcd.sh subcommands

`deploy/etcd.sh` independently manages the etcd unit lifecycle (`agentos.sh`'s `init` / `deinit` delegate to it):

| Subcommand | Description |
|------------|-------------|
| `up` | Generate and start `agentos-etcd.service` (skipped on non-etcd nodes) |
| `down` | Stop and remove the unit (data in `/var/lib/agentos/etcd` preserved) |
| `status` | Report systemd state + client port connectivity (N/A on non-etcd nodes) |
| `check` | Probe etcd cluster reachability (passes if TCP connects to any etcd_node's client port) |
| `clean` | Wipe the etcd data directory after interactive confirmation; -y / --yes skips confirmation |

| Env variable | Description | Default |
|--------------|-------------|---------|
| `YR_ETCD_CLIENT_PORT` | etcd client port | `32379` |
| `YR_HEALTH_CHECK_RETRIES` | up health-check retries | `30` |
