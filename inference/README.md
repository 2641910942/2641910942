# 8 × RTX PRO 6000D · DeepSeek-V4.1-Flash-1214

Ubuntu Server 24.04 LTS（x86_64）专用。单机推理，提供带密钥的 OpenAI 兼容 Chat Completions API。入口只接受 `DeepSeek-V4.1-Flash-1214`。两套服务共用一份原始权重，各自导出独立核心，互斥使用八张卡。

**[浅色模拟看板](dashboard/README.md) · [下载后免密打开](dashboard/index.html) · [参数截图](dashboard/settings.png) · [API 接入截图](dashboard/access.png)**

[![1214 推理控制台模拟数据](dashboard/preview.png)](dashboard/README.md)

“API 接入”页可修改主机监听地址、设置或生成主 API Key、测试当前网关并复制客户端示例。仅修改客户端 HTTPS 别名时不改网关。详见 [接入与验证](dashboard/README.md#设置-api-地址和-key)。

在“模型参数”页调节模式、主机 KV 前缀缓存、显存预留、调度和 Docker 员工配额。真机通过本地管理端口 8787 和独立密钥登录。主机缓存上限 1 TiB，GPU KV 另计。数字员工共用 32 GiB、16 个逻辑核的 CPU 时间和 8 路推理并发。默认值可调，配额只约束指定容器组。

**建议先测 TP8，保留双 TP4 做对照。** 当前按私有 API、编程和长上下文场景设计。TP8 适合优先测试单会话延迟、长输入与缓存复用，双 TP4 适合优先测试大量独立会话。最终选择取决于这台机器的 P2P 通信和真实请求分布。真机上架前没有实测冠军，也没有可承诺的吞吐数字。

| 项目 | [TP8](start-tp8.sh) | [双 TP4](start-tp4.sh) |
|---|---|---|
| 实例和端口 | 1 × 8 卡，30000 | 2 × 4 卡，30001、30002 |
| CPU 和内存 | 两节点交错分配 | 每实例绑本地四卡和内存 |
| 最大活跃并发 | 32 | 16 + 16 |
| 主机前缀缓存 | 1024 GiB，共享 | 384 GiB × 2，分离 |
| 扣除 32 GiB 员工后的名义余量 | 243.2 GiB | 302.4 GiB |
| 每卡预留 | 4.5 GiB | 2 GiB |
| Prefill 分块、视觉并发 | 16384、8 | 4096、每组 4 |
| 注意力行切分、专家尺度 | 开、native | 关、CSF |
| DSpark 草稿数、验证预算 | 7、160 | 7、每组 80 |
| 主要成本 | 每层集合通信要跨更多卡 | 重复加载权重，缓存要保持路由亲和 |

[上架手册](RUNBOOK.md) · [代码审查与性能证据](REVIEW.md) · [权重说明](weights/README.md) · [版本和补丁](sources.py) · [离线测试](tests/test_stack.py)

## 先看计划

在本目录执行。需要 Git 子模块和 Python 3.12。默认不启动服务。

```bash
git submodule update --init upstream
./start-tp8.sh --plan
./start-tp4.sh --plan
python3.12 -B -m unittest discover -s tests -v
```

## 已完成安装和导出后

```bash
cd /srv/hf/app/inference
sudo ./start-tp8.sh --start
sudo ./start-tp8.sh --status
# 确保已停止新请求并排空在途请求，且另一份核心已导出
sudo ./start-tp4.sh --switch
sudo ./start-tp8.sh --switch
sudo ./start-tp8.sh --stop
```

`--start` 不主动关另一种模式。`--switch` 会先检查目标核心记录和密钥，并检查原服务的真实推理，再停原服务。目标启动或探测失败时清理目标，尝试重启原服务并验证，退出码 1 表示切换失败，2 可能表示回滚也失败，查看终端和日志。首次启动没有回滚对象。恢复范围只包含服务模式，模型始终是 1214。切换存在停机窗口，不接续请求和 KV 缓存，不改变开机选择。断电、管理进程被杀、系统服务管理器故障等情况需要人工确认状态。

数据根目录为 `/srv/hf`。未把服务器报价单、登录资料、密钥、权重文件或编译产物放入 Git。权重使用固定 Hugging Face Git 引用，实际下载由实机脚本负责。上游工程以固定子模块引入，保留原始作者、历史和授权边界。日常操作使用本目录入口。
