# 1214 单机推理 · Agent 接手手册

仅部署 `DeepSeek-V4.1-Flash-1214`。目标机为 Ubuntu Server 24.04 LTS、双路 EPYC 9755、1536 GiB 内存和 8 张 RTX PRO 6000D。两种模式共享原始权重，各有独立导出核心，同一时刻运行一种模式。

**公司使用**　员工通过钉钉登录公司站点的 `/staff/`，领取个人 API Key 并查看自己的用量。管理员在「员工与配额」设置每人并发、空闲共享、加权轮转和异常阈值。默认每人基础 4 路、含借用最多 16 路、排队 16 个。见[部署和验收](../../admin/README.md)。

**新机并发策略**　TP8 默认导出 64 路核心，双 TP4 仍为每组 16 路。网关根据目标、引擎槽位和 GPU KV 余量决定放行数，队列最多 128 个。64 路是短请求的测试上限。长请求保留 1M 窗口，实际同时执行数须在目标机测量。已部署旧版请先看[核心选择和升级](RUNBOOK.md#核心选择和升级)。

**接入前检查**　短请求请按实际需要显式填写 `max_completion_tokens` 或 `max_tokens`。省略时按 1M 完整窗口预留 KV，实际并发会下降。网关不自动重发推理 POST。遇到 502 或流式中断，请先核实任务状态。看板切换失败时参考[恢复流程](RUNBOOK.md#看板切换失败的恢复流程)。

**接手顺序**　先读 [维护约定](../../AGENTS.md)，核对 [已知风险与审查范围](REVIEW.md)，再按下表选择入口。除特殊说明外，命令均在仓库根目录执行。实机仓库根为 `/src`，管理端位于 `/src/admin`，本模型位于 `/src/llm/deepseek1214`。

| 收到的任务 | 从哪里开始 | 如何确认完成 |
|---|---|---|
| 全员接入 | [钉钉登录、个人 Key 与用量](../../admin/README.md) | 两名员工分别登录，验证用量隔离、配额回执、限流和撤销 |
| 查看看板 | 下载 [index.html](../../admin/dashboard/index.html)，免密打开 | 页面显示“模拟数据”，刷新后恢复默认值 |
| 审查或改代码 | [离线检查](#离线检查)和[代码入口](#代码入口) | 两套配方和回归测试通过，说明未覆盖的真机行为 |
| 新机部署 | [真机只读检查](#真机只读检查) → [上架手册](RUNBOOK.md) 第 1–5 节 | 权重与核心通过校验，正确鉴权和 SSE 均通过 |
| 已有服务的调参、改地址或换 Key | [看板与 API 手册](../../admin/dashboard/README.md) | 核对操作结果、当前入口和一次实际客户端请求 |
| 接入 Harness 或 Agent | [动态并发与排队](../../admin/dashboard/README.md#动态并发与排队) | 保留 1M 上下文，核对读超时、429 重试和工具去重 |
| 选择 TP8 或双 TP4 | [基准与验收](RUNBOOK.md#6-用同一台机器选模式) | 同机同负载测冷暖、并发、p95 和稳定性，保留脱敏结果 |
| 失败恢复 | [维护与恢复](#维护与恢复) | 旧配置可读，原模式和鉴权探测恢复，确认没有残留维护任务 |

## 0.7.11 兼容范围

[源码清单](sources.py)固定 NVIDIA 发布版、改名后的 Blackwell Recipes 与定制 FlashInfer。站点补丁存放在 [patches](patches/)，保持 86KD 子模块只读。每次导出前校验检出的版本和补丁结果。切换前检查核心回执里的来源、补丁摘要、导出参数及卡序。更换构建输入后需要重新导出。

双 TP4 的标准核心和实验性 DCP 核心各自独立。每组均为 16 路，DCP 在组内分片，两个实例之间不共享缓存。TP8 保留 32、48、64 路。见 [DCP 验收步骤](RUNBOOK.md#可选的双-tp4-dcp-验收)。

## 离线检查

在已检出本仓库的开发环境使用 Python 3.12。只初始化固定的 `upstream` 子模块，保留本地修改。权重目录仅记录版本，分片由真机脚本下载，切勿递归拉取全部子模块。

```bash
git submodule update --init -- llm/deepseek1214/upstream
./llm/deepseek1214/start-tp8.sh --plan
./llm/deepseek1214/start-tp4.sh --plan
python3.12 -B -m unittest discover -s tests -v
```

计划应显示相同的 1214 名称和 1 个 TP8 或 2 个 TP4 实例。首次校验配方时需要访问 GitHub 拉取固定源码。以下命令使用开发机缓存，跳过大体积 CUDA 子模块，不启动 GPU 服务。已有缓存与固定版本不符时先检查改动，再换空目录。

```bash
src="${XDG_CACHE_HOME:-$HOME/.cache}/hf-1214-v0.7.11/src"
python3.12 -B -m llm.deepseek1214.sources "$src" --audit-only
for capacity in 32 48 64; do
  python3.12 -B -m llm.deepseek1214.prepare validate tp8 --capacity "$capacity" --src "$src" || exit 1
  ./llm/deepseek1214/start-tp8.sh --plan "$capacity" || exit 1
done
python3.12 -B -m llm.deepseek1214.prepare validate tp4 --no-dcp --src "$src"
./llm/deepseek1214/start-tp4.sh --plan --dcp
```

校验使用模拟 SM120 做 Ignition 容量规划。DCP 预览只核对命令和文件名，完整解析需服务器的 b12x 环境。四组标准校验都应返回 `deepseek-ai/DeepSeek-V4.1-Flash-1214` 与 [固定提交](weights/README.md)，并显示 TP8 的 32、48、64 路和 TP4 单实例的 16 路。已安装 Playwright 和 Chromium 时运行 `python3.12 -B tests/ui_check.py`。更多静态检查和上游测试见 [复测命令](REVIEW.md#可重复检查和边界)。测试中的网关使用临时端口，模型、systemd 和显卡由测试环境模拟。

## 真机只读检查

先核对授权连接和目标主机。下列命令只读，适用于首次上架或接管已有实例。未安装服务时某些命令可能没有输出。

```bash
cat /etc/os-release
mountpoint /src && findmnt /src && df -h /src
lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS,MODEL
numactl --hardware
nvidia-smi -L
nvidia-smi topo -m
nvidia-smi --query-compute-apps=pid,used_memory --format=csv
systemctl list-units --all 'hf-*' 'hfworkers.slice'
ss -ltn
```

1. 未确认数据盘已正确挂载，或主机已有任务时，先查明情况。不要在系统盘创建第二份模型、清盘、重置 Git 或抢占 GPU。
2. **新机**按 [上架手册](RUNBOOK.md) 顺序核验拓扑与驱动、准备账号和目录、构建、下载校验、空机导出，再启动与探测。专用 [Docker 员工](../../admin/dashboard/README.md#接入-docker-数字员工) 在首次启动网关前配置。若没有跨组 P2P，先验证本地四卡组，不强行开启 P2P。
3. **已有服务**先核对实际提交、服务状态、已导出的核心和现有配置。保留权限与可恢复备份。只执行当前任务需要的步骤。停生产、改驱动或公开端口前按 [维护约定](../../AGENTS.md) 核对授权。

## 运行和验收

在完成安装和导出、GPU 空闲且没有运行中实例时，优先验证 TP8。已有服务只执行对应的状态检查与已授权的探测。探测会产生真实推理请求。

```bash
cd /src
sudo ./llm/deepseek1214/start-tp8.sh --start
sudo ./llm/deepseek1214/start-tp8.sh --status
sudo -u hf-api python3 -B -m admin.probe tp8
```

- 默认 API 为 `http://127.0.0.1:8000/v1`，管理端口为 8787。主机探针、管理员、客户端和员工凭据应分开保管，按 [登录与接入说明](../../admin/dashboard/README.md) 建 SSH 隧道，禁止把密钥写入聊天、命令参数、截图和仓库。
- “已提交”只表示入队。变更后等待主机验证，检查实际监听、模型列表、未授权访问返回 401 和流式结束标志。HTTPS 别名只用于客户端示例，反向代理需要单独验收。
- 通过观察期再决定开机模式。汇报中注明提交、验收时间、所选模式与理由、负载、实测数据、回退版本、未通过项和下一步。报告放在 `/src/llm/deepseek1214/results/`，不要把模拟指标用于容量承诺。

给应用或 Agent 分配凭据时，在 [API 接入 → 客户端 Key](../../admin/dashboard/README.md#客户端-key-热重载) 中为每个应用新增独立 Key。客户端 Key 和主 Key 都支持在线轮换，无需停止推理。只改密钥无需重启网关，改监听地址仍需排空并重启网关。

## 维护与恢复

| 场景 | 处理方法 |
|---|---|
| 切换模式 | 在已授权的维护窗口确认另一份核心可用。命令行切换前先暂停新任务并排空请求，按目标模式选择 `sudo ./llm/deepseek1214/start-tp4.sh --switch` 或 `sudo ./llm/deepseek1214/start-tp8.sh --switch` |
| 停止服务 | 仅对当前运行模式使用对应脚本的 `--stop`。切换、停止或重启引擎会清空运行缓存 |
| 变更失败 | 先读 `/src/admin/data/config/result.json`、`/src/llm/deepseek1214/logs/`、`/src/admin/data/logs/` 和 `journalctl -u hf-tune.service`，确认实际运行模式。按 [故障恢复](RUNBOOK.md#7-运行和恢复) 复核原服务和核心，重新执行对应探针 |
| 维护标记残留 | 核对 `hf-tune.path`、`hf-tune.service` 和 `/src/admin/data/config/drain` 的来源。先确认没有维护任务，再按 [面板恢复步骤](../../admin/dashboard/README.md#改参数和恢复) 处理 |

`--start` 不主动关闭另一模式。命令行切换失败时会尝试恢复原模式，退出码 1 表示切换失败，2 可能表示恢复也失败。首次启动没有回滚对象。切换不会修改开机选择。

## 代码入口

| 修改方向 | 文件 |
|---|---|
| 固定源码、权重和导出 | [sources.py](sources.py)、[prepare.py](prepare.py)、[权重说明](weights/README.md) |
| 硬件检查、内存预算和运行 | [runtime.py](runtime.py)、[settings.py](../../admin/settings.py)、[ops/control.sh](ops/control.sh) |
| 接入地址、鉴权与流式探测 | [access.py](../../admin/access.py)、[client_keys.py](../../admin/client_keys.py)、[gateway.py](../../admin/gateway.py)、[probe.py](../../admin/probe.py) |
| 动态放行和排队 | [admission.py](../../admin/admission.py)、[引擎指标](engine_metrics.py)、[队列测试](../../tests/test_admission.py) |
| 指标、交互与主机控制 | [traffic.py](../../admin/traffic.py)、[panel.py](../../admin/panel.py)、[dashboard/index.html](../../admin/dashboard/index.html)、[apply_settings.py](../../admin/apply_settings.py) |
| 服务和容器 | [模型服务](ops)、[管理服务](../../admin/ops)、[workers](../../admin/workers)、[回归测试](../../tests) |

## 机器预算与模式选择

默认 Docker 数字员工组共享 32 GiB 内存、16 个逻辑核的 CPU 时间和 8 路推理并发。以下余量基于 1536 GiB 名义容量，实际以每个 NUMA 节点的可用内存和压力测试为准。

| 项目 | [TP8](start-tp8.sh) | [双 TP4](start-tp4.sh) |
|---|---|---|
| 实例和端口 | 1 × 8 卡，30000 | 2 × 4 卡，30001、30002 |
| CPU 和内存 | 两节点交错分配 | 每实例绑本地四卡和内存 |
| 新机并发上限（KV 不足时动态降低） | 64 | 16 + 16 |
| 主机前缀缓存 | 1024 GiB，共享 | 384 GiB × 2，分离 |
| 扣除 32 GiB 员工后的名义余量 | 243.2 GiB | 302.4 GiB |
| 每卡预留 | 4.5 GiB | 2 GiB |
| Prefill 分块、视觉并发 | 16384、8 | 4096、每组 4 |
| 注意力行切分、专家尺度 | 开、native | 关、CSF |
| DSpark 草稿数、验证预算 | 7、240 | 7、每组 80 |
| 主要成本 | 每层集合通信要跨更多卡 | 重复加载权重，缓存要保持路由亲和 |

[![1214 推理控制台模拟数据](../../admin/dashboard/preview.png)](../../admin/dashboard/README.md)

[看板手册](../../admin/dashboard/README.md) · [参数截图](../../admin/dashboard/settings.png) · [API 接入截图](../../admin/dashboard/access.png)
