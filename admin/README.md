# 全员 API 与钉钉个人工作台

适用于 Ubuntu 24.04、单机 TP8 或双 TP4，共用一个网关。所有持久化数据放在 `/src`。员工仅使用公司 HTTPS 入口，运维人员通过 SSH 访问管理端口。上线前请确认企业内应用、通讯录授权范围、域名、证书及员工数据留存政策。

| 使用者 | 入口 | 功能 |
|---|---|---|
| 员工 | `https://llm.example.invalid/staff/` | 登录本企业钉钉、领取或更换个人 Key、查看自己的用量和配额 |
| WorkBuddy、Harness | `https://llm.example.invalid/v1` | 用个人 Bearer Key 调用 `DeepSeek-V4.1-Flash-1214` |
| 管理员 | `http://127.0.0.1:8787/` → 员工与配额 | 调整默认规则、特例、停用与启用、按日周月查看排行 |
| 应用管理员 | 管理端 → API 接入 | 配置 HTTPS 别名、管理独立的手动客户端 Key |

上表域名为示例。[管理页模拟图](dashboard/company.png) · [员工桌面模拟图](dashboard/personal.png) · [员工手机模拟图](dashboard/staff-mobile.png)。下载 [index.html](dashboard/index.html) 可离线操作管理页。员工页必须由服务提供，登录状态只存在于本机服务内存中，刷新页面无需重新领取 Key。

## 授权数据升级

全新部署按下文执行。已运行旧版企业服务时，先在获准的维护窗口关闭员工入口和推理入口，排空在途请求，暂停相关写入服务。对授权、用量、主机设置和密钥做加密的一致备份，逐项核对停用记录及在职名单。全新安装会创建明确的初始策略。新版重装只校验已有策略。

- 从未绑定安装标识的老版本迁移时，确认备份完整、授权状态准确后，在 `/src` 下用 `sudo ./admin/ops/install-panel.sh --reviewed-legacy` 代替普通的第二个安装命令。此标志仅供一次性迁移使用。安装器保留原规则和撤销时间，将员工库关联到首次生成的安装标识。
- 如旧员工库已有记录但缺少策略文件，安装器停止。先恢复核实过的匹配备份。若确认历史从未创建过策略且无可恢复记录，先隔离归档旧授权数据，经管理员批准后建立全新授权环境，重新核验成员、停用名单和领 Key。不要临时写一份空策略。
- 备份时须同时保留 `company/control/policy.json`、`company/guard/policy.sha256` 及 `company/identity/staff.sqlite`。策略与摘要不符、文件缺失或安装标识不符时，暂停受影响的访问和发放。策略写入中断时恢复一致版本，重新核对已撤销凭据。摘要用于发现文件错配，无法判断整套备份是否过旧。禁止用旧版代码连接新授权库。
- 升级后检查主机探针，确认一名在职员工可调用、一名停用员工旧 Key 持续失效，再开放入口。不要修改任何服务账号对其他服务目录的写入权限。

## 部署顺序

