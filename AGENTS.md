# 1214 部署维护

先读根目录 README.md 和 llm/deepseek1214 下的 README.md、RUNBOOK.md、REVIEW.md。管理端另读 admin/README.md 与 admin/dashboard/README.md。所有命令默认从仓库根目录执行，实机对应 /src。管理面、看板和密钥分发在 /src/admin，管理数据归 admin/data。模型代码与数据在 /src/llm/deepseek1214。新增模型应使用 /src/llm 下独立的目录。

当前仅部署 DeepSeek-V4.1-Flash-1214 和其 weights 中固定的提交。只从对应目录的入口操作服务，模型目录里的 upstream 是只读参考。不得提交私钥、API 密钥、真实语料、权重、核心、日志或机器唯一标识。不要清理生产检出目录中的 Git 忽略文件，其中包括权重和密钥。

上架后先只读核对 Ubuntu 24.04、阵列挂载、剩余空间、GPU 空闲、NUMA、P2P、驱动和现有服务。使用已授权连接。先检查已有数据，保留用户工作。清盘、格式化、改固件或内核隔离、驱动重启、暴露公网和停生产服务需要明确授权。不要把 --plan 或模拟测试当作上线结果。需实测两种模式，记录冷暖与并发，按业务数据选主模式。所有改变须复跑 tests 和两套参数校验，维护前保留可恢复版本。
