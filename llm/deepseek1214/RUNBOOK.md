# Ubuntu 24.04 LTS 上架与验收手册

适用裸机。按顺序执行，每一步成功后进入下一步。首先确认是目标主机且没有生产任务。下文使用标准 Ubuntu sudo 管理员账户。所有项目数据归在 `/src`，系统驱动、系统包、Linux 账号、系统日志与服务管理器入口遵从操作系统路径。

## 1. 验收硬件，决定先测哪套

按采购配置预期双路 AMD EPYC 9755，256 个物理核心、开启 SMT 后 512 线程，24 × 64 GiB DDR5，8 × RTX PRO 6000D 84 GB。核对 6U 准系统的实际机型后缀、主板、GPU 背板与线缆，向供应商索要 PCIe 框图。照片无法证明安装了哪种交换芯片，CPU 型号也无法说明 GPU 间链路。报价中 DDR5-6400 为条子标称速率，检查实际训练速率和两路各 12 通道对称插法。

```bash
cat /etc/os-release
uname -r
lscpu
sudo dmidecode -t system -t baseboard -t memory
lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS,MODEL
cat /proc/mdstat
ip -br link
sudo apt-get update
sudo apt-get install -y git ca-certificates openssl python3.12 python3.12-dev python3.12-venv \
  build-essential cmake ninja-build pkg-config nasm protobuf-compiler libssl-dev liburing-dev \
  numactl pciutils nvme-cli smartmontools jq curl
numactl --hardware
lspci -tv
sudo nvme list
nvidia-smi -L
nvidia-smi --query-gpu=index,name,pci.bus_id,memory.total,driver_version,power.limit --format=csv
nvidia-smi topo -m
nvidia-smi topo -p2p r
nvidia-smi topo -p2p w
```

- 建议先采用 NPS1，两个 CPU 各有一个 NUMA 节点。检查节点 0/1 对应不同插槽，内存对称，GPU PCI BDF 的 sysfs numa_node 可读。若节点为 -1、NPS2/4、虚拟化或卡数不符，先弄清布局，再调整方案。脚本不写 BIOS 或内核。
- 检查 Above 4G Decoding、Resizable BAR、实际 PCIe 代际与宽度。空闲会降速，用负载中链路状态确认。使用与 OEM 固件和 CUDA 13.2 匹配的 NVIDIA 生产驱动。用 `nvidia-smi -q` 查 ECC、温度、功率上限和降频原因。四个电源铭牌功率不等于冗余状态可用功率，向机房核对 A/B 路、插座、持续功率和散热。
- 同插槽四卡互通、跨组 SYS 慢或不可达时先验证双 TP4。八卡 P2P 通过时优先验证 TP8；跨组 SYS 并不直接否决 TP8。建议用厂商认可的 nvbandwidth 或 CUDA Samples 测组内外双向 P2P，再用 nccl-tests 在相同卡序测每个四卡组与八卡的 8 KiB、64 KiB、1 MiB、16 MiB AllReduce，记录延迟和带宽。实际引擎使用专用内核，最终按 API 测量决策。
- 编译后执行 `flare doctor`。未验证的 PCIe/ACS 项由管理员复核。若驱动参数、IOMMU、ACS 或 P2P 失败，不绕过检查，不照抄强制 P2P 或关闭隔离的命令；交由 OEM、运维和安全负责人确认兼容与隔离边界。检查通过后再导出。
- I350-T2 若为双千兆，单流网络上限约 125 MB/s，首次拉取 510 GB 仅传输理论下限约 68 分钟，实际会更久。模型下载、备份可考虑独立高速数据口。不要公开 BMC、SSH 或后端推理端口。

## 2. 磁盘和唯一数据根

