# 代码审查和基准可信度

审查对象是 [hyperflare_86kd 固定提交](https://github.com/a775828b-dot/hyperflare_86kd/tree/ad77e8e28bba2f11c418becb9e89009a6d82ab3e)。范围包括部署、配方、内存预算、路由与基准脚本、原始 JSON，及相关引擎和补丁接口。没有审计完整依赖树、CUDA 内核数值或服务器固件。上游没有随该提交提供独立的顶层 LICENSE。采用 Git 引用、独立适配层，不将上游代码重新授权。正式运营前确认上游工程使用权、模型许可、第三方授权及适用的服务条款。

## 重要发现和处置

| 优先级 | 依据 | 风险和处置 |
|---|---|---|
| 上线前必须处理 | upstream/hyperflare_86kd/recipe.py 和 recipe_tp8.py 中的 checkpoints[0] | 原始两套包装器均依赖第一个 checkpoint。TP8 改别名和 served_model_name 并不能证明来源改变。实际实例化原版本得到旧权重来源。当前 prepare.py 用新增 1214 的 Recipes 提交，以仓库名和完整 revision 取唯一项，重新绑定两个配方，限制模型列表、请求和探测结果。 |
| 上线前必须处理 | upstream/deploy/standalone_4x2_router.py 中的 ApiKeyAuthorizer、main、/health | 默认可绑定所有地址，鉴权可选，空密钥或密钥列表为空可能放行。原健康接口返回 200 时后端仍可能离线。gateway.py 强制私有密钥、默认回环监听、接口白名单，probe.py 逐个直查实例并做鉴权、SSE 和结束标志检查。 |
| 上线前必须处理 | upstream/deploy/start-hyperflare-tp8.sh 第 27–45 行 | 默认主机 2228 GiB、前缀缓存 1728 GiB、48 并发。按预算需 1964.8 GiB，超出本机 1536 GiB。默认 mem_guard 信任输入容量。本站按节点读取内存，取实际总量和空闲加可回收文件页估算的较小值，用较小节点约束交错分配。 |
| 高 | upstream/deploy/patches/hyperflare-recipes-sm120-pcie.patch | README 指定的 07fa087d 已包含 d727f9d 的 dense_epilogues 修复，整份补丁实际应用失败。对 0146d370，双 TP4 只引入 mhc_overlap 改动；TP8 独立应用 n64 补丁。两份 Recipes 隔离，独立验证补丁目标树。 |
| 高 | upstream/deploy/export-*.sh 末尾，engine/ignition/cli/serve.py | 从固定绝对路径猜 cache entry，解析失败可退出 0。本站使用引擎明确的 Exported cache entry 输出，检查数量、目录、产物大小，成功后写版本、参数、时间、长度与 SHA-256。启动检查记录和时间大小，完整哈希在验收和维护窗口复查。 |
| 高 | upstream/deploy/start-hyperflare-4x2.sh，hyperflare_86kd/ram_offload.py | GPU 命令失败可被当作 0，双模式默认锁不一致，生成参数默认绕过平台性能检查。本站使用同一维护锁、拒绝异常读数和忙卡、按 PCI 地址和节点组卡、保留医生检查。锁不约束其他账户启动的作业，需专用主机。 |
| 高 | engine/pyproject.toml 的 tool.uv.sources | 直接 editable 解析会跟踪 FlashInfer main，与本地源码冲突，已实测到 uv 报 conflicting URLs。本站独立锁定 prepare 依赖和本地源码，再单独以 --no-sources --no-deps 安装 Ignition。Rust 使用引擎的 Cargo.lock。 |
| 中 | upstream/deploy/tf500_dual_proxy.py 中的 _over、acquire | max_inflight 负责分流，当所有后端繁忙时不构成硬上限。网关在健康实例中先筛选仍有请求额度和 KV 预算的端口，再按前缀亲和路由。新机 TP8 最高 64 路，双 TP4 每组最高 16 路，有界等候，超过容量或超时返回 429。 |
| 中 | upstream/hyperflare_86kd/recipe_tp8.py 中的 _extend_rank_table，TP8 weights 补丁 | 8 路成本表复用其他 rank 的估计，288→320 改动涉及权重、尺度和 scratch，不能仅凭填零证明所有输出相同。实机记录峰值显存和每卡 KV，使用同一权重对照验证工具、视觉、长文、采样和参考答案。 |
| 中 | upstream/bench/run_matrix_hf4x2.py 和 run_matrix_tp8.py | 两阶段使用相同输入，先预填再测热缓存解码。4+4 基准可直连实例，TP8 可经网关。部署决策使用同一网关同一请求集。 |

## TP8 并发与切换复核

- 固定版 Ignition 的 `components/capacity.py` 将单实例并发上限定为 64。按上游 `export-ds41-tp8.sh` 和 `start-hyperflare-tp8.sh` 的分档设置推测解码。本站[规格表](settings.py)同时用于导出、启动和变更验收。32、48、64 路均通过固定版 1214 配方解析。48、64 路都会把部分请求存储向上补齐到 64，实机需要重新测显存和 KV。
- 旧流程在停掉原服务后才校验导出参数。现在切换前先核对核心记录、版本、文件大小和修改时间、导出参数及卡序。此时允许当前服务占用 GPU，正式启动仍要检查空闲。快速检查不代替 `prepare.py verify` 的完整 SHA-256 校验。
- 旧流程在新引擎启动失败时短暂移除暂停标记，状态文件写入出错也可能中断回退。现在恢复期间沿用同一标记，状态写入失败仍尝试恢复。已恢复接入后若 SSE 探针失败，会再次暂停并尝试回退。磁盘耗尽、断电和旧核心损坏仍可能需要人工恢复。

## 资源预算复核

- TP8 的主机内存预算为 188.8 + 1024 + 48 = **1260.8 GiB**，名义剩余 275.2 GiB，预扣员工 32 GiB 后剩 **243.2 GiB**。为容纳 1 TiB 主机前缀缓存，将 TP8 最低余量由 256 调为 192 GiB。双 TP4 每节点为 188.8 + 384 + 28 = **600.8 GiB**，按 768 GiB 剩 167.2 GiB，预扣员工总额后全机剩 **302.4 GiB**，每节点至少保留 128 GiB。双 TP4 采用两份独立的主机缓存，无法在该保留量下分配每组 512 GiB。以上估算不保证页表、锁页、驱动、文件缓存和临时峰值一定可容纳。
- 按原配方的 306,557,453,640 字节设备权重预算，TP8 均分约 35.69 GiB/卡；TP4 的 CSF 预算 298,063,988,040 字节，均分约 69.40 GiB/卡。仅是权重量级，真实 rank 不均分，还有补齐、草稿、CUDA Graph、通信、视觉和工作区。正式容量用启动日志和持续负载实测确定。8 × 84 GB 的标称合计不能作为一块可任意分配的显存。
- TP8 在 6000D 上可优先利用更多每卡余量做统一 KV；双 TP4 可以避开每步跨插槽同步。若两机型测试结果不同，不可把差异全部归因于并行方式。TP8 上游报告明确写的是双 EPYC 9K65、8 张 PRO 5000、PCIe SYS，无交换芯片；路线图中双 PEX89144 的描述属于另一份预测。

## 数据核对

在 [原始数据目录](upstream/bench/reports) 直接读取 JSON 并复核完成数、错误、分批标记和口径。以下为作者记录，不属于本机验收结果。

| 文件 | 核实到的记录 | 解读 |
|---|---|---|
| matrix-hf4x2-v3-48of48.json | 48 项均记录 ok，两阶段均完成；64K×16 冷预填合计 68,056 tok/s，8K×32 热生成合计 3249.5 tok/s | 6000D 上的另一模型版本，CPU 也不同 |
| matrix-tp8-rtx5000-48of48.json | 48 项均记录 ok，两阶段均完成；128K×1 热生成 751 tok/s，冷首字中位 1.684 s；8K×32 热生成 3228 tok/s | 对应 PRO 5000，热命中 100%，不代表任意会话 |
| 两组 1Mx32 | 均标记 two_phase_multiwave，waves=[16,16] | 只证明两批各 16 路，不能推断同时 32 路 |
| tp8_c48_1512g_mtp240_20261217.json | 512K×48 命中 45.83%，生成合计 120 tok/s，热首字中位约 193 秒；单路 48.9 tok/s，README 对应格为 90.2 | 数据和文档有差异。128K×48 的窗口速率 JSON 为 3216.9，README 为 3081.7。暂不作为生产承诺 |

这些数据可供提出假设。仓库内的 JSON、图表和截图不能独立证明测试机器、模型权重或精度。最关键的复验是把两套模式固定在同一台 6000D、同一 1214 权重、相同 API 与负载上。精度测试不要只检查返回非空；近零采样不保证位级确定性。

## 管理面和员工隔离

- 管理面使用独立的本机端口、Unix 用户和 systemd 凭据。静态演示页面直接生成示例值。管理 API 要求 Bearer 密钥，参数交给单独的 systemd 一次性服务再次验证，服务只接受固定模式、参数区间和命令。浏览器不能指定命令、主机、挂载或模型路径。保护 root 持有的代码、单元、配置和密钥目录。面板账号可请求服务重启，应将它视为敏感运维账号。
- 员工入口要求独立密钥和私有网桥，受员工和全局两级并发限制。容器禁止使用 host 网络、GPU、特权模式和 Docker socket。员工网络内的 HTTP 适用于同机可信应用，禁止将未审核的容器加入该网桥。资源组只限制加入的成员，CPU 配额不等于物理核隔离。
- 在真机验证修改前后 memory.max、cpu.max、流式完成标志、来源 IP 和错误率。模拟回滚只能检验逻辑分支。断电、持续 OOM、权限异常、旧核心损坏等均可能需要手动恢复。先在隔离的维护窗口演练。

### 接入设置的验证边界

1. 网关与探针共用 access.json。主机地址限回环或真实网卡上的 RFC 1918 IPv4，拒绝通配、公网、专用网桥和冲突端口。外部 HTTPS 别名只用于复制示例。管理端不向任意客户端提供的网址发送密钥。启用内网 HTTP 时上层必须提供可信传输和访问控制。
2. 管理页面只回传既有密钥的 SHA-256 前 12 个十六进制字符。新 Key 在提交时经管理隧道进入面板，在 Linux 同一网络命名空间内用单次抽象 Unix socket 交给 UID 0 的控制程序，60 秒未领取即关闭。任务 JSON 只含交接标识，生效凭据以原子替换方式写入专用文件。安装者需保护面板和控制单元的执行权限。
3. 网关变更验证新进程的启动时间、地址、密钥指纹、并发上限与授权 SSE。模型变更额外从 systemd MainPID 的子进程命令行验证各实例端口、前缀缓存、显存预留和调度参数。内存上限和命令行校验无法证明缓存已经填满，仍需观察实测驻留量。
4. 浏览器联调用真实 HTTP 面板和网关、更换监听端口、验证旧密钥失效并注入探测故障。引擎、systemd、控制程序的特权身份和进程树为测试替身。真机须再验收操作系统权限、并发排空、监听范围、重启持久性和失败恢复。

## 看板与变更流程复核

| 风险 | 已修改的行为 | 回归检查 |
|---|---|---|
| 控制程序退出时无条件删除排空标记，可能提前结束手动维护 | 面板和控制程序分别检查维护状态。控制程序独占创建标记，退出时核对文件身份。网关先登记在途请求再检查标记 | [维护测试](tests/test_panel.py)覆盖已有标记、标记被替换、异常退出、聊天 503 和变更 409 |
| 接入和模型设置各有一套重启与恢复逻辑，容易漏掉验证步骤 | [控制程序](apply_settings.py)共用排空、启动验证、恢复和复测流程。只改员工配额时不重启推理，保留配额实测检查 | [接入测试](tests/test_access.py)和[调参测试](tests/test_panel.py)注入失败并核对旧配置 |
| 配置写入方式不一致，写入失败可能残留临时文件 | [共用写入函数](settings.py)先设置权限再原子替换。配置和凭据保留文件同步，仅每秒更新的可重建网关快照跳过同步 | 模拟替换失败，核对原文件和临时目录 |
| 直接累加速率会使累计曲线随采样间隔变化 | [采集端](panel.py)按累计计数生成历史点，曲线与 CSV 共用同一列 | 检查采样持久化、计数重置和浏览器导出列 |

上架后在维护窗口验证长请求排空和断电恢复。进程突然中断时可能留下维护标记，按[恢复步骤](dashboard/README.md#改参数和恢复)核对现场后再处理。

## 动态并发的估算边界

[调度器](admission.py)使用固定窗口 1,048,576。预估每次请求的 KV 占用时按 JSON 字节数加上消息开销和输出预算，最高按一个完整窗口计。输出取两个 max token 字段中较大的正整数，缺省计 8192。原请求原样转发。此估算用于放行，不能作为分词计量、账单或对上下文合法性的判断。中文转义、工具、图片、大输出和前缀复用均会造成偏差。

每个端口的放行上限同时受配置和 `active_requests + free_request_slots` 限制。等待 GPU 完成取消的槽位不能复用。缺失槽位指标或 KV 遥测过期时，TP8 新增请求按最高 32 路控制，不中断已放行的请求。

每个端口独立取 GPU KV 总量的 80%，TP8 另设 24 个完整窗口上限，双 TP4 每端口最多 8 个。扣除该端口已放行请求的预算。再以空闲页和可能回收的缓存页之和为约束，最多计入总容量，保留总量的 10%，扣除采样开始后新放行的请求。两种算法取较小的可用量。缓存页是否能及时回收取决于引擎。没有有效指标或上次采样已超过 6 秒时，预算降至 TP8 最多 16 个窗口、TP4 每端口最多 4 个，仍受最近已知总量的 80% 限制。以上是保守的初始策略，无法保证实机不发生抢占或 OOM。1 TiB 主机前缀缓存不计入 GPU 活跃 KV。

[回归测试](tests/test_admission.py)覆盖独立端口预算、长短请求混合、排队优先级、断开、维护、超时和 SSE 透传。上架后还需以真实长短文本回放校准估值，检查排队时间、首字 p95、缓存回收、可用显存、错误率和重试次数。受控回放中若长任务一直等不到足够余量，先降低总并发再复测。

在云端用回环地址、模拟推理后端和合成 KV 指标，让 64 个请求同时在途。短请求下 TP8 放行 64 个、等候 0 个，双 TP4 放行 32 个、等候 32 个。每个请求按 1M 预留时，TP8 放行 24 个、等候 40 个，双 TP4 放行 16 个、等候 48 个。四组均收到 64 份完整 SSE。另以临时证书和 Nginx 1.26.3 验证短请求的 64 路 HTTPS 转发。此处的 1M 由输出预算触发，未发送百万 Token 文本，不能据此推算推理速度。

## 可重复检查和边界

```bash
cd /srv/hf/app/inference
python3 -B -m unittest discover -s tests -v
for script in *.sh ops/*.sh workers/*.sh; do bash -n "$script" || exit 1; done
sudo systemd-analyze verify ops/*.service ops/*.path workers/hfworkers.slice
HF_API_GID="$(id -g hf-api)" docker compose -f workers/compose.yaml config --quiet
sudo -u hf -H /srv/hf/data/build/.venv/bin/python -B -m pytest -p no:cacheprovider -q upstream/tests
sudo -u hf -H /srv/hf/data/build/.venv/bin/python -B prepare.py validate tp4
for capacity in 32 48 64; do
  sudo -u hf -H /srv/hf/data/build/.venv/bin/python -B prepare.py validate tp8 --capacity "$capacity" || exit 1
done
```

云端已检查两套源码补丁可应用与重复验证、真实 Ignition 配方参数解析、uv 锁文件解析与安装预演、ShellCheck、systemd 用户模式静态检查、上游单测和本站离线测试。切换测试模拟 systemctl、runuser 和探针；网关测试使用本地 HTTP 模拟推理后端。云端是无目标 GPU 的 Debian 环境，未执行 Ubuntu 系统服务启动、完整 CUDA/Rust 构建、真实 1214 下载、模型导出、生产 HTTPS、真实推理或吞吐复测。系统级 systemd 验证需要真机管理员权限。上架后按手册逐项验证。

可选浏览器回归测试在装有 Python Playwright 和 Chromium 的开发机执行 `python3 -B tests/ui_check.py`。测试覆盖浅色桌面与手机、根目录免密预览、模拟切换、预算拦截、CSV、IP 搜索、真机登录分支和提交配置到临时目录。不会操作生产服务。Docker 测试检查 Compose 解析，并用模拟后端运行探针代码。实际网桥、cgroup 限制和 GPU 采集仍需真机验收。
