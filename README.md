## Hi there 👋

### DeepSeek 1214 单机推理

[Agent 接手手册](inference/README.md) · [上架与验收](inference/RUNBOOK.md) · [看板和 API](inference/dashboard/README.md) · [钉钉领 Key 和员工用量](inference/COMPANY.md) · [代码审查](inference/REVIEW.md)

接手本项目的 Agent 请先读 [维护约定](inference/AGENTS.md)，再进入 `inference/`。首次接手先确认当前目录、Git 版本和工作区改动，区分云端开发环境与已授权的目标服务器。

```bash
git status --short --branch
git rev-parse HEAD
cd inference
git submodule status upstream
```

- 在开发环境，按[离线检查](inference/README.md#离线检查)验证两套配置和看板。只想看效果可下载 [index.html](inference/dashboard/index.html)，用浏览器直接打开。
- 在目标服务器，先执行[只读检查](inference/README.md#真机只读检查)，确认已有服务、数据挂载和 GPU 占用，再选择首次安装或维护流程。
- 交接时写明提交、实际执行的检查、未验证项、当前模式和回退方式。不要在报告或 Git 中留下密钥、用户请求和模型分片。
