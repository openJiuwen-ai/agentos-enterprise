# AgentOS b050 构建脚本说明

`build/build-v2.sh` 用于打包 AgentOS b050 产品线交付产物。

## 产物清单

输出到 `build/dist/`，client 不区分架构打一个包，server 按 `${ARCH}` 打一个包：

| 产物 | 说明 |
|------|------|
| `AgentOS-Client.tgz` | 客户端 TUI（含全平台 jiuwenswarm_tui，不区分架构；daily/release 同逻辑） |
| `AgentOS-Server-${ARCH}.tgz` | 服务端（`deploy/` + jiuwenswarm + openjiuwen-agent-gateway（拆仓后独立 Gateway 包，随 Core 同方式交付）+ agent-dx + a2x_registry wheels + CredVault 离线包 + 沙箱/凭证路由产物 + 对应架构 etcd/etcdctl） |
| `AgentOS-Buildinfo.tgz` | 各部件构建信息汇总（收集 jiuwenswarm/agent-dx/agent-protocol/credential_router 各 archive 内名字含 buildinfo 关键字的文件，归入 `AgentOS-Buildinfo/` 目录后压缩；保留源文件时间戳，与 AgentOS-Server/Client 同级目录） |

脚本只在 linux 上运行（无交叉编译）。client 包内含 OBS 预编译的全平台 wheel（macosx/win/linux_aarch64/linux_x86_64），server 包仅 linux 平台。

### etcd 随服务端发布包交付

构建机需提供 Python 3。`build_etcd` 按 `ARCH=x86_64` 或 `ARCH=aarch64`（兼容 `amd64`/`arm64` 别名），
从 `deploy/etcd/artifacts.json` 固定的 OBS 地址下载基于上游发布包重新打包的开源 etcd 3.5.24，校验压缩包 SHA256、内部文件 SHA256、manifest 和 ELF 架构后再打包。
构建校验不执行目标架构二进制，因此可聚合与构建机架构不同的预编译产物。

服务端包根目录包含 `etcd-linux-${ARCH}.tar.gz`；其中有 `bin/etcd`、`bin/etcdctl`、LICENSE 和 manifest。
`AgentOS-Buildinfo.tgz` 中的 `etcd-buildinfo.json` 记录所选版本、架构、OBS 来源及校验和。
客户端包不包含 etcd。

`deploy/agentos.sh install` 直接读取同发布包中的 etcd 压缩包，不再联网下载；缺包会明确失败。
可用 `ETCD_ARCHIVE=/path/to/archive.tar.gz` 指定另一份本地包，但仍须通过固定校验。
安装仍校验本机架构及可执行版本，并原子切换 `current`；已有 etcd 数据目录及服务启停流程保持原有行为。

## daily/release 共用 jiuwenswarm/agent-dx/agent-protocol 获取逻辑

两个模式都从 OBS `last_successful_build` 下载 `archive.tar.gz`，取得 ADX 整包、Swarm wheel/部署资产与 Registry wheel。Core/Gateway 使用下文单独的版本输入。

### OBS archive 路径规则

```
jiuwenswarm:     https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/jiuwenswarm/package/<build_type>/<build_target>/last_successful_build/archive.tar.gz
agent-dx:        https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-dx/artifacts/<build_type>/<build_target>/last_successful_build/archive.tar.gz
agent-protocol:  https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-protocol/package/<build_type>/<build_target>/last_successful_build/archive.tar.gz
```

- `<build_type>`/`<daily|release>` = `daily` 或 `release`
- `<build_target>` = `BUILD_TARGET`（由必填参数 `--build-target=` 提供，如 `agentos_b050`）

### archive.tar.gz 内部结构

pack 阶段按此取用：

