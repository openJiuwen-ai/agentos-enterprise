# How to Build AgentOS Packages

This guide shows how to produce the distributable `AgentOS-Client.tgz` and `AgentOS-Server-<arch>.tgz` with the scripts shipped in this repository. The build host does not need the deployment target environment. It needs Linux, Bash 4.3+, download/archive tools and Python 3; A4P dependency aggregation additionally needs Python 3.11+, pip and access to dependency sources. See the build guide.

## Build commands

All options use `--key=value`. Select published Core/Gateway artifacts and replace the example placeholders before execution:

```bash
# Published versions; neither input has a default
export OPENJIUWEN_VERSION='<published-core-version>'
export GATEWAY_VERSION='<published-gateway-version>'

# daily
./build/build-v2.sh --build-type=daily --build-target=agentos_b050

# release
./build/build-v2.sh --build-type=release --build-target=agentos_b050

# produce aarch64 artifacts on an x86_64 host
ARCH=aarch64 ./build/build-v2.sh --build-type=release --build-target=agentos_b050
```

| Option | Description |
|--------|-------------|
| `--build-type=` | Required, `daily` or `release` |
| `--build-target=` | Required delivery product-line branch (OBS archive directory), e.g. `agentos_b050` |
| `ARCH` env var | Target architecture, defaults to `uname -m` |
| `OPENJIUWEN_VERSION` / `GATEWAY_VERSION` | Required published Core / standalone Gateway wheel versions |
| `A4P_BUILD_PYTHON` | Python 3.11+ for A4P packaging, default python3.11 |

## Artifacts

Artifacts land in `build/dist/` (git-ignored):

| Artifact | Contents |
|----------|----------|
| `AgentOS-Client.tgz` | All-platform jiuwenswarm_tui wheels (macOS / Windows / Linux x86_64 / aarch64) |
| `AgentOS-Server-<arch>.tgz` | Server-side whl / rpm packages + the `deploy/` scripts |
| `AgentOS-Buildinfo.tgz` | Aggregated per-component build info for version tracing |

## FAQ

- **`curl: (18) transfer closed` while downloading large files**: check networking and OBS reachability before rerunning the build.
- **Retrying after an interrupted build**: every build first clears `build/dist/`; leftover `.part` temp files can be deleted manually.

For the full parameter list, OBS path rules, and artifact directory layout, see [build/README.zh.md](../../../build/README.zh.md) and [build/README-v2.zh.md](../../../build/README-v2.zh.md).
