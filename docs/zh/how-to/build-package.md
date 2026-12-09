# 如何构建 AgentOS 安装包

本指南介绍用仓库自带脚本产出可分发的 `AgentOS-Client.tgz` 与 `AgentOS-Server-<arch>.tgz`。构建机无需部署目标环境，需要 Linux、Bash 4.3+、下载/归档工具及 Python 3；A4P 离线依赖聚合还需 Python 3.11+、pip 和联网取依赖，详见构建说明。

## 构建命令

参数统一 `--key=value` 形式。Core/Gateway 版本必须选择已经发布的制品，示例占位值执行前须替换：

```bash
# 已发布的版本值，不存在默认值
export OPENJIUWEN_VERSION='<已发布的Core版本>'
export GATEWAY_VERSION='<已发布的Gateway版本>'

# daily
./build/build-v2.sh --build-type=daily --build-target=agentos_b050

# release
./build/build-v2.sh --build-type=release --build-target=agentos_b050

# 在 x86_64 机器上出 aarch64 产物
ARCH=aarch64 ./build/build-v2.sh --build-type=release --build-target=agentos_b050
```

| 参数 | 说明 |
|------|------|
| `--build-type=` | 必填，`daily` 或 `release` |
| `--build-target=` | 必填，交付产品线分支（OBS 归档目录），如 `agentos_b050` |
| `ARCH` 环境变量 | 目标架构，默认取本机 `uname -m` |
| `OPENJIUWEN_VERSION` / `GATEWAY_VERSION` | 必填，已发布的 Core / 独立 Gateway wheel 版本 |
| `A4P_BUILD_PYTHON` | A4P 打包使用的 Python 3.11+，默认 python3.11 |

## 产物

产物位于 `build/dist/`（已加入 .gitignore）：

| 产物 | 内容 |
|------|------|
| `AgentOS-Client.tgz` | 全平台 jiuwenswarm_tui wheel（macOS / Windows / Linux x86_64 / aarch64） |
| `AgentOS-Server-<arch>.tgz` | 服务端 whl / rpm + `deploy/` 部署脚本 |
| `AgentOS-Buildinfo.tgz` | 各部件构建信息汇总，用于版本追溯 |

## 常见问题

- **下载大文件报 `curl: (18) transfer closed`**：检查网络及 OBS 可达性后重新运行构建。
- **中途中断后重试**：脚本每次构建先清空 `build/dist/`；残留的 `.part` 临时文件可手动删除。

完整参数、OBS 路径规则与产物目录结构见 [build/README.zh.md](../../../build/README.zh.md) 与 [build/README-v2.zh.md](../../../build/README-v2.zh.md)。