1. 阅读 [上架手册](../llm/deepseek1214/RUNBOOK.md) 第 1–5 节。确认挂载、服务账号、代码版本、1214 核心和主网关。新机依次执行 `sudo ./admin/ops/install.sh`、`sudo ./admin/ops/install-panel.sh`，再启动选定模式。第二个安装器创建企业管理目录并注册员工服务，默认不开启钉钉入口。未接入钉钉时，已有手动客户端 Key 仍可使用配额和用量功能。
2. 旧机先备份配置、密钥目录、企业数据和原代码版本。确认无配置变更正在执行，在获准的维护窗口暂停入口、排空请求后更新。重跑两个安装器，旧企业库按上面的升级步骤执行。已运行的 hf-panel、当前模式的 hf-api 和已启用的 hf-staff 需要重启以加载新权限和代码。只重启 API 不会重启正在运行的引擎。不要同时运行两种模式。安装器不负责开放网络。
3. 在钉钉开放平台创建本企业的**企业内部应用**，启用网页登录，配置回调地址 `https://llm.example.invalid/staff/callback`，用正式域名替换示例。企业工作台首页可填 `https://llm.example.invalid/staff/`。配置并发布使用范围。只授予需要接入的部门或员工的通讯录读取范围，确认管理员已同意相关权限。
4. 开通下表对应的接口权限。授权入口使用 `openid`。企业应用的 AppKey / Client ID 与 AppSecret / Client Secret 需属于同一家企业。在目标机允许到钉钉 API 域名的 HTTPS 出站，在用户浏览器允许访问钉钉登录域名和回调站点。回调是浏览器跳转，可使用公司内网或 VPN。
5. 在主机使用受信任的终端写入凭据，不把密钥放进 Git、聊天、进程参数、命令历史、截图或浏览器代码。首次安装可执行下方命令。已有文件先核对并备份。若企业变更，先停用原企业的账号并隔离归档旧库，禁止直接沿用旧授权。

| 用途 | 请求 |
|---|---|
| 网页授权与换取用户令牌 | `login.dingtalk.com/oauth2/auth`、`POST api.dingtalk.com/v1.0/oauth2/userAccessToken` |
| 获取当前登录用户的基础信息与 unionId | `GET api.dingtalk.com/v1.0/contact/users/me` |
| 获取企业应用令牌 | `POST api.dingtalk.com/v1.0/oauth2/accessToken` |
| 按 unionId 查询本企业的 userid | `POST oapi.dingtalk.com/topapi/user/getbyunionid` |
| 复核企业成员的 unionid、激活状态和姓名 | `POST oapi.dingtalk.com/topapi/v2/user/get` |

```bash
cd /src
sudo sh -c 'umask 077; touch /src/admin/data/secrets/dingtalk.json'
sudo chown root:root /src/admin/data/secrets/dingtalk.json
sudo chmod 0600 /src/admin/data/secrets/dingtalk.json
sudoedit /src/admin/data/secrets/dingtalk.json
```

仅填写以下四个字段。`origin` 无路径、无末尾斜杠，端口需和浏览器访问的 HTTPS 地址一致。系统时钟应保持同步。

```json
{
  "clientId": "<企业内部应用 AppKey>",
  "clientSecret": "<企业内部应用 AppSecret>",
  "corpId": "<所属企业 CorpId>",
  "origin": "https://llm.example.invalid"
}
```

6. 将 [Nginx 模板](ops/nginx.conf.example) 中的监听地址、域名、公司 CIDR 和证书路径换成实际值。放到 `/src/admin/data/config/`，通过系统 Nginx 的 `http` 配置包含它。限制为公司网络，配置可信的 HTTPS 证书。只转发 `/staff/` 到 `127.0.0.1:8788`，只转发两个推理路由到回环网关。若网关改过端口同步修改代理。保留原始路径、Origin 头、回调参数与 Cookie，禁用访问日志、请求体记录、代理缓存和推理重试。不要转发 8787 管理端口、30000–30002 后端端口或 `/api/`。保护反代错误日志，避免记录回调查询参数。多人共用 NAT 地址时结合实测调整登录、页面和 API 的三个独立限速区。入口限流返回 429 和两秒重试提示。仅将限流时间和限流状态写入 `/src/admin/data/logs/ingress-429.log`，按运维规则轮转，不记录来源、请求参数和正文。个人账本不包含到达网关前的拒绝。

   基础安装器创建 `/src/admin/data/secrets/proxy.conf` 供 Nginx 和 hf-api 使用。不要展示该文件或公开 `nginx -T` 的输出。仅当代理以本机回环地址连接、覆盖客户端来源头且提供匹配凭据时，网关记录入口 IP。调整凭据后需同步重载 Nginx 和重启 API。
7. 在已获准的变更窗口完成下列验证。示例假定 Nginx 已安装并运行。员工服务独立于 GPU 服务。验证完再设开机启动。