系统盘建议 2 × PM893 480 GB 做镜像；4 × PM9A3 7.68 TB 如无既有数据，优先由供应商建 RAID10，约 15.36 TB 十进制可用，单独挂载 `/src`。已有阵列先核实冗余、健康和备份。本文不执行清盘、分区、RAID 初始化或格式化。使用 UUID 持久挂载，重启验证。项目盘须支持执行、硬链接和软链接，预留至少 4 TiB 可用空间给权重、缓存、两份打包核心、编译和临时文件。

```text
/src/                                      仓库根目录，root 管理
├── admin/                                 管理程序、看板、网关、钉钉、密钥分发
│   ├── dashboard/、ops/、workers/          网页、安装器、管理服务和可选容器定义
│   └── data/                              运行数据，单独备份
│       ├── secrets/                       API、管理、钉钉、数字员工凭据及 TLS
│       ├── config/、panel/、telemetry/     接入、变更队列、网关快照
│       ├── company/                       个人授权、策略和用量
│       ├── logs/、control.lock             API 日志和切换锁
│       └── workers/、docker/、containerd/  可选容器数据，按需配置
├── llm/
│   └── deepseek1214/                      TP4、TP8、推理程序和导出脚本
│       ├── ops/、upstream/、weights/       引擎单元、固定源码、权重版本引用
│       ├── config/                         生效的部署参数及回滚快照
│       ├── logs/、results/                 引擎日志、脱敏验收材料
│       └── data/                           hf 服务账号 HOME，权限 0700
│           ├── models/、.cache/            权重入口、清单、真实分片与缓存
│           ├── .config/flare/              本机签名信息，保密备份
│           └── src/、build/、cores/、tmp/   编译源码、依赖、核心和临时文件
└── tests/                                  跨管理端和模型的回归测试
```

首次安装前检查挂载点。以下流程适用于只含文件系统自建 `lost+found` 的新盘，已有仓库、既有数据或旧服务时先按[根目录说明](../../README.md)复核。命令按顺序执行，任一步失败立即停止。`/src` 下的代码由 root 持有，服务账号只写各自的运行目录。避免将 Git 访问凭据写进仓库 URL。

```bash
mountpoint /src && findmnt /src && df -h /src
sudo ls -la /src
# 首次检出。先检出代码，再创建账号和数据目录。
sudo bash -eu <<'INSTALL'
mountpoint -q /src
test -z "$(find /src -mindepth 1 -maxdepth 1 ! -name lost+found -print -quit)"
cd /src
umask 022
# 仅在空白验收机上检出此候选分支。生产部署使用单独审核的提交。
branch=upgrade/hyperflare-0.7.11
git init -b "$branch"
git remote add origin https://github.com/2641910942/2641910942.git
git fetch origin "$branch"
git merge --ff-only FETCH_HEAD
git branch --set-upstream-to="origin/$branch" "$branch"
git submodule update --init -- llm/deepseek1214/upstream
git rev-parse HEAD
git submodule status
INSTALL
cd /src
sudo useradd --system --user-group --no-create-home --home-dir /src/llm/deepseek1214/data --shell /usr/sbin/nologin hf
sudo useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin hf-api
sudo usermod -aG video,render hf
sudo install -d -o hf -g hf -m 0700 /src/llm/deepseek1214/data /src/llm/deepseek1214/data/tmp
sudo install -d -o root -g hf-api -m 0750 /src/llm/deepseek1214/results
sudo -u hf -H ./llm/deepseek1214/start-tp4.sh --check
sudo -u hf -H ./llm/deepseek1214/start-tp8.sh --check
```

如果账号已存在，先核对用户组、HOME 和目录权限，不要复用其他应用的账号。若无 render 组，先核对驱动设备的实际所属组。确保根目录和代码目录 root 持有、服务用户 hf、hf-api 和安装面板后的 hf-panel、hf-staff 可穿越并读取代码、不能改写代码。私有仓库使用已授权的 Git 凭据。不要在命令行嵌入 token。上面的检查要求 GPU 空闲且主机内存足够，只检查配置和空闲状态。

