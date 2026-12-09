# How to Add a Deployment Module

`deploy/agentos.sh` follows a "module registration + hook functions + scheduling engine" architecture (background in [Deployment Architecture Explained](../explanation/architecture.md)). Add hooks and register each phase order; changes introducing new phases or global prerequisites must also inspect the scheduler.

## Step 1: Create the module directory and module.sh

Create `<module>/` under `deploy/`, add a `module.sh` implementing the hook functions:

```bash
# deploy/mymodule/module.sh

# deploy/start (called in declaration order on up / restart)
mymodule_up() {
    bash "${SCRIPT_DIR}/mymodule/deploy_mymodule.sh" up "$@"
}

# stop (called in reverse order on down / restart)
mymodule_down() {
    bash "${SCRIPT_DIR}/mymodule/deploy_mymodule.sh" down "$@"
}

# install the whl package (called on install)
mymodule_install() {
    local -a wheels=()
    local wheel
    for wheel in "${AGENTOS_ROOT}"/mymodule-*.whl; do
        [ -f "${wheel}" ] && wheels+=("${wheel}")
    done
    if [ "${#wheels[@]}" -ne 1 ]; then
        echo "Expected exactly one mymodule wheel, found ${#wheels[@]}" >&2
        return 1
    fi
    "python${PYTHON_VERSION}" -m pip install "${wheels[0]}" --quiet
}

# uninstall the whl package (called in reverse order on uninstall)
mymodule_uninstall() {
    "python${PYTHON_VERSION}" -m pip uninstall -y mymodule
}

# read-only status probe (optional; output format: mymodule|<service>|<state>|<detail>)
mymodule_status() {
    local state=stopped
    if systemctl is-active --quiet mymodule.service; then
        state=running
    elif systemctl is-failed --quiet mymodule.service; then
        state=failed
    fi
    echo "mymodule|mymodule.service|${state}|systemd"
}
```

## Step 2: Register in the MODULES array

Edit the arrays in the selected storage-backend branch of `deploy/agentos.sh`, checking startup and installation separately. Default AFS example:

```bash
MODULES=("etcd" "afs" "jiuwenbox" "agent-runtime" "redis" "agent-gateway" "jiuwenswarm" "mymodule")
INSTALL_MODULES=("etcd" "jiuwenbox" "agent-runtime" "afs" "redis" "agent-gateway" "jiuwenswarm" "mymodule")
```

`up` uses MODULES and `install` uses INSTALL_MODULES; down and uninstall reverse their respective arrays. AFS installation requires ADX templates already unpacked, but startup must precede ADX, so the arrays deliberately differ. autofs-nfs still uses workspace-storage. Explicit AGENTOS_MODULES overrides both arrays, making phase dependencies the caller's responsibility. etcd/redis participate only in install/uninstall; init/deinit manage their services.

## Hook function reference

| Hook | When called | Args | Purpose |
|-------|-------------|------|---------|
| `<module>_up` | `up` / `restart`, MODULES order | extra args passed through | start the service |
| `<module>_down` | `down` / `restart`, in reverse | extra args passed through | stop the service |
| `<module>_install` | `install`, INSTALL_MODULES order | passed through | pip-install the whl locally |
| `<module>_uninstall` | `uninstall`, reverse INSTALL_MODULES | passed through | pip-uninstall the whl locally |
| `<module>_status` | `status`, in order | none | read-only probe; state ∈ running / stopped / failed / disabled / N/A |

Missing hooks warn and skip; missing status hooks produce a placeholder. A skipped required capability is not acceptance: failed install/up hooks abort, whereas down/uninstall continue teardown and summarize failures. restart is an overall down/up; the main entry does not directly dispatch module restart hooks.

## Available global variables

Usable directly in `module.sh` (defined by `agentos.sh` before sourcing):

| Variable | Description |
|----------|-------------|
| `SCRIPT_DIR` | Absolute path of `deploy/` |
| `AGENTOS_ROOT` | Absolute path of the agentos root (where whl packages are looked up) |
| `PYTHON_VERSION` | Selected Python version (default 3.11) |
| `BIND_IP` | Local IP given via `--ip` (multi-NIC); empty means each component auto-detects |
| `info` / `success` / `warning` / `error` | logging functions |

## Naming conventions

- Module names: lowercase letters + digits + hyphens (e.g. `agent-gateway`)
- Hook function names: `<module-name>_<hook>`, hook ∈ up / down / install / uninstall / status
- Internal functions inside `module.sh` should be prefixed with `_` (e.g. `_mymodule_helper`) to avoid name collisions

For the full template and existing module implementations, see [deploy/README.zh.md](../../../deploy/README.zh.md) and `deploy/*/module.sh`.
