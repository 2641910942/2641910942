# 公司模型推理与管理

服务器将本仓库直接检出到 `/src`。共用的管理程序放在 `/src/admin`，每个模型在 `/src/llm` 下有独立目录。当前只启用 `DeepSeek-V4.1-Flash-1214`，支持单机 TP8 和双 TP4。

```text
/src/
├── admin/
│   ├── dashboard/             管理看板、员工领 Key 和个人用量页
│   ├── ops/                   服务安装、网关、看板、钉钉、反向代理
│   ├── workers/               可选的 Docker 数字员工配置
│   ├── *.py                   鉴权、配额、调度、统计和主机管理
│   └── data/                  密钥、员工库、策略、网关配置和日志
├── llm/
│   └── deepseek1214/
│       ├── start-tp4.sh       双 TP4 入口
│       ├── start-tp8.sh       TP8 入口
│       ├── ops/、*.py          编译、导出、推理、模型参数和引擎服务
│       ├── upstream/          只读的固定版本上游代码
│       ├── weights/           权重版本引用与校验说明
│       ├── data/              权重分片、缓存、编译环境、导出核心
│       └── config/、logs/、results/  部署参数、引擎日志、验收记录
└── tests/                     跨目录集成测试
```

`data/`、模型配置和日志在实机安装时创建，由 Git 忽略。代码和服务脚本由 root 管理。不要在生产检出目录执行 `git clean -x`，这会清除被忽略的运行数据。

## Hyperflare 0.7.11 候选版本

当前升级分支以 `main` 的 [f1df816](https://github.com/2641910942/2641910942/commit/f1df8160f6417ccc7adbeffa15554a88075eb166) 为回退基线。硬件、1214 权重和默认并发保持原值。引擎、Recipes、FlashInfer 与站点补丁组成一套构建输入。旧核心需要保留给旧版，候选版本单独构建并重新导出。双 TP4 新增可选的 DCP 四卡分片，默认关闭。

- [架构审查和待验风险](llm/deepseek1214/REVIEW.md#hyperflare-0711-架构复核)列出版本、补丁、看板和回滚边界。
- 首次部署先阅读[上架手册](llm/deepseek1214/RUNBOOK.md)。现有服务升级先执行[版本隔离与回退](llm/deepseek1214/RUNBOOK.md#版本隔离与回退)。通过 GitHub Actions 后仍要在目标机验收两套核心。

## 操作入口

已有 1214 普通权重目录时，先按[手工导入说明](llm/deepseek1214/weights/README.md)核验再导出。已有员工数据的服务器升级前，先按[授权数据升级](admin/README.md#授权数据升级)核对已停用名单和配套备份。

| 任务 | 从这里开始 |
|---|---|
| 新服务器上架 | [Agent 维护约定](AGENTS.md) → [1214 接手手册](llm/deepseek1214/README.md) → [Ubuntu 24.04 部署和验收](llm/deepseek1214/RUNBOOK.md) |
| 权重位置和离线核验 | [权重手册](llm/deepseek1214/weights/README.md)，实机入口为 `/src/llm/deepseek1214/data/models/DeepSeek-V4.1-Flash-1214` |
| 登录管理端、改模型参数和 API 地址 | [看板操作](admin/dashboard/README.md) · [免密模拟页](admin/dashboard/index.html) |
| 钉钉、员工个人 Key 和用量 | [企业接入](admin/README.md) · [管理员预览](admin/dashboard/company.png) · [员工预览](admin/dashboard/personal.png) |
| 开发检查与恢复 | [离线校验](llm/deepseek1214/README.md#离线检查) · [审查记录](llm/deepseek1214/REVIEW.md) · [服务恢复](llm/deepseek1214/RUNBOOK.md#7-运行和恢复) |

在仓库根目录验证，无需下载实际权重或启动 GPU。

```bash
git status --short --branch
git rev-parse HEAD
git submodule update --init -- llm/deepseek1214/upstream
./llm/deepseek1214/start-tp8.sh --plan
./llm/deepseek1214/start-tp4.sh --plan
python3.12 -B -m unittest discover -s tests -v
```

## 新增模型

在 `/src/llm/<模型目录名>/` 新建独立包，例如 `/src/llm/model_b/`。每个包管理自己的权重版本、模型参数、引擎、端口、服务单元、启动脚本、工作目录和日志。复制模板时跳过数据、身份文件、缓存和编译结果。不要复制管理看板或密钥库。共用 API 鉴权、员工身份、调度和用量仍由 `admin/` 负责。

当前网关和面板按 1214 显式接入，创建新目录不会自动运行模型、占用显卡或对员工开放。接入新模型时还需登记模型名和后端，验证 API 路由、GPU 资源互斥、参数校验及服务启停。不要让管理程序自动执行新目录里的代码。

## 旧布局迁移

新机直接按上架手册安装。以前按 `/srv/hf` 布局部署过的主机，先确认旧服务、挂载点、账号 HOME 和备份，暂停入口并在已授权的维护窗口排空任务。保留原代码和数据，先在独立位置验证新目录。切勿直接在存放旧数据的盘根检出、递归改属主或覆盖已有 systemd 链接。

| 旧位置，相对于 `/srv/hf` | 新位置 |
|---|---|
| `app/inference/` | 在 `/src` 检出已审核的新版本 |
| `secrets/`、`company/`、`panel/` | `/src/admin/data/` 下对应目录，按原权限恢复凭据、策略和 SQLite 一致备份 |
| `config/access.json`、`config/workers.conf`、TLS 和网关配置 | `/src/admin/data/` 下对应位置，复核代理内的证书和服务路径 |
| `config/settings.json` | `/src/llm/deepseek1214/config/settings.json` |
| `data/`、`results/` | `/src/llm/deepseek1214/` 下对应目录，保留签名和模型缓存 |
| `logs/` | 网关日志归 `admin/data/logs/`，引擎日志归 `llm/deepseek1214/logs/` |

迁移时保留备份中的回滚文件和待办状态供核对，不重放旧请求或复制过期快照。将 hf 的 HOME 切换到新模型数据目录，检查权重入口和缓存中的绝对链接，重建含旧路径的虚拟环境，验证权重与核心。备份并核对旧服务单元链接和资源组 drop-in 后再重新安装。容器存储按 Docker 迁移流程单独处理。验证新路径、权限、密钥撤销状态、SSE、管理端和员工登录后再恢复流量。若验收失败，保持入口关闭并恢复配套旧版本和授权状态。