### 版本隔离与回退

本分支仅用于候选验证。生产服务使用固定路径 `/src`。同机切换须在获准维护窗口排空任务、停止相关服务、保留完整快照。不得将两个版本同时绑定到相同的服务、设备、端口和数据根。

1. 记录原提交、子模块、驱动、启动配置及当前模式。备份 `config/settings.json`、服务单元、管理数据和本机签名资料，保持原有权限。核对空间能同时保留两套构建与核心。
2. 将模型 `data/` 中原 `src/`、`build/`、`cores/` 及 `.cache/flare/cores/` 分别归档到受保护的位置，连同 JSON 回执保留。新旧环境使用原绝对路径分时恢复。保留已经校验的权重、Hub 快照和授权资料。构建命令会拒绝直接覆盖异版源码。
3. 在干净的构建目录执行第 3、4 节。先验标准 TP4 和 TP8，再评估 DCP。检查模型身份、鉴权、SSE、问答质量和长请求。正式切换前确定当前版本支持的回退核心可用。
4. 若候选验收失败，停止候选服务，保留现场，恢复原提交、对应子模块、原构建目录、核心与回执、原配置及服务单元。按第 7 节检查原模式和网关。不要仅改核心文件名或篡改回执。保留升级期间产生的授权变更和用量，避免回退旧库复活已撤销的 Key。

## 3. 构建并取得 1214

**先查已有数据。** 已手动下载普通权重目录时，构建后将本节最后的整包下载命令替换成[本地导入和离线复核](weights/README.md)。已安装企业服务时先按[授权数据升级说明](../../admin/README.md)准备配套备份。

