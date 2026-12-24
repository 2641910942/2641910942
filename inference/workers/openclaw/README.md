# 数字员工应用：OpenClaw

选择官方 MIT 许可的 OpenClaw 2026.12.19 slim（Linux AMD64），运行在现有数字员工网桥上，不占 GPU，不改推理引擎。固定到官方 OCI 内容摘要；不依赖 latest。原版镜像保留原始许可、标签和层。参考 [官方版本](https://github.com/openclaw/openclaw/releases/tag/v2026.12.19)、[Docker 文档](https://docs.openclaw.ai/install/docker)、[自定义模型提供方](https://docs.openclaw.ai/gateway/config-tools/custom-providers)。

备份入口为本仓库 Actions 的 **Mirror digital worker image**，将官方 AMD64 清单与层原样复制到 GitHub Packages，校验摘要不变。仅在该任务通过后，才能认为下面的备份镜像已实际可拉取。默认保留私有包权限，不公开镜像。仓库仅存清单、配置、脚本，不提交多 GB 镜像 tar、权重、凭据、员工数据或工作产物。

## 真机准备

先完成 [原网桥配置与探针](../../dashboard/README.md#接入-docker-数字员工)。镜像由拥有该私有包 read:packages 权限的账号拉取；通过本地安全输入 Docker 登录，勿将 PAT 写到命令行、仓库、聊天或日志。正式环境可在数据盘归档已下载镜像。

```bash
cd /srv/hf/app/inference/workers/openclaw
# 私有包先在服务器通过 docker login ghcr.io 安全登录
sudo docker pull ghcr.io/2641910942/deepseek-digital-worker-openclaw@sha256:dd532a0da0055bee07a99650040602d974d64fe92e87de338e897ab5de7db7bf
sudo install -d -o 1000 -g 1000 -m 0700 /srv/hf/workers/openclaw-01
export WORKER_STATE_DIR=/srv/hf/workers/openclaw-01
export HF_API_GID="$(id -g hf-api)"
sudo --preserve-env=WORKER_STATE_DIR,HF_API_GID docker compose config --quiet
sudo --preserve-env=WORKER_STATE_DIR,HF_API_GID docker compose run --rm worker --version
sudo --preserve-env=WORKER_STATE_DIR,HF_API_GID docker compose run --rm worker config validate
sudo --preserve-env=WORKER_STATE_DIR,HF_API_GID docker compose run --rm worker agent exec '用中文回答：你好，我已准备就绪。' --config /etc/hf-worker/openclaw.json --cwd /work/workspace --state-dir /work/state --timeout 180
```

最后一条才真正调用 GPU 服务。先测一个可信任务，再测有文件读写的业务任务，核对网关来源、线程/内存、实际响应、模型工具调用与计量；不得以镜像启动替代真机验证。默认上下文元数据 131072、输出上限 8192，后续按实测调整。这是无公共入口的 CLI 数字员工，非钉钉员工个人门户。数字员工用现有 workers.key、共享数字员工并发配额，个人钉钉 Key 不写入镜像。若需要逐数字员工独立 Key，另行设计服务账号鉴权。

隔离：不挂载宿主机 Docker socket、不授权 GPU、无特权、非 root、使用已存在的内部网桥、无外网、无端口映射、只读根文件系统、限制 4 GiB RAM/2 CPU/256 PID，模型工具默认禁用 shell、浏览器、网络等高风险能力。工作区与状态独立挂载；多个员工使用不同状态目录，不共享会话和业务文件。不要让第三方 skill 或非可信用户直接进入该容器。需额外联网、浏览器、执行或消息渠道时，先审查并按业务最小授权，不能直接接入公网。

离线归档（可选，在目标数据盘执行；先确认目录权限与空间）：

```bash
sudo docker tag ghcr.io/2641910942/deepseek-digital-worker-openclaw@sha256:dd532a0da0055bee07a99650040602d974d64fe92e87de338e897ab5de7db7bf hf-openclaw-backup:2026.12.19-amd64
sudo docker save hf-openclaw-backup:2026.12.19-amd64 > openclaw-2026.12.19-amd64.tar
sha256sum openclaw-2026.12.19-amd64.tar > openclaw-2026.12.19-amd64.tar.sha256
```

升级时先审查新 release、更新 image.lock.json、Compose 和镜像工作流的同一摘要，再运行 CI 和真机验收。保留旧版本，不自动滚动更新。