```bash
sudo systemctl daemon-reload
sudo systemctl start hf-staff.service
sudo systemctl is-active hf-staff.service hf-panel.service
sudo nginx -t && sudo systemctl reload nginx
curl --fail --silent --show-error https://llm.example.invalid/staff/ -o /dev/null
curl -sS -o /dev/null -w '%{http_code}\n' https://llm.example.invalid/staff/me
# 未登录应返回 401
sudo systemctl enable hf-staff.service
```

8. 在管理端「API 接入」配置客户端 HTTPS 别名。员工页默认显示 `origin` 加 `/v1`，已配置的别名优先。必须核对别名属于受信任的推理站点。变更显示地址不会自动修改反向代理。禁止把主 Key 或 panel.key 分给员工。

## 员工使用与验收

- 在企业网络打开 `/staff/`，点「使用钉钉登录」。首次登录自动建档，一人一把有效 Key。「领取 API Key」只展示一次明文，复制至客户端的安全凭据存储后点击隐藏。页面提供 Base URL 和模型名。遗失时点击「更换 Key」，之前的 Key 对新请求立即失效，历史用量和配额保留。退出网页会销毁登录会话，不影响已配置的 API 客户端。
- 客户端使用 OpenAI Chat Completions 协议。保留 1,048,576 上下文上限，短任务显式设置合理的 `max_completion_tokens` 或 `max_tokens`，避免按满窗口排队。多设备和多子任务共享同一配额。遇到 429 按 `Retry-After` 加随机退避，防止 SDK 和任务框架双重重试。
- 上线验收用两名已授权员工和一名未授权人员，两个独立浏览器会话。核验跨企业登录被拒、无法更换他人的 Key、员工只见自己的数据、管理页显示两名用户且无明文。分别请求模型列表、一次 JSON、一次流式请求。核对输出和回执，等待管理页约 5 秒、个人页约 10 秒刷新。更换 Key 后验证旧 Key 返回 401。管理员停用后不能重新领取，重新启用后必须换新 Key。
- 低峰时暂设单人基础 1、含借用最大 2、排队 1。发 4 个重叠请求，预期执行 2、等待 1、第 4 个返回 429。调到 3 后验证队列自动推进，切回原设置，核对「网关已生效」及 API、引擎 PID 均未变。全局资源不足时实际执行数会更少。验收期间避免使用真实业务数据。

## 调度与计量口径

| 参数 | 初始值 | 作用 |
|---|---:|---|
| 基础并发 | 4 | 每人或每个手动客户端 Key 的优先额度，范围 1–64。全局资源不足时无法保证同时兑现 |
| 空闲共享与总上限 | 开，16 | 基础名额用完后，仅在没有可执行的基础请求时借用。上限包括基础名额，最高 64。关掉全局共享会覆盖个人借用开关 |
| 单人排队 | 16 | 0–128，0 表示不排队。另受全局 128 队列、上传与请求体预算、等待时限约束 |
| 加权公平调度 | 开，权重 1 | 同类等待者每次放行累计 1 / 权重，先服务累计值较小者。1–5 的权重影响轮次，不扩大硬上限 |
| 短请求与提级 | 64K，15 秒 | 同轮次内优先可放下的短任务。等待达阈值后优先于同档未提级任务，仍受 KV、引擎槽位和队列超时限制 |
| 异常提醒 | 每分钟 60 次，重复或失败 5 次 | 按最近 60 秒的完成数和相同请求体的进程内摘要提示高频、疑似重试和错误集中。等待且已用满基础额度提示拥堵。提示不封号 |

默认规则和每个账号的基础、总上限、共享、排队、权重可在「员工与配额」修改。个人特例保存完整五项，「恢复默认」会重新跟随默认规则。多人同时编辑时按版本检查冲突。网关每次受管鉴权和约每秒采样时读取策略。页面显示网关实际回执。下调上限后让在途请求自然结束，超额等候可能收到 429。管理员停用会阻止新鉴权，已进入队列的禁用账号也会被拒绝。单纯换 Key 不取消已获准的请求。主机探针 Key、Docker 数字员工使用各自原有路径，不计入员工排行。手动 Key 和钉钉身份相互独立，避免给同一人分配多把凭据。

