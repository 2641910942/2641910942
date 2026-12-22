# 推理控制台 · DeepSeek-V4.1-Flash-1214

**现在体验**　下载 [index.html](index.html)，用浏览器打开即可。在 GitHub 文件页点右上角的下载按钮。浅色页面左上角有“模拟数据”标记，全程免密。点击“调整参数”，试着改缓存、切双 TP4 或改数字员工配额，再点“模拟应用”。所有数据为示例，刷新即复原。无需安装任何软件或填写任何密钥。

![浅色推理总览，使用模拟数据](preview.png)

![浅色参数页，使用模拟数据](settings.png)

## 真机入口和三份凭据

先按 [上架手册](../RUNBOOK.md) 完成账号、挂载、源码和 `sudo ./ops/install.sh`。在第一次启动 API 前执行以下命令。已运行的机器需在维护窗口排空请求并重启对应的 hf-api，才能启用新采集和员工入口。

```bash
cd /srv/hf/app/inference
sudo ./ops/install-panel.sh
sudo systemctl status hf-panel.service hf-tune.path hfworkers.slice --no-pager
sudo -u hf-panel nvidia-smi -L
```

安装会创建 hf-panel 账号、配置目录、凭据和本机服务。安装器只启动管理面板、参数变更监听器和员工资源组。GPU 权限不足时检查驱动的设备节点属组，只授予采集所需权限。此时还未启动引擎，真机数据缺失属正常情况。按主手册导出核心并启动推理。要启用 Docker 员工，在启动 API 前先执行下文的网络安装。

| 用途 | 默认地址 | 在服务器上的文件 |
|---|---|---|
| 看板管理员 | http://127.0.0.1:8787/ | `/srv/hf/secrets/panel.key`，仅管理员 |
| 应用调用 | http://127.0.0.1:8000/v1 | `/srv/hf/secrets/api.key` |
| Docker 员工 | http://hf-api:18000/v1 | `/srv/hf/secrets/workers.key`，启用员工时生成 |

首次安装各服务时独立生成 32 字节随机密钥，重装保留已有文件。仅在受信任的服务器终端用 `sudo cat /srv/hf/secrets/panel.key` 查看管理密钥，复制到下方隧道对应的真机登录页。模型调用用单独的 API 密钥，模型名固定为 `DeepSeek-V4.1-Flash-1214`。不要把密钥提交 Git、发到对话、写进 URL、粘到演示页或截图中。管理密钥允许中断推理，只交给管理员。

在个人电脑建立 SSH 转发，替换用户名和主机，保持终端运行。

```bash
ssh -N -L 127.0.0.1:8787:127.0.0.1:8787 user@server
```

