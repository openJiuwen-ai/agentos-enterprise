# 平台测试

## 测试地图

`tests/ut/test_*.py` 覆盖配置、部署钩子、TLS、存储、ADX 等平台行为，混合 pytest 与 unittest。现有 `tests/ut/test_build.sh` 和 `tests/st/test_pipeline.sh` 仍引用已退役的 v1 构建入口；应由 CIE 迁移到 v2 后再恢复执行。`.agents/tests/` 验证工程文档工具。

## AI 编程后的基础门槛

[客户端基础用例](st/client_basic_smoke.md)维护 C01（无项目）和 C02（创建项目后）两条真实端到端链路：登录、上传 `123` 的 `1.txt`、真实工具追加 `456`、客户端下载并核对 6 字节 `123456`。各自区分本地 L 与一体机 R，独立记录执行位置和结果。

AI 完成影响运行行为的代码修改后，先运行受影响的 UT / 集成测试，再在包含候选改动的实际环境执行这些基础用例，另补针对改动的专项验证。默认验证全部受支持模式；限定模式须说明依据。缺少 Client、模型或环境时明确报告阻塞 / 未执行，不能用 mock 或 API / RPC 探针替代通过，也不能以另一模式的成功抵消失败。纯文档修改可注明无需运行。该用例当前为真实客户端操作规范，尚未接入自动化 CI。

## 实际入口与限制

```bash
python3 -m pytest tests/ut/test_deploy_hooks.py -q  # 定向示例
python3 -m pytest tests/ut -q                     # 依赖和隔离条件满足后跑 Python 回归
python3 -m unittest discover -s .agents/tests -v
python3 .agents/scripts/manage_docs.py --check
```

使用 Linux/WSL 独立 Python 环境，按用例安装 pytest、PyYAML 和其他实际依赖；部分用例还依赖 Bash、OpenSSL、ip 等工具。先检查测试副作用，缺依赖或条件时说明未执行范围，不将跳过等同通过。

`ci/run_ci.sh` 调用的 Shell UT/ST 仍针对已退役的 v1 构建脚本，需由 CIE 迁移到当前 v2 入口；迁移前不要运行该 CI 入口。它也不收集 Python UT。构建会清空 `build/dist/` 并访问制品/依赖源。涉及 CI 入口迁移的变更与 CIE 协同；其他变更按实际影响选择验证，不将旧入口失效理解为不维护或不运行所有用例。

## 行为铁律

用临时目录和受控子进程验证真实输出、退出码及副作用。隔离 HOME、systemd、网络、运行路径、证书和数据；不碰真实 /opt/adx、/var/lib/agentos 或用户工作空间。涉及这些路径时先核实用例已有隔离措施。mock UT 不能证明真实挂载、重启恢复或 TLS 端到端可用。

新增用例跟随当前测试布局，覆盖行为而不是复制实现字符串。发布验收须另列真实环境、架构、安装包及组件版本、正常/失败/升级恢复场景。