系统前提为 CUDA Toolkit 13.2.2、受支持的驱动、Rust 1.94.1 工具链、uv 0.13.9、Python 3.12。通过 [NVIDIA 安装指南](https://docs.nvidia.com/cuda/cuda-installation-guide-linux/) 的 Ubuntu 24.04 签名仓库选择分支，先检查 `apt-cache policy cuda-toolkit-13-2`、驱动兼容和 Secure Boot。保留工作正常的驱动。按 [Rust](https://rust-lang.org/tools/install/) 和 [uv](https://docs.astral.sh/uv/getting-started/installation/) 官方分发校验安装器，将用户工具装到 hf 的 HOME，或安装已验证的系统二进制。不要把网络脚本直接送入管理员 shell。

```bash
cd /src
sudo -u hf -H bash -c 'export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/cuda/bin:$PATH"; uv --version; rustc --version; nvcc --version; nvidia-smi -L'
sudo ./admin/ops/install.sh
sudo ./admin/ops/install-panel.sh
sudo systemd-run --wait --collect --pipe --uid=hf --setenv=HOME=/src/llm/deepseek1214/data \
  --working-directory="$PWD" "$PWD/llm/deepseek1214/ops/build.sh"
sudo -u hf -H /src/llm/deepseek1214/data/src/engine/flare-cli/target/release/flare doctor
sudo -u hf -H ./llm/deepseek1214/download-1214.sh
```

基础安装生成 api.key 并链接推理单元。面板安装生成独立的 panel.key，启动面板、变更监听和员工资源组。两个安装器都不会启动 GPU 推理。请按 [面板和 Docker 手册](../../admin/dashboard/README.md) 验证登录，配置容器存储后，在首次启动 API 前执行 `sudo ./admin/workers/install.sh` 启用员工专用网桥和 workers.key。未安装 Docker 时先跳过员工步骤。三份密钥只存放在机器上。

编译依赖 GitHub、crates.io、PyPI、PyTorch cu132、Rust 工具源和官方 Hugging Face/Xet 数据源。确认网络访问和软件授权。需要长时间运行时使用管理机 tmux 并在 `/src/llm/deepseek1214/logs` 保存输出。构建脚本使用 16 个编译作业，运行两套配方解析、上游与本站离线测试。源目录若有意外改动会拒绝覆盖。模型下载过程和离线核验详见 [权重说明](weights/README.md)。

内存预检失败时，先用 numastat -m 排查 NUMA 不均和已有作业。要在首次启动前降低主机缓存，可在基础安装和面板安装后、引擎完全停止且无已保存配置时执行以下示例，随后重跑检查。已保存配置的机器先备份并核对原值，避免覆盖。正常运行后在面板调节。

```bash
sudo python3 -B - <<'PYCONFIG'
from admin import settings as s
if s.ACTIVE.exists():
    raise SystemExit("已有配置，停止")
cfg = s.load()
cfg["tp8"]["cache"] = 960
cfg["tp4"]["cache"] = 352
s.write_json(s.ACTIVE, s.validate(cfg), 0o644)
PYCONFIG
sudo -u hf -H ./llm/deepseek1214/start-tp8.sh --check
sudo -u hf -H ./llm/deepseek1214/start-tp4.sh --check
```

## 4. 空机导出，先 TP8 后 TP4

先准备两份核心再开服务。使用相同 hf 用户和 HOME，保留其本机签名信息。以下命令需要整机空闲、无其他推理任务。导出会复查全部权重并测试组内每个方向的 CUDA peer access。若跨组失败但每组四卡通过，单独执行 TP4。每个命令独立检查退出码。

```bash
cd /src
sudo systemd-run --wait --collect --pipe --uid=hf --setenv=HOME=/src/llm/deepseek1214/data \
  --working-directory="$PWD" -p LimitNOFILE=65536 -p LimitMEMLOCK=infinity "$PWD/llm/deepseek1214/export.sh" tp8
sudo systemd-run --wait --collect --pipe --uid=hf --setenv=HOME=/src/llm/deepseek1214/data \
  --working-directory="$PWD" -p LimitNOFILE=65536 -p LimitMEMLOCK=infinity "$PWD/llm/deepseek1214/export.sh" tp4 --no-dcp
sudo -u hf -H python3 -B -m llm.deepseek1214.prepare verify tp8
sudo -u hf -H python3 -B -m llm.deepseek1214.prepare verify tp4 --no-dcp
```

TP4 在第一组四卡上调优，两组同型号对称四卡复用一份 TP4 核心，必须分别验证性能。拓扑不对称或某组明显退化时暂停验收。TP8 使用全部八卡调优。调整卡序或导出参数时，如目标路径已有文件，先归档对应核心和 JSON，再重新导出。不可互换文件或只改后缀。不要在失败时跳过签名和校验。正式上线前记录驱动、CUDA、固件、仓库提交、核心散列及拓扑。保留已知可用版本，升级前做离机备份。

### 核心选择和升级

新机默认只需 TP8 64 路和双 TP4 两份核心。配置文件为 `/src/llm/deepseek1214/config/settings.json`。导出和验证不改生效配置。只有准备切换核心时才需要额外导出，日常调低并发只改看板的网关目标。

| 实例规格 | 核心文件名结尾 | 导出推测 Token / 图预算 | 启动验证预算 |
|---|---|---:|---:|
| TP8 64 路，默认 | `-tp8-c64.safetensors` | 320 / 112 | 240 |
| TP8 48 路 | `-tp8-c48.safetensors` | 320 / 112 | 240 |
| TP8 32 路，沿用旧文件名，需重新导出 | `-tp8.safetensors` | 256 / 96 | 160 |
| 双 TP4，每组 16 路 | `-tp4.safetensors` | 128 / 64 | 80 |
| 双 TP4 实验性 DCP，每组 16 路 | `-tp4-dcp4.safetensors` | 128 / 64 | 80 |

若 64 路无法导出、启动或满足稳定性要求，先排查日志、驱动和并行拓扑，再按需试 48 或 32 路。每次导出前确认至少剩 1600 GiB。以下以 48 路为例，机器须空闲。

```bash
capacity=48
./llm/deepseek1214/start-tp8.sh --plan "$capacity"
sudo -u hf -H ./llm/deepseek1214/start-tp8.sh --check "$capacity"
sudo systemd-run --wait --collect --pipe --uid=hf --setenv=HOME=/src/llm/deepseek1214/data \
  --working-directory="$PWD" -p LimitNOFILE=65536 -p LimitMEMLOCK=infinity "$PWD/llm/deepseek1214/export.sh" tp8 "$capacity"
sudo -u hf -H python3 -B -m llm.deepseek1214.prepare verify tp8 --capacity "$capacity"
```

- **升级已有服务**　先备份原版本、配置和核心，核对启动模式与开机选择。维护窗口内同步升级引擎启动器、网关和面板。已有配置缺少 `tp8.capacity` 时按 32 路读取，保留已有网关目标。如果旧机一直用缺省参数且没有配置文件，首次重启新版服务前按下方离线步骤选择 32，不能把旧核心改名成 64 路。
- **服务可用时**　在看板“模型参数”选择已导出的 TP8 核心规格，再设置网关目标。应用会校验目标核心和回退核心、暂停接入并重启。完成后核对进程参数、执行上限和 SSE。单独修改网关目标只排空并重启网关。
- **首次启动或故障恢复**　只在两种模式都停机且已备份配置时执行下面的离线选择。示例将核心规格和网关目标设为 48。按实际需要更改第一行，先完成对应核心的校验。启动失败时按同样步骤选择已验证的旧规格并恢复备份中的网关目标。

```bash
capacity=48
sudo -u hf -H python3 -B -m llm.deepseek1214.prepare verify tp8 --capacity "$capacity" &&
sudo python3 -B - "$capacity" <<'PYCONFIG'
import fcntl, sys
from admin import settings as s
with (s.ROOT / "control.lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    cfg = s.for_capacity("tp8", int(sys.argv[1]))
    cfg["limit"] = int(sys.argv[1])
    s.write_json(s.ACTIVE, s.validate(cfg), 0o644)
PYCONFIG
sudo -u hf -H ./llm/deepseek1214/start-tp8.sh --check
```

### 可选的双 TP4 DCP 验收

DCP 默认关闭。先按第 4 节导出并验证标准 TP4，保留它作回退。仅在空闲主机、同组四卡 PCIe P2P 验证通过、导出空间足够时运行以下命令。第一步只预览，第二步使用构建环境验证真实 b12x 能力。任何一步失败都要停在当前步骤。

```bash
cd /src
./llm/deepseek1214/start-tp4.sh --plan --dcp
sudo -u hf -H /src/llm/deepseek1214/data/build/.venv/bin/python -B -m llm.deepseek1214.prepare validate tp4 --dcp
sudo systemd-run --wait --collect --pipe --uid=hf --setenv=HOME=/src/llm/deepseek1214/data \
  --working-directory="$PWD" -p LimitNOFILE=65536 -p LimitMEMLOCK=infinity "$PWD/llm/deepseek1214/export.sh" tp4 --dcp
sudo -u hf -H python3 -B -m llm.deepseek1214.prepare verify tp4 --dcp
sudo -u hf -H python3 -B -m llm.deepseek1214.prepare verify tp4 --no-dcp
```

导出不会自动启用 DCP。先运行标准核心，再从看板选择双 TP4 的 DCP 核心并查看变更摘要。按第 6 节分别对两组测短请求、32K、256K 和 1M 的检索正确率、首字 p95、缓存余量、吞吐和错误率。验证多轮对话及工具调用。逐级放量，发现质量退化或异常时切回标准核心。DCP 不适用于 TP8。

## 5. 服务和客户端

供全公司使用时，完成下面的本机推理验收后，按[钉钉员工服务手册](../../admin/README.md)配置企业内部应用、HTTPS、个人 Key 和调度。hf-staff 默认未启动，管理端口 8787 只通过 SSH 使用。

```bash
sudo ./llm/deepseek1214/start-tp8.sh --start
sudo -u hf-api python3 -B -m admin.probe tp8
sudo ./llm/deepseek1214/start-tp8.sh --status
sudo ls -lh /src/llm/deepseek1214/logs /src/admin/data/logs
```

先在隔离环境验收，主入口默认监听 127.0.0.1:8000。启用数字员工时另有 172.30.121.1:18000，仅绑定 br-hf-workers。运行 [员工探针](../../admin/dashboard/README.md#接入-docker-数字员工)，核对面板上员工 IP、活动请求与实际配额。网关检查主密钥。新机 TP8 最多放行 64 个推理请求，双 TP4 共 32 个，另外最多等候 128 个。网关限制单个请求体为 16 MiB，支持带 Content-Length 的 JSON 输入、普通响应和流式 SSE。仅开放 `GET /v1/models`、`POST /v1/chat/completions`。实例端口没有二次鉴权，主机仅供可信推理服务和隔离的员工容器使用，禁止其他租户共享。不要直接转发 30000–30002。

验收 [动态并发与排队](../../admin/dashboard/README.md#动态并发与排队) 时，先记录实际配置。确认连接明细中每个端口均为实时指标。只改网关并发目标到 1、等候上限到 1，核对引擎 MainPID 不变。让一次生成保持在途，随后发两个短请求，应一个等候、一个返回 429。取消等候连接，核对队列释放，再等待第一条流正常结束。恢复原配置并重复探测。使用 Nginx 时同步核对代理的连接数、突发限制、读超时和断开传播。示例只适用于受信任网络。生产升级需在维护窗口更新 hf-api 和 hf-panel，两者都依赖 engine_metrics.py。

**多 Key 验收**　先记下当前 hf-api 和 hf-engine 的 MainPID。在[客户端 Key 管理](../../admin/dashboard/README.md#客户端-key-热重载)创建两把临时 Key，各自验证模型列表和流式调用。保持第一条流进行中，停用第一把 Key。确认原流正常结束、新请求返回 401、另一把 Key 仍能调用。验证恢复、轮换、撤销与两项 MainPID 不变。用完撤销测试 Key。首次从旧版升级需要在维护窗口重启面板和当前网关一次，具体见[升级说明](../../admin/dashboard/README.md#监听地址与主-key)。

从 [API 接入页](../../admin/dashboard/README.md#设置-api-地址和-key) 调整主机监听地址与主 API Key。验收时先测试默认地址，在隔离的维护窗口更换至另一个空闲端口并轮换密钥。等待“主机已生效”，核对 ss -ltnp 中的新端口，确认新密钥可请求 1214、旧密钥返回 401，并以管理员终端确认 hf-engine 的 MainPID 没有改变。做一次正常的服务重启演练后，复核设置仍然有效。改主机地址后同步修改隧道目标、反向代理上游和使用该地址的应用。以下命令按默认配置示例。

开发机用 SSH 私有隧道，或按 [示例](../../admin/ops/nginx.conf.example) 在 VPN 内启用 TLS，并先替换示例地址、证书、访问网段，执行 `nginx -t`。只开放受信任来源，严格保护管理入口。该网关面向可信客户端。公网多租户服务还需要租户隔离、计费配额、审计、模型访问和内容治理。

```bash
ssh -N -L 127.0.0.1:8000:127.0.0.1:8000 user@server
```

客户端在另一终端安全注入环境变量 `OPENAI_API_KEY`，不要打印密钥。使用 OpenAI Python SDK 时可运行以下请求。

```python
import os
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key=os.environ["OPENAI_API_KEY"])
for part in client.chat.completions.create(
    model="DeepSeek-V4.1-Flash-1214",
    messages=[{"role": "user", "content": "用一句话说明张量并行。"}],
    stream=True, max_tokens=512,
):
    if part.choices:
        print(part.choices[0].delta.content or "", end="", flush=True)
```

## 6. 用同一台机器选模式

先用相同版本的 tokenizer 准备 8K、64K、128K、512K 四档脱敏文本，置于 `/src/llm/deepseek1214/results/`，属组 hf-api，权限 0640。不要使用真实密钥或客户数据。先单路，确认稳定后递增。以下以 64K 为例，运行目录保持在 `/src`。

```bash
set -euo pipefail
mode=tp8
levels=(1 4 8 16 24 32)
for c in "${levels[@]}"; do
  for r in 1 2 3; do
    sudo -u hf-api python3 -B -m admin.probe "$mode" --corpus /src/llm/deepseek1214/results/64k.txt \
      --concurrency "$c" --run-id "64k-$c-$r" | sudo tee -a "/src/llm/deepseek1214/results/$mode.jsonl"
  done
done
```

第一轮通过后，TP8 在 8K、64K 等短请求上按 **40 → 48 → 56 → 64** 逐档测。将上面 `levels` 改成单档，例如 `levels=(40)`，每档核对结果再继续。使用 64 路核心就可以测全部档位，无需为 40 或 56 路重新导出。网关目标应不低于该档，其他业务暂停。若比较不同核心，另起结果文件并记录核心散列、配置和实际可用 KV。

每批先写 JSON 再判断是否升档。`attempted` 为提交数，`successful` 为完整收到 SSE 与有效用量的样本数。`failures` 按 HTTP 状态、超时、中断、用量缺失等分类。p95 只看有效样本，全部失败时为空。吞吐分母为整批耗时，含失败等待。若有失败，程序非零退出，检查记录后再决定是否继续。主 Key 测试用于基础性能比较，另用已授权的多员工测试账号验证共享和排队。

结果中的 `concurrency` 是客户端提交数，`gateway_peak` 和 `queue_peak` 为网关上报的放行和等待峰值，`engine_peak` 为引擎活跃请求数的采样峰值。后者按端口先后读取，网关约每秒上报，短批次可能漏峰或返回 null。各字段取各自最大值，不能相加。用隔离负载，结合每端口指标、p95 首字与单请求生成速度选档。

停止入口流量、等待在途请求结束，执行 `sudo ./llm/deepseek1214/start-tp4.sh --switch`，设置 `mode=tp4` 并重复首轮至 32 路。双 TP4 超过 32 路仅用于检查排队。按冷暖顺序交替复测，其他长度更换文件与 run-id。实际 prompt tokens、cached tokens 和输出长度以 JSON 为准；first 可能仍命中公共前缀。TTFT 包括首个非空推理片段，重复请求使用相同输入，端到端吞吐按完成 token 总数除以整批墙钟。另做业务回放，至少收集每类 100 个样本再比较尾延迟；一次单请求的 p95 没有统计意义。长文本从 1 路递增，遇到持续换页、超时或显存告警立即停止升压。不要默认测试 1M × 32。

**上线建议门槛**（待业务确认）。两套都先过正确性、流式完整性、工具调用、多轮会话、视觉样例和长文检索，再做 2 小时稳定性与 24 小时试运行。无 OOM、Xid、异常重启、持续 swap 增长或未解释的 5xx。用目标业务流量分布比较 p95 首字、整轮耗时、输出 tok/s、失败率和每百万输出 token 能耗。优先 TP8 的条件是长文 p95 首字改善至少 10%，高并发端到端吞吐下降不超过 5%；否则优先满足 SLO 且吞吐更高者。差异小于测试波动时以运维简易、缓存命中和实测稳定性决策。吞吐增益趋平或尾延迟超过业务要求时，回到上一稳定档，按实测结果保存网关目标。

## 7. 运行和恢复

面板操作前先读 [改参数和恢复](../../admin/dashboard/README.md#改参数和恢复)。API 使用 api.key，管理员登录使用 panel.key，员工组使用 workers.key。持续监测员工和引擎同时满载的情形。单独测引擎时暂停员工请求，额外再做一轮混合负载。

- 观察 `nvidia-smi dmon`、`numastat -m`、`vmstat 5`、`free -h`、`df -h /src`、`journalctl -k` 和 `/src/llm/deepseek1214/logs`。每个后端检查 `/health` 与 `/metrics`，定时以探针验证 API。限制日志大小，定期轮转，实例异常退出会由 systemd 限次重启。双 TP4 的两个进程统一托管，任一退出会一起重启，不能视为高可用集群。
- 选定模式并完成重启演练后才考虑开机自启。只启用一个 API 模板，例如 `sudo systemctl enable hf-api@tp8.service`。它会拉起对应引擎。更换默认时先 disable 前一个再 enable 新的。若数据盘晚于 systemd 读取单元挂载，外部符号链接可能无法在引导时解析；先验开机顺序，不能保证时保持手动启动，或由系统管理员将单元副本安装到系统盘。
- 切换失败先检查 `systemctl status hf-engine@tp8 hf-api@tp8`、磁盘、服务日志和端口。手工恢复时先 `sudo ./llm/deepseek1214/start-tp8.sh --stop`，确认资源释放，复查旧核心后 `sudo ./llm/deepseek1214/start-tp4.sh --start`，反方向同理。脚本只处理自己名下服务，不会杀无关进程。切换前请自行通过入口排空请求。
- 优先在面板轮换主 API 密钥。维护窗口人工恢复时，在同目录生成 32 字节随机十六进制新文件，root:hf-api、0640，原子替换并验证旧密钥失效、新密钥可用。客户端 Key 清单为 `/src/admin/data/secrets/clients.json`，权限同主密钥。核对清单备份的时点，避免恢复已撤销的授权。数据迁移要保护密钥、签名和令牌。保留软硬链接、权限、属主与独立加密备份，不向 Git 提交数据目录。

### 看板切换失败的恢复流程

1. 在入口暂停调用，核对 `systemctl status hf-tune.path hf-tune.service`、两个模式的服务状态和 `/src/admin/data/config/result.json`。仍在执行时不要清除维护标记。若提示已恢复并通过检查，在原模式验证一次授权 SSE 后再开放入口。
2. 若提示“维护未解除”或控制程序异常退出，保持上游入口关闭。确认变更进程已退出，经授权停止变更监听与故障服务，保护已有数据。保留 `/src/admin/data/config/drain`。不要打印其内容或把恢复文件提交到 Git。
3. 核对恢复文件的 `source`、`target` 和实际服务状态。模型或员工配额变更前的快照在 `/src/llm/deepseek1214/config/rollback.json`，其中 `config` 为旧配置。修改网关监听前的快照在 `/src/admin/data/secrets/rollback.json`，其中 `access` 为旧地址配置。若同时轮换主密钥，文件还包含旧主密钥，限 root 读取。不要用恢复文件覆盖客户端 Key 清单，不能恢复已泄露的密钥。
4. 在授权的维护窗口确认旧核心和配置有效，按快照恢复对应字段及文件权限，核对员工配额，避免将整个快照当作设置文件。确认另一模式已停止，按 `source` 启动原模式的 engine 与 API 单元。在维护标记仍存在时，先用 `sudo -u hf-api -- python3 -B -m admin.probe tp8 --backends-only --wait 1200` 检查，双 TP4 将模式参数换为 `tp4`。常规启动脚本还要求对外聊天探针成功，维护中不会放行该请求。
5. 入口仍隔离时再解除本次维护标记，立即以同一用户执行 `python3 -B -m admin.probe tp8` 或对应 TP4 检查。失败则恢复维护标记并继续排查。成功后安全清理已核实的恢复文件、残留任务和过期状态，恢复变更监听和入口。控制程序不会覆盖同名恢复文件。