浏览器打开 [真机登录页](http://127.0.0.1:8787/)。登录只在当前页面内存中持有密钥，刷新或退出后重新登录。要演示可直接点“免密体验模拟看板”或打开 [/demo](http://127.0.0.1:8787/demo)。禁止将管理端口转发至公网。轮换管理密钥时原子替换文件，保持 root:root 0600，再执行 `sudo systemctl restart hf-panel.service`。重启不会撤销已提交的变更。

## 设置 API 地址和 Key

![API 接入和客户端示例，使用模拟数据](access.png)

1. 先启动 1214 服务。通过 SSH 隧道登录管理页，确认数据正常，再选左侧 **API 接入**。演示版只改当前页面，请勿在演示版填写真实凭据。
2. **主机监听地址** 决定网关实际绑定的 IP 与端口。默认 `http://127.0.0.1:8000/v1`。例如在确认端口空闲后改成 `http://127.0.0.1:8100/v1`。允许端口 1024–65535，保留 8787、18000、30000–30002。网关、启动探针和压测脚本都从 `/srv/hf/config/access.json` 读取地址。没有该文件时使用默认地址。
3. 需要局域网访问时，只能输入服务器已有的 10、172.16–31 或 192.168 网段的私有 IPv4，员工网段除外。先在防火墙限制来源，再勾选确认。HTTP 会明文传输密钥和请求，优先使用回环地址配合 SSH、VPN 或受控 TLS 反向代理。面板不会打开防火墙、添加公网映射或修改管理端口。
4. **客户端 HTTPS 地址** 供已配置好域名和证书的用户填写，如 `https://llm.example.com/v1`。它只改变复制的地址和 Python、cURL 示例。留空时使用监听地址。变更监听后还应同步更新 Nginx 的 proxy_pass、SSH 隧道目的端和应用配置。
5. **更换密钥** 留空沿用原值。推荐点“生成新 Key”，或输入 32–128 位高强度随机字符串，允许英文字母、数字、连字符和下划线。先复制到密码管理器再勾选确认。面板可显示新草稿，提交后只显示当前指纹。不要使用管理密钥或员工密钥。主 API 同时只有一个有效主密钥，轮换后需要更新使用它的客户端。
6. 暂停上游请求，点“检查并应用”，核对变更后确认。“已提交”表示请求入队。地址或 Key 变更会排空并重启网关，确认新进程接管新地址及密钥、模型 ID 与鉴权正确且流式请求成功后，才显示 **主机已生效**。失败会尝试恢复并探测旧地址和密钥。接入配置跨 TP8 和双 TP4 共用，切换模式和正常重启后仍有效。
7. 点“测试连接”会对**当前主机网关**执行模型、鉴权和真实短推理测试，消耗少量 token。该测试不访问可选 HTTPS 别名。客户端在可信终端配置环境变量 `OPENAI_API_KEY`，从页面复制 Python 或 cURL 示例再验证一次。经代理访问时应从客户端验证 TLS 和完整路径。

例如主机改用 8100 后，在个人电脑另开终端建立推理隧道，客户端填写 `http://127.0.0.1:8100/v1`。

```bash
ssh -N -L 127.0.0.1:8100:127.0.0.1:8100 user@server
```

若从旧版升级，先备份配置和凭据，确认无在途请求、无未完成的变更。在维护窗口更新已审核的代码，重新运行 `sudo ./ops/install-panel.sh` 加载新的 systemd 权限，重启 hf-panel.service 和当前模式的 hf-api@tp8.service 或 hf-api@tp4.service。此时不需要重启引擎。确认 `hf-tune.path` 正常，接入页已出现主机地址和密钥指纹，再测试连接。核对真实监听可用 `sudo ss -ltnp`，核对模式可用 `sudo systemctl status hf-api@tp8 hf-engine@tp8`，双 TP4 对应替换为 tp4。

## 读懂数据

- 每 5 秒采集一次，SQLite 保留最近 24 小时。吞吐趋势可选 5 分钟、1 小时、24 小时。图表和 CSV 使用相同的时间分组，速度、连接数和命中率取组内平均值。CSV 第六列 `generated_tokens_total` 为组内累计生成量的最大值。要估算区间新增量，取首尾累计值之差。暂停只冻结当前浏览器的刷新。
- 当前连接统计网关 TCP 连接，含空闲长连接。在途统计正在处理的聊天请求。连接明细按网关直接看到的 IP 聚合，可筛选。SSH、反向代理和 NAT 可能只显示本机或代理地址。不会信任客户端自报来源。最近约 512 个来源和活跃连接写入网关快照，重启后重计。历史数据库不保存 IP、提示词、响应正文或密钥。
- 两个 TP4 分别采集并求和。Prefill 统计实际预填的 token，排除复用和填充。Decode 用引擎已提交 token 计数差除以时间。累计生成量包含首次采样时引擎已有计数及探针流量，随后按端口累加，检测到计数回退则重新起算增量。采集间断或重启会有误差，不用于计费。首次采样、计数重置、缺少指标时相应值显示“—”。
- GPU KV 以引擎的逻辑 token 容量和可用量计算。主机前缀缓存按已驻留记录字节和配置上限显示。前缀命中率为各端口命中总数除以查询总数。GPU 表取自 nvidia-smi，内存来自 /proc/meminfo 和员工 cgroup。估算余量和实时可用内存会有差别。

## 改参数和恢复

真机登录后点“模型参数”。先确认两个实例组的核心都已导出并验收，再切换模式。每次只提交选中的模式及共享员工配额。默认 TP8 主机前缀缓存 1024 GiB，双 TP4 每组 384 GiB。按 32 GiB 调整，最低 64 GiB。显存预留每卡 1–8 GiB，步进 0.5 GiB，过低可能 OOM。支持均衡或吞吐优先调度。GPU KV 容量由引擎启动时分配。

| 改动 | 生效方式 |
|---|---|
| 模式、主机缓存、显存预留、调度 | 排空并重启推理引擎和 API，运行缓存清空 |
| 主机监听地址、主 API Key、员工并发 | 排空并重启 API，保留引擎和 KV 缓存 |
| 客户端 HTTPS 地址 | 只更新客户端示例，不重启服务 |
| 员工 CPU、内存 | 更新整个员工组的配额，核对 cgroup 实际值，降低内存前至少留 2 GiB 余量 |

先暂停上游任务，核对页面的变更清单、预计剩余内存和停机影响，再确认。后端检查允许修改的字段、模式、旧配置、余量和服务状态。重启引擎前会检查目标核心。重启网关或引擎前会探测旧服务，再暂停接入，最多等 90 秒排空。启动后验证各后端和带密钥的 SSE。重启引擎后还会核对真实进程的端口、主机缓存上限、每卡显存预留和调度策略。单击应用后页面会自动恢复刷新。失败时尝试恢复旧参数和原运行模式。重启或切换不会自动改开机默认模式。停电或回滚失败需要人工恢复。

维护期间 `/srv/hf/config/drain` 存在，页头显示“维护中”，变更按钮禁用。新聊天请求返回 503，面板拒绝新变更并返回 409。控制程序会保留手动创建的标记。如果持续看到维护提示，先核对下列状态和日志。

```bash
sudo systemctl status hf-panel hf-tune.path hf-tune.service --no-pager
sudo journalctl -u hf-panel -u hf-tune.service -n 80 --no-pager
sudo systemctl show hfworkers.slice -p MemoryCurrent -p MemoryMax -p CPUQuotaPerSecUSec
```

检查 /srv/hf/config 下的 settings.json、access.json、workers.conf、result.json 和 drain 标志。未做过变更时使用 [默认参数](../settings.py)。若维护进程异常中断，先停止变更监听、确认没有操作在进行，保留配置和任务文件，核对两个模式的服务状态，按主手册恢复已验证的配置和服务。确认在途任务已处理后再清除残留排空标志、过期请求和过期运行状态，重新启动监听。系统重启后默认手动运行 `sudo systemctl start hfworkers.slice hf-tune.path hf-panel.service`，先验证数据盘和系统单元的启动顺序再考虑自启。

## 接入 Docker 数字员工

要求 rootful Docker Engine、Compose v2、systemd cgroup v2，未启用 userns-remap。先检查 VPN、路由、Docker 网络与 172.30.121.0/24 无冲突。新主机按 Docker 安装版本将 Docker 数据根、独立 containerd 镜像存储及员工业务卷规划到 /srv/hf 下，例如 docker、containerd 和 workers 子目录。用 docker info、containerd config dump 和 findmnt 核对实际路径。安装器不迁移已有 Docker 数据，也不覆盖主机守护进程配置。不要在数据盘未挂载时启动这些服务。

```bash
cd /srv/hf/app/inference
sudo docker info
ip route
sudo docker network ls
sudo ./workers/install.sh
# 按主手册启动 1214 并通过 API 探测后执行
sudo env HF_API_GID="$(id -g hf-api)" docker compose -f workers/compose.yaml run --rm probe
```

预期输出 `1214 worker API and SSE OK`，并在连接明细中看到来自私有网桥的容器 IP。若失败检查 br-hf-workers、API 日志、网桥到主机 18000 端口的防火墙规则和密钥组权限，不要开放外网或授予容器特权。员工网桥入口仅接受员工密钥。密钥轮换后需重启 API 并重建使用旧文件挂载的容器。

[Compose 文件](../workers/compose.yaml) 提供接入探针和通用限制。具体员工应用镜像由业务选定。沿用 x-worker 的 cgroup_parent、私有网络和只读密钥挂载，应用从 WORKER_KEY_FILE 读出令牌，传入 OpenAI SDK 的 api_key。默认无 GPU、无外网、无宿主机 Docker socket。按需另行配置受控出口。仅给应用挂载其自己的工作目录，不能挂载整个数据盘。独立容器示例上限 4 GiB、2 核，整组硬上限 32 GiB、软阈值 24 GiB、CPU 时间相当于 16 个逻辑核，员工共享 8 路请求且计入总 32 路。配额不预分配内存，也不约束未加入该组的容器。上线用 docker inspect 和 systemd-cgls 核对实际父组。
