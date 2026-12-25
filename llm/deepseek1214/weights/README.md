# 1214 权重

唯一模型为 [deepseek-ai/DeepSeek-V4.1-Flash-1214](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214/tree/8108c1f477ea07125394e8be834696f6f9b13cfe)，固定提交 `8108c1f477ea07125394e8be834696f6f9b13cfe`。版本依据是 [HyperFlare Recipes 注册提交](https://github.com/local-inference-lab/hyperflare-recipes/commit/0146d3703b2678a3870f3854683129c92b7af907)，声明约 510,286,023,000 字节参数。最终以下载时官方文件元数据为准。

本目录的 Git 子模块只记录来源和版本，`update=none` 防止递归克隆自动拉取数百 GiB 或产生第二份副本。GitHub 文件夹中没有实际分片。云端访问 Hugging Face 返回 403，未取得远程分片摘要。请勿在本目录做 LFS checkout 或提交模型。首次部署需从服务器核对模型授权、账号访问及余量。

在实机完成手册的磁盘、账号、仓库及 uv 准备后执行以下命令。

```bash
cd /src
sudo -u hf -H ./llm/deepseek1214/download-1214.sh
sudo -u hf -H ./llm/deepseek1214/download-1214.sh --offline
```

第一次在线运行通过 Hub API 获取固定提交的文件名、大小和哈希。下载中断后重跑同一命令，复用 Hub 缓存。验证 LFS 文件的 SHA-256、小文件的 Git blob ID、分片索引和模型架构；校验通过才保存清单。离线复查与两种导出都会用清单重读校验。离线复查使用已保存的本地信任基础，不能防止有权限同时替换清单和文件的攻击者。

- 管理入口为 `/src/llm/deepseek1214/data/models/DeepSeek-V4.1-Flash-1214`，同名 JSON 是文件清单。
- 真实快照和共享 blobs 在 `/src/llm/deepseek1214/data/.cache/huggingface/hub/`。迁移时保留整个目录和软链接，不能只拷贝 snapshots 或 models。
- 镜像、代理、403、网络中断或哈希不符时停止；核实访问权限和原始来源，不替换模型或跳过检查。授权需要 token 时通过 hf 账户在主机本地执行 `hf auth login`，不写入仓库、脚本和聊天。
- 如果没有构建环境，下载脚本用 uv 运行固定版 Hub 客户端。完成构建后直接复用构建环境。建议先构建。执行下载或校验需要独占维护锁。