统计按北京时间请求结束日归档，本周从周一开始，本月从 1 日开始。计入通过鉴权和基本长度校验并进入推理网关的聊天请求。模型列表、鉴权失败、代理层拒绝不计。失败包括网关 429 和中断，不能重复相加。缓存命中 Token 已包含在输入中。总量为输入加输出，命中率为命中量除以输入量。

非流式按后端 JSON 的 `usage` 统计。受管 Key 的流式请求如未要求用量，网关仅向后端补充 `stream_options.include_usage=true`，转发时过滤额外的独立用量事件。显式请求用量的客户端会收到原始回执。无回执或超出解析上限的响应计入缺失，无估算补账。非流式解析上限 8 MiB，SSE 单行上限 1 MiB。进程崩溃、磁盘故障或未收到最终回执可能少计。网关会显示本次启动累计写入失败数。此看板用于运营分析，未实现可对账的财务计费。

## 安全、运维和恢复

| 数据 | 唯一写入服务 | 保护措施 |
|---|---|---|
| `company/control/policy.json` | hf-panel | 原子替换、版本校验、读取生效回执 |
| `company/guard/policy.sha256` | hf-panel | 与授权策略配套的内容摘要 |
| `secrets/proxy.conf` | root | 0640，供 Nginx 主进程和 hf-api 认证来源 |
| `company/identity/staff.sqlite` | hf-staff | 企业和 unionId 派生的稳定账号、姓名、userid、验证时间及高熵 Key 摘要 |
| `company/usage/daily.sqlite` | hf-api | 按账号和天聚合的 SQLite 计数，不保存对话、回复和原始请求体 |
| `telemetry/live.json` | hf-api | 连接及最近一分钟状态快照，超过 6 秒视为过期 |
| `secrets/dingtalk.json` | root | 0600，通过 systemd `LoadCredential` 仅交给员工服务 |

以上路径均相对于 `/src/admin/data`。企业目录由 hf-company 组内受信服务只读共享，子目录仅相应服务可写。身份及用量库长期累计，按公司留存政策定期归档和清理。用 SQLite 备份接口在安全目录生成一致快照，或排空并停止对应写入服务后备份。备份应加密，仅授权运维可读。

- 回调使用一次性 state 和浏览器绑定，5 分钟有效。会话有效期 8 小时，Cookie 设置 Secure、HttpOnly 和 SameSite=Lax。领取和退出要求同源及 CSRF 校验。钉钉用户令牌不落盘。
- 登录时校验企业应用通讯录，后台每 5 分钟扫描，对距上次验证至少 1 小时的成员重新核验。登录和后台复核确认离职、失活或身份不符时，按企业和已核实身份撤销旧 Key 及旧会话。复职后重新登录并领取。接口异常时不延长验证，超过 24 小时未验证的 Key 会被拒绝。需要立即收回权限时由管理员点「停用并撤销」，不要等待定时任务。
- 登录异常先核对正式域名、回调、企业应用权限、通讯录范围、浏览器 Cookie 和主机时间，再检查 `sudo journalctl -u hf-staff.service`。更换应用密钥后重启 hf-staff，现有网页会话失效。仅停员工服务不会立刻阻止已发的 Key。
- 回滚前暂停外部入口，核对备份和当前授权差异，保留已撤销名单。还原旧库可能复活旧凭据，先重新核验撤销、轮换及在职状态。旧代码无法识别钉钉 Key 或带稳定账号字段的新手动 Key 清单，应使用同一版本的代码与匹配备份。策略文件损坏时恢复已审核版本，禁止通过删库、删除策略或公开管理端口绕过问题。
