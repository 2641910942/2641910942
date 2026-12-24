# 企业钉钉登录与个人推理 API Key

本功能是现有 HyperFlare 网关的可选扩展，不改变 1214 模型、TP8 / 双 TP4、动态 KV 调度、管理面密钥或 Docker 员工网桥密钥。员工门户和 API 使用同一 HTTPS 域名或两个受信任的 HTTPS 域名，员工只得到自己的 Key、OpenAI Base URL 与模型名。

## 流程与安全边界

- 钉钉工作台：打开 `/employee/workbench`，调用微应用免登授权码，后端使用本企业应用 accessToken 换取员工 userid，再查询企业通讯录。
- 浏览器扫码：打开 `/employee/`，选择钉钉登录。后端验证一次性 state，在钉钉换取用户 accessToken，解析 unionId，并用企业应用身份将其映射成该企业的真实员工 userid 后验证通讯录。
- 两条路径都拒绝未激活或不在许可部门的账号。本企业应用的通讯录权限/可见范围须正确；可选配置额外的直属部门 ID 白名单（不自动包含子部门）。
- 每个员工拥有一把独立的随机 256-bit 推理 Key，有效期 90 天。首次签发或轮换时只显示一次明文，数据库只保存 SHA-256 和末 6 位。轮换/撤销立即阻止旧 Key 的新请求，已进入队列的旧 Key 在分配引擎前再次校验；已开始生成的流不强制中断。
- 服务每 5 分钟核对企业通讯录，确认离职、账号不再激活或超出授权范围则撤销旧 Key；钉钉接口不可用时不会延长成员授权，从最后一次成功核验起最多 15 分钟后拒绝该员工的新请求。已在执行的流不强制中断。
- 浏览器会话为 8 小时，内存保存、重启失效，管理员禁用/重新启用时会使旧会话永久失效；OAuth/免登 state 必须与浏览器安全 Cookie 对应、10 分钟内单次消费。POST 签发/撤销/退出要求 CSRF。仅工作台免登页面加载钉钉 SDK（优先新版 requestAuthCode，旧客户端保留受支持的免登 API 回退），不在签发 Key 的页加载任何第三方脚本。
- 旧的运维 API Key 与 Docker 员工 Key 按原逻辑继续使用，员工 Key 不得调用管理面或从专用员工 Docker 网桥冒用 worker 身份。所有员工仍走同一个现有全局并发与动态 KV 排队机制；本版本统计实际用量，但不设个人计费/额度。
- 门户用户 hf-sso 与网关 hf-api 分离；网关只读凭据 DB，门户无法读取传统 API/面板 Key 或模型目录。生产使用 HTTPS、安全 Cookie、限制请求频率；不记录回调 URL、Key、Cookie 或用户 accessToken。
- 不依赖钉钉 accessToken 作为推理 Key，也不将其发送给员工；不自动创建或发布企业应用。
- 管理看板增加独立的「员工管理」页，通过仅 hf-panel 用户可访问的本机 Unix socket 查看名单及执行单人启用/禁用/撤销；无需读取员工 Key 数据库或调用 root/systemd。

## 1. 钉钉开放平台（需要企业管理员）

