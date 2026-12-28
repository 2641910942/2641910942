# 单机推理与多模型控制台

[Material Design 3 控制台](inference/dashboard/README.md#material-design-3-界面) · [下载离线演示](inference/dashboard/index.html)

这台服务器的硬件配置固定为双路 EPYC 9755、1536 GiB 内存和 8 张 RTX PRO 6000D。原有 DeepSeek 1214 服务继续使用 TP8 或双 TP4。面板还可接入本机已部署的其他模型。

- [体验控制台](inference/dashboard/index.html)　下载后直接打开，切换示例模型可查看两种管理范围。
- [接入其他模型](inference/dashboard/README.md#接入其他模型)　按[清单样例](inference/dashboard/models.example.json)填写实际模型 ID 和本机端口。附加服务可查看状态、主机资源和接入示例，支持按模型查看 vLLM 吞吐趋势。
- [部署与调参](inference/RUNBOOK.md)　自动导出、启动、调参和回退只用于已验证的 1214 配方。切换面板视图不会切换推理流量或重启模型。

## 维护入口

[Agent 接手手册](inference/README.md) · [上架与验收](inference/RUNBOOK.md) · [看板和 API](inference/dashboard/README.md) · [代码审查](inference/REVIEW.md)

接手本项目的 Agent 请先读 [维护约定](inference/AGENTS.md)，再进入 `inference/`。首次接手先确认当前目录、Git 版本和工作区改动，区分云端开发环境与已授权的目标服务器。

```bash
git status --short --branch
git rev-parse HEAD
cd inference
git submodule status upstream
```

- 在开发环境，按[离线检查](inference/README.md#离线检查)验证两套配置和看板。
- 在目标服务器，先执行[只读检查](inference/README.md#真机只读检查)，确认已有服务、数据挂载和 GPU 占用，再选择首次安装或维护流程。
- 交接时写明提交、实际执行的检查、未验证项、当前模式和回退方式。不要在报告或 Git 中留下密钥、用户请求和模型分片。