**jiuwenswarm archive**：
```
archive/jiuwenswarm-*-py3-none-any.whl                        -> server 包（平台无关 wheel）
archive/<x86_64|aarch64>/jiuwenswarm_tui-*.whl                 -> client 包（不区分架构，两个目录下所有 jiuwenswarm_tui wheel 一并打入）
本仓库 deploy/                                               -> Server 包的集群编排与固定 ADX 配置
archive/deploy.tar.gz 中 deploy/yuanrong/                          -> 合入 Server deploy/jiuwenswarm/
```

Swarm archive 当前优先提供 `deploy/yuanrong/` 这一目录名，也接受 `deploy/adx/`；目录内须为 ADX 可用的部署资产，Server 中统一安装到 `deploy/jiuwenswarm/`。


**agent-dx archive**：
```
archive/<x86_64|aarch64>/adx-release.tar.gz   -> server 包（平台相关整包，按 ${ARCH} 取对应架构）
archive/agent-dx_buildinfo                    -> AgentOS-Buildinfo 包（collect_buildinfo 收集）
```

**agent-protocol archive**：
```
archive/a2x_registry-*-py3-none-any.whl   -> server 包（平台无关 wheel，在 archive 根目录）
```

**EROFS 产物**：由独立的 `build_erofs` 获取（`EROFS_ARCHIVE` 本地离线包或 Agent-DX OBS 兜底），
放入 server 包 `erofs/<variant>/erofs.ko`，加载逻辑由 `deploy/erofs.sh` 负责。

**注意**：OBS 按 CPU 架构族归类，jiuwenswarm archive 的 `x86_64/` 目录还含 `win_amd64`、`aarch64/` 还含 `macosx_arm64`。client 包按用户要求不区分架构，两个目录下所有 `jiuwenswarm_tui-*.whl` 一并打入 `AgentOS-Client.tgz`（含 macosx/win/linux_aarch64/linux_x86_64 四平台）。

## daily 与 release

- `BUILD_TYPE` 拼 OBS archive 路径（`daily` vs `release` 段）
- Swarm、ADX、Registry、Conch、credential-router 的 archive 来源均使用该段；Core/Gateway 按显式版本输入获取

## 命令行参数

统一 `--key=value` 形式（不支持位置参数和 `--key value` 空格形式）。

### 常用参数

| 参数 | 说明 |
|------|------|
| `--build-type=` | 必填，`daily` 或 `release` |
| `--build-target=` | 必填，交付产品线分支，拼 OBS archive 路径 |
| `-h, --help` | 显示帮助 |

### 示例

```bash
# 先替换为已发布的版本；两者均必填
export OPENJIUWEN_VERSION='<已发布的Core版本>'
export GATEWAY_VERSION='<已发布的Gateway版本>'

# daily
./build-v2.sh --build-type=daily --build-target=agentos_b050

# release
./build-v2.sh --build-type=release --build-target=agentos_b050

# 指定目标架构 aarch64（x86_64 主机上出 aarch64 产物）
ARCH=aarch64 ./build-v2.sh --build-type=release --build-target=agentos_b050
```

## ARCH 环境变量

`ARCH` 默认取执行机器 `uname -m`，可用环境变量覆盖以指定目标产物架构（如 `ARCH=aarch64`）。

脚本只下载对应 arch 的预编译 wheel 并打包，**无平台编译过程（不是交叉编译）**。client 包不区分架构（含全平台 jiuwenswarm_tui），server 包按 ${ARCH} 一次只出一个 arch；要出另一个 arch 的 server 包，再跑一次（设不同 `ARCH`）。

## 依赖

- 本地目录：`deploy/`（server deploy 来源）
- 工具：`curl` 或 `wget`、GNU `tar`、`python3`；A4P 依赖聚合使用 Python 3.11+ 和 pip（可用 `A4P_BUILD_PYTHON` 指定解释器）；CredVault RPM 重打需要 `rpm2cpio` 和 `cpio`
- 网络：访问 OBS（openjiuwen-ci 和 artifacts.json 中固定的 etcd 来源）

## 构建流程（main 顺序）

