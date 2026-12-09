# 集成与依赖边界

- 主仓维护构建与部署装配；业务行为和子组件内部契约在对应子仓维护。跨仓任务分别记录候选版本及验证结果。
- `.gitmodules` 维护路径、URL 和跟踪提示；gitlink 才是主仓固定的源码 commit。不自动执行 submodule update，不用未初始化目录推断组件缺失。
- OBS `last_successful_build` 是可移动的制品入口。发布验证须读取实际 Buildinfo、包元数据、架构及适用校验，不能假定与本地子模块相同；没有证据时标为待核对。
- 当前运行链路以 ADX 部署为准，gateway 独立交付，registry 由 agent-protocol 提供；构建入口是 `build/build-v2.sh`。
- 集群拓扑、公共 tracing 与证书输入归 deploy/config.yaml；组件运行配置由部署渲染层转换。变更需说明输入优先级、持久化时机和已有配置兼容，避免多个写入者互相覆盖。
- AFS install 依赖 ADX 解包模板；AFS up 必须先于消费工作空间的 ADX。install 和 up 不能机械共用顺序。
