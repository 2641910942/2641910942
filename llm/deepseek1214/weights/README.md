# 1214 权重

唯一模型为 [deepseek-ai/DeepSeek-V4.1-Flash-1214](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214/tree/8108c1f477ea07125394e8be834696f6f9b13cfe)，固定提交 `8108c1f477ea07125394e8be834696f6f9b13cfe`。版本依据是 [HyperFlare Recipes 注册提交](https://github.com/local-inference-lab/hyperflare-recipes/commit/0146d3703b2678a3870f3854683129c92b7af907)，声明约 510,286,023,000 字节参数。最终以下载时官方文件元数据为准。

本目录的 Git 子模块只记录来源和版本，`update=none` 防止递归克隆自动拉取数百 GiB 或产生第二份副本。GitHub 文件夹中没有实际分片。云端访问 Hugging Face 返回 403，未取得远程分片摘要。请勿在本目录做 LFS checkout 或提交模型。首次部署需从服务器核对模型授权、账号访问及余量。

## 已经手动下载了普通目录

把固定版本的完整普通文件放到 `/src/llm/deepseek1214/data/models/DeepSeek-V4.1-Flash-1214/`，由 hf 账号持有，保留原始文件名和子目录。应包含固定提交的全部文件，包括配置、分片索引和分词器。不要混放其他版本、软链接或 Git LFS 指针。导入目录也可以位于同一 data 文件系统的其他位置，不能在 Hub 缓存中。

在服务器执行以下命令。第一种方式只向官方查询固定提交的文件清单。若有来自受信机器的同版本清单，可改用注释中的全离线方式。两条导入命令选一条。

```bash
cd /src
model=/src/llm/deepseek1214/data/models/DeepSeek-V4.1-Flash-1214
sudo -u hf -H ./llm/deepseek1214/download-1214.sh --import-dir "$model"
# sudo -u hf -H ./llm/deepseek1214/download-1214.sh --offline --import-dir "$model" --manifest /src/llm/deepseek1214/data/trusted-1214.json
sudo -u hf -H ./llm/deepseek1214/download-1214.sh --offline
```

可信清单可以从此前经官方校验的服务器上复制同名 JSON，并在独立可信渠道核对来源和完整性。禁止用待验文件自行生成清单。导入在同一文件系统内使用硬链接，先核对文件、索引、架构、版本和哈希，再发布快照。原目录保留，修改任一硬链接会影响同一文件。完成后保持只读使用，备份时保留硬链接关系。重复执行会重新验证，已有其他快照或目录冲突时停止，先核对数据。

## 从官方完整下载

尚无权重时，在实机完成手册的磁盘、账号、仓库及 uv 准备后执行以下命令。

```bash
cd /src
sudo -u hf -H ./llm/deepseek1214/download-1214.sh
sudo -u hf -H ./llm/deepseek1214/download-1214.sh --offline
```

第一次在线运行通过 Hub API 获取固定提交的文件名、大小和哈希。下载中断后重跑同一命令，复用 Hub 缓存。验证 LFS 文件的 SHA-256、小文件的 Git blob ID、分片索引和模型架构；校验通过才保存清单。离线复查与两种导出都会用清单重读校验。离线复查使用已保存的本地信任基础，不能防止有权限同时替换清单和文件的攻击者。

- 管理入口为 `/src/llm/deepseek1214/data/models/DeepSeek-V4.1-Flash-1214`，同名 JSON 是文件清单。
- 官方整包下载的真实快照和共享 blobs 在 `/src/llm/deepseek1214/data/.cache/huggingface/hub/`。迁移时保留整个目录和软链接，不能只拷贝 snapshots 或 models。
- 镜像、代理、403、网络中断或哈希不符时停止；核实访问权限和原始来源，不替换模型或跳过检查。授权需要 token 时通过 hf 账户在主机本地执行 `hf auth login`，不写入仓库、脚本和聊天。
- 如果没有构建环境，下载脚本用 uv 运行固定版 Hub 客户端。完成构建后直接复用构建环境。建议先构建。执行下载或校验需要独占维护锁。