1. `clean` — 清空 `build/dist/`（含 downloads 和 staging）。
2. `build_etcd` — 下载并校验目标架构的 etcd。
3. `build_agent_dx` / `build_jiuwenswarm` / `build_agent_gateway` — 获取 ADX、Swarm、Registry archive。
4. `build_a4p_wheels` — 按发布 requirements 聚合 A4P 及目标架构 Python 3.11/3.12/3.13 的离线依赖。
5. `build_conch` — 获取组件 archive；当前步骤不向 Server 包加入 Conch 运行时。
6. `build_erofs` — 获取独立 EROFS 产物，支持本地 `EROFS_ARCHIVE`。
7. `build_credential_router` — 获取目标架构 credential-router 制品。
8. `build_credsvault` — 获取credvault 产物，rpm包形式，build过程中适配成tar包形式。
9. `pack` — 下载指定版本的 Core/Gateway wheel，组装 Client、Server；A4P 依赖放入 Server 的 `wheels/a4p/`。
10. `collect_buildinfo` — 收集组件与 `build/` 顶层的 buildinfo 文件，生成 `AgentOS-Buildinfo.tgz`。

> agent-os 主仓 buildinfo 文件由 CI 流水线单独生成，放 `build/` 目录顶层（不受脚本 `clean` 影响，`clean` 只删 `build/dist/`）。`build-v2.sh` 不生成该文件，仅在 `collect_buildinfo` 阶段模糊匹配 `build/` 下所有含 `buildinfo` 关键字的文件纳入打包。

## Core wheel 交付

Core 版本由环境变量 `OPENJIUWEN_VERSION` 指定（如 `26.3.0.50`），该值原样用于版本目录名与
wheel 文件名，需与 OBS 实际路径一致；未设置时构建直接失败。打包时从以下目录获取
`openjiuwen-<OPENJIUWEN_VERSION>-py3-none-any.whl` 并放入 Server 包：

```text
https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-os/dependencies/agent-core/<OPENJIUWEN_VERSION>/
```

可用 `AGENT_CORE_BASE_URL` 覆盖 `agent-core` 目录。构建不再拉取或编译 Core 源码。

## openjiuwen-agent-gateway wheel 交付（拆仓后的独立 Gateway 包）

gateway 拆仓后 swarm whl 的 `jiuwenswarm-gateway` 入口转发 `agent_gateway.app_gateway:main`，
企业 `--no-deps` 离线安装不解析该钉死依赖，发布包必须显式携带该 wheel。0.1.1 起发行名为
`openjiuwen-agent-gateway`，wheel 实名 `openjiuwen_agent_gateway-*.whl`（与 PyPI 制品一致）。
wheel 参考 Core 的依赖区版本化方式交付，不随组件 archive（last_successful_build）获取：版本由环境变量
`GATEWAY_VERSION` 指定（如 `0.1.1`，未设置时构建直接失败），打包时从以下路径下载
`openjiuwen_agent_gateway-<GATEWAY_VERSION>-py3-none-any.whl` 并放入 Server 包根目录（与 swarm/Core wheel 同级，
路径无 dist 层级）：

```text
https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-os/dependencies/agent-gateway/<GATEWAY_VERSION>/openjiuwen_agent_gateway-<GATEWAY_VERSION>-py3-none-any.whl
```

可用 `GATEWAY_BASE_URL` 覆盖 `agent-gateway` 目录（OBS 组件目录仍为 `agent-gateway`，仅 wheel 文件名
使用发行实名）。版本由构建参数与 Swarm/Openjiuwen Core 显式配对；install 时随 jiuwenswarm 模块一并 `--no-deps` 安装。

Server 打包复用 Swarm 原有的启停、健康检查与手动模板刷新脚本；本仓库仅叠加 `agentos_handler.sh` 的目录、配置和 VIP 接线，历史配置迁移位于 `agent-runtime`。
同时继续接受此前的 ADX 组件归档布局。