在 [钉钉开发者后台](https://open.dingtalk.com/) 建立 **企业内部应用**，添加网页应用能力。将应用可见范围设为允许使用推理服务的员工或部门；只申请必要的通讯录个人信息/组织用户基本信息以及部门/员工列表读权限，以实际权限页面和下面的 API 测试为准。

假设实际域名为 `llm.example.com`（只是示例，不是上线地址）：

| 配置 | 内容 |
|---|---|
| 工作台手机/PC 首页 | `https://llm.example.com/employee/workbench` |
| 浏览器入口 | `https://llm.example.com/employee/` |
| 网页 OAuth 回调 URL | `https://llm.example.com/employee/callback` |
| OpenAI Base URL | `https://llm.example.com/v1` |

配置实际 HTTPS 回调和网页应用的安全域名，管理员确认应用可见范围及发布。获取本企业 CorpId、应用 Client ID/AppKey、Client Secret/AppSecret；**不要发到聊天、GitHub 或 shell 命令行**。

相关接口（按钉钉官方 API 入口核对权限和实际返回）：
- [微应用免登授权码 JSAPI](https://open.dingtalk.com/tools/explorer/jsapi?id=11723)、[企业内部网页应用免登](https://open.dingtalk.com/document/orgapp/tutorial-obtaining-user-personal-information)
- [获取用户 token](https://open.dingtalk.com/document/orgapp/obtain-user-token)、[用户通讯录个人信息](https://open.dingtalk.com/document/orgapp/dingtalk-retrieve-user-information)
- [企业内部应用 token](https://open.dingtalk.com/document/app/obtain-the-access_token-of-an-internal-app)、`/topapi/v2/user/getuserinfo`、`/topapi/user/getbyunionid`、`/topapi/v2/user/get`

浏览器扫码的授权范围为 openid；服务端须实际具备上述应用级读取权限。首次正式联调应使用一个授权员工、一个非本企业/非授权部门账号，并实际验证手机号等不必要的个人字段不持久化。客户端版本、组织策略或应用未发布导致免登失败时，使用浏览器扫码入口；不要跳过企业成员校验。

## 2. 服务器安装（不启动 GPU、不开端口）

在目标服务器已部署基础网关与原私有管理看板、Git 快照已备份、非生产维护窗口内：

```bash
cd /srv/hf/app/inference
sudo ./ops/install-employee-sso.sh
sudoedit /srv/hf/employee-sso/config.json
```

安装脚本不启动服务。配置文件模板为 `employee-sso.example.json`，在服务器本地以 root 编辑；
`corp_id`、`client_id`、`client_secret` 必填，`portal_url` 必须以 `/employee/` 结束，`api_base_url` 必须以 `/v1` 结束。示例域名必须替换。确认文件 `root:hf-sso`、0640；数据库目录 `hf-sso:hf-api`、2750，DB 文件 0640，网关组无写权限。另建控制 socket 目录 hf-sso:hf-panel 2750、用量数据库 /srv/hf/telemetry/employee-usage.db 由 hf-api 写入、hf-panel 只读。不要把真实文件复制入仓库。

```bash
sudo -u hf-sso /usr/bin/python3 -B -c 'import dingtalk_sso as d; d.load_config(); print("SSO settings valid")'
sudo systemctl enable --now hf-employee-sso.service
sudo systemctl status hf-employee-sso.service --no-pager
```

服务只监听本机 `127.0.0.1:8788`。现有 API 网关需运行含员工鉴权的代码，旧部署在计划维护窗口按已有流程排空重启当前 `hf-api@tp8` 或 `hf-api@tp4`，不需要重启引擎/清空 KV。不要直接暴露管理端口或 GPU 后端。

## 3. 现有 HTTPS 反代中追加路由

以下片段合并到已经配置受信任 TLS 的 Nginx 服务；不要覆盖现有配置、不要暴露 8788/8000/8787，也不要自动改动防火墙。API 指向真实的 `access.json` 回环监听；示例为 8000。如果 API 已有 HTTPS 代理，只新增员工路由。

```nginx
# In http {} (one time):
limit_req_zone $binary_remote_addr zone=hf_employee_login:10m rate=10r/s;

# In existing HTTPS server {}:
location ^~ /employee/ {
    # OAuth callback carries a one-time code; do not log requests or query strings.
    access_log off;
    limit_req zone=hf_employee_login burst=20 nodelay;
    client_max_body_size 2k;
    proxy_pass http://127.0.0.1:8788;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_read_timeout 45s;
}
location ^~ /v1/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_read_timeout 1800s;
    proxy_send_timeout 1800s;
    client_max_body_size 16m;
}
```

验证 `nginx -t` 后才在已授权窗口 reload；生产网关仍使用现有内网/防火墙策略。客户端 URL 必须真实可访问，推荐公司内网/VPN 或受保护的 HTTPS 入口，不能直接公开 GPU 和控制面。

## 4. 员工与管理员的使用

员工登录后点击「生成个人 API Key」，立即保存并填写到 OpenAI 兼容客户端：
- Base URL: 门户显示的 `https://.../v1`
- API Key: 门户当次显示的 `hf_emp_…`（该前缀不能设置成传统主 API Key）
- Model: `DeepSeek-V4.1-Flash-1214`

不要用截图分享 Key；遗忘时旋转而不是读取旧密钥。为避免 Key 进入 shell history，实际探测由客户端安全输入或保存在受权限控制的本地配置。门户退出只结束网页会话，并不撤销正在使用的推理 Key。

管理员也可以进入原看板「员工管理」，按姓名/员工 ID 或部门筛选，并单独禁用、启用、撤销 Key 或手动触发同步；操作立即通过本地受限接口执行，与 GPU 在线状态无关。看板不展示 Key 明文。最近管理操作记录时间、员工、动作及来源（共享管理密钥并不代表具体管理员个人身份）。

管理员备用 CLI（列出用户名、末尾和授权状态，不显示 Key）：

```bash
cd /srv/hf/app/inference
sudo -u hf-sso /usr/bin/python3 -B employee_portal.py list
sudo -u hf-sso /usr/bin/python3 -B employee_portal.py revoke USERID
sudo -u hf-sso /usr/bin/python3 -B employee_portal.py disable USERID
sudo -u hf-sso /usr/bin/python3 -B employee_portal.py enable USERID
```

`revoke` 撤销当前 Key，仍可登录再签发；`disable` 阻止再次签发；`enable` 不恢复旧 Key，必须重新通过钉钉身份认证。更换钉钉组织需另行迁移/清理原数据库，程序拒绝复用已绑定另一 CorpId 的 DB。


### 组织架构同步与用量口径

- 钉钉企业内部应用启动后全量递归拉取应用可见部门树（根部门 ID 1，`/topapi/v2/department/listsub`）和部门员工分页（`/topapi/v2/user/list`），之后每 15 分钟重新同步。管理员可手动同步。需在钉钉后台授予相应通讯录和部门读取范围；无法读取完整树时保留最后一次成功快照并显示错误。部门内未登录员工预先列出，但不会预签发 Key 或获得推理权限。跨部门人员按 userid 去重，保留全部部门归属；组织快照不覆盖手工禁用状态。
- 登录与续期仍由独立的企业成员详情验证决定，并按原 5 分钟检查、15 分钟失败关闭；组织同步不延长授权。同步确认未激活的人员立即撤销原 Key，未出现在本次可见通讯录的人员标记为未同步并由成员详情复核。配置的部门白名单仍是直属部门限制。
- 只有个人员工 Key 的 chat/completions 请求计入个人统计，主 Key/数字员工共享 Key 保持原样，models 探测不算生成用量。输入/输出 Token 来自实际引擎 OpenAI usage 字段，缓存 Token 仅在实际上报时累计。对员工 stream=true 请求，网关内部请求标准 `stream_options.include_usage=true`，因此员工客户端可能收到额外的标准 usage 末尾 SSE 帧；不更改消息、工具参数、模型或输出正文。非员工调用的原请求和流不变。
- 按北京时间今日与跨重启累计展示请求、输入/输出 Token、最近使用、计量覆盖（收到最终 usage 的请求数 / 总请求数）。失败、断开、缺失 usage、超大非流式响应和进程异常导致的未计量请求不按零 Token 或估算补记。用量库不可写时拒绝员工新请求，传统运维 Key 和 Docker 员工 Key 不受影响。切换企业时独立归档旧凭据库和用量库，避免不同企业的 userid 混淆。
- 组织名单、计量数据只向持有独立管理 Key 的原私有看板开放；只保存员工标识、必要部门和数值统计，不保存消息/回复、钉钉 accessToken 或个人 API Key 明文。

## 5. 验收及回退

本仓库离线测试覆盖 OAuth/免登回调、state/Cookie/CSRF、组织校验、部门白名单、双员工隔离、Key 哈希、即时轮换/撤销、目录失效、真实 HTTP 网关和模拟 SSE 后端、组织树分页与多部门去重、独立员工用量、受限管理接口及看板。仍需在你的企业应用与真实服务器联调，检查 DingTalk SDK 客户端兼容性和授权接口真实响应、反代 HTTPS 与真实推理。`v1/models` 未授权应返回 401，员工正常返回 200，管理面不接受员工 Key。

回退：先撤销全部员工 Key（或停用网关的员工凭据 DB 读取路径并在维护窗口重启 API），然后关闭入口与 SSO 服务。只停门户不会立即吊销仍在有效期内的 Key，最长到成员授权 15 分钟超时。不要删除 DB 作为日常回退方法，先保留符合权限的备份。
