# Deployment Architecture Explained

This page describes the current ADX integration, artifact sources and deployment phase boundaries.

## Where AgentOS sits in the openJiuwen ecosystem

AgentOS Enterprise owns platform assembly, artifact aggregation and deployment. Component internals are maintained in their respective repositories.

| Component | Source location | Current responsibility |
|---|---|---|
| ADX | `agent-runtime/agent-dx/` | Distributed execution: Coordinator, API/Ingress, node adxlet/Relay and sandbox control |
| agent-gateway | `agent-gateway/` | Standalone gateway: channel/protocol ingress, authentication and Agent routing |
| jiuwenswarm | `jiuwenswarm/` | AgentServer, agents, Web/TUI and application deployment assets |
| agent-protocol | `agent-protocol/` | Agent protocols and A2X registry |
| agent-core | `agent-core/` | Agent SDK and kernel capabilities |
| Conch | `conch/` | Explicitly enabled optional tool sandbox backend; current Server packages omit its runtime artifacts |

`.gitmodules` describes source locations and origins; gitlinks pin exact source commits. OBS `last_successful_build` is a moving artifact entry point. Check component Buildinfo and package metadata separately: source gitlinks alone do not establish the build revision of delivered artifacts.

## Build and distribution model

The current b050 line uses `build/build-v2.sh` to aggregate Swarm, ADX, registry and other archives, download explicitly versioned Core and standalone Gateway wheels, and add deployment scripts and architecture-specific etcd/EROFS assets. It produces `AgentOS-Client.tgz` with all-platform TUI wheels, `AgentOS-Server-<arch>.tgz` and `AgentOS-Buildinfo.tgz`.

See the [build guide](../how-to/build-package.md) for required version inputs and the [v2 guide](../../../build/README-v2.zh.md) for package structure.

## Module registration and phase order

`agentos.sh` owns global preflight, persistence, migration and lifecycle orchestration, delegating most component operations to `deploy/<module>/module.sh` hooks.

- Default AFS up order follows `etcd afs jiuwenbox agent-runtime redis agent-gateway jiuwenswarm`, excluding etcd/redis from application scheduling. Install order is `etcd jiuwenbox agent-runtime afs redis agent-gateway jiuwenswarm`.
- AFS installation needs templates/binaries unpacked by ADX first, while startup needs AFS workspace access before ADX consumers. `INSTALL_MODULES` and `MODULES` are deliberately separate.
- `autofs-nfs` must be selected explicitly; workspace-storage remains its active backend. MooseFS is retained only for legacy cleanup.
- down reverses MODULES; uninstall reverses INSTALL_MODULES. Explicit AGENTOS_MODULES overrides both, leaving phase dependencies to the caller.
- etcd/redis modules participate only in install/uninstall; init/deinit manage their services independently. Conch is excluded by default and requires separately prepared runtime artifacts when enabled.

See [adding a module](../how-to/add-deploy-module.md) for hooks and extension rules.

## Lifecycle and failure semantics

install installs wheels/binaries and persists deployment assets. init starts etcd/Redis while preserving data. up checks prerequisites and starts applications. down stops applications while retaining etcd/Redis; deinit stops Redis/etcd in reverse order and preserves data. Data deletion is a separate clean operation.

Hook failures abort install/up with a visible error. down/uninstall continue remaining teardown hooks and summarize failures. check/status are read-only probes, not functional acceptance. Strict certificate mode refuses invalid material without a plaintext fallback; see the [deployment guide](../../../deploy/README.zh.md).

## ingress VIP and role determination

Cluster configuration determines ADX control-plane and node roles. Gateway/registry/Web ingress assembly uses VIP ownership. Operators or external mechanisms must provide VIP binding, reachability and failover; this script does not elect a VIP owner.

Node selection, listen and advertise addresses serve different purposes and do not share one universal fallback. Local addresses are checked against `--ip`, cluster_nodes and routes/interfaces; default AFS requires a complete cluster_nodes list. See the [configuration reference](../reference/cluster-config.md).

## Deployment configuration persistence

install copies deploy from a freshly extracted package into `~/.agentos/deploy/` for subsequent lifecycle operations. Use the relevant lifecycle command to regenerate affected configuration after editing the persisted copy; systemctl restart does not apply every field. Reinstall synchronizes deployment assets again, so inspect preservation rules before changing existing settings.

`trace_otlp_endpoints` is the shared tracing input. ADX uses OTLP/HTTP and maps 4317 to 4318; see the [command reference](../reference/agentos-commands.md) for existing-sandbox behavior.
