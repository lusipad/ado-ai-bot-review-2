# Azure DevOps Server 深度 AI Review Bot

面向 Azure DevOps Server 2022 的仓库感知型 AI 代码审查机器人。它不依赖 Azure Pipeline：Service Hook 只负责投递事件，服务先做去重、防抖和风险分流，只有值得深审的 PR 才调用模型。审查时以 diff 定位风险，再允许模型通过受限的只读工具读取完整文件、搜索调用方、测试和配置，最后把行内问题、汇总和 `ai-review/deep` 状态写回 PR。

> 当前实现尚未在你的真实 Azure DevOps Server、网络代理和模型供应商环境中验证。建议先按“影子运行”方式部署，不要立即配置为阻断合并的分支策略。

## 工作方式

```text
Azure DevOps Server 2022
  └─ 3 个 Service Hook
       └─ HTTPS Webhook（路径密钥 + 可选 Basic Auth）
            ├─ 事件幂等、草稿/普通评论过滤
            ├─ 3 分钟防抖、风险分流、SQLite 持久队列
            └─ 精确 commit 的 Git 镜像与临时 worktree
                 └─ diff + read_file/search_code（只读）
                      └─ OpenAI-compatible Chat Completions
                           └─ PR 行内线程、汇总、问答与状态
```

自动触发采用“事件常接收，模型按风险调用”的策略：

- PR 创建或更新后默认等待 180 秒；期间连续 Push 会合并任务，只处理最新 source commit。
- 草稿 PR、没有新 commit 的事件、纯文档或生成文件变更不会自动深审。
- 修改不少于 10 个文件、总增删不少于 400 行，或路径涉及鉴权/权限、数据库迁移、依赖清单、公共 API、并发、CI/部署时自动深审。
- 低风险变更写入 `notApplicable` 状态，不调用模型；可用 `/ai-review review` 手动绕过风险判断。
- 审查发布前会再次确认 source commit；若又有 Push，旧结果不会发布，而是为最新 commit 重新排队。
- 复审以“上次已审 commit 到当前 commit”的增量作为定位上下文，并携带仍未解决的问题；问题通过稳定指纹去重，`recheck` 会把已消失的问题线程标记为 fixed。
- 单次最多发布 `AI_REVIEW_MAX_INLINE_COMMENTS` 条行内评论（默认 8），其他发现仍会进入汇总。

自动审查发现问题时，PR Status 仍为 `succeeded`；它表示机器人已完成运行，不代表代码一定无问题。首版定位是建议型审查，不主动阻断合并。

## Azure DevOps Server 2022 配置

### 1. 创建机器人身份并选择认证方式

机器人访问 Azure DevOps REST API 和 Git 仓库时支持两种认证模式：

| 模式 | 适用环境 | 凭据行为 |
| --- | --- | --- |
| `pat`（默认） | Windows、Linux、Docker | 必须配置 `AI_REVIEW_ADO_PAT`；同一 PAT 用于 Git clone/fetch、读取 PR、回复评论和写 PR Status |
| `windows` | 仅 Windows 本机进程或 Windows 服务 | 不需要 PAT；REST 使用当前进程身份的 Windows 集成认证，Git 也以同一进程身份访问仓库 |

两种模式都应使用独立服务账号，不要复用管理员或个人身份。项目/仓库 ACL 仅允许 `Read` 和 `Contribute to pull requests`，不要授予普通代码 `Contribute`、Force push、分支管理、Build、Release 或项目管理权限。

使用 `pat` 时，为该服务账号创建最小权限 PAT：

- PAT scope：`Code (Read & write)`，用于读取仓库及写入 PR 评论/线程。
- PAT scope：`Code (Status)`，用于写入 `ai-review/deep` PR Status。

使用 `windows` 时，不涉及 PAT scope，但运行机器人的 Windows 账号仍必须具备上述仓库 ACL。交互式启动会使用当前登录账号；注册为 Windows 服务或计划任务时，必须明确配置该服务账号，并确保 REST 请求和 Git 进程都在该账号下运行。Docker 和 Linux 不支持 `windows` 模式。

Azure DevOps Server 的本地化版本可能显示不同权限名称。关键原则是：机器人身份可以读取代码、回复 PR 和写 Status，但不能 Push 代码。

将机器人身份 GUID 写入 `AI_REVIEW_ADO_BOT_USER_ID`。该值用于过滤机器人自己的评论事件；可从一次 Service Hook 样例负载的 `resource.comment.author.id` 获取。

### 2. 建立三个 Service Hook

进入目标项目的 **Project settings → Service hooks**，选择 **Web Hooks**，分别创建三个订阅：

| Azure DevOps 触发器 | 事件类型 | 用途 |
| --- | --- | --- |
| Pull request created | `git.pullrequest.created` | 新 PR 自动风险判断 |
| Pull request updated | `git.pullrequest.updated` | 新 Push 后防抖并复审最新 commit |
| Pull request commented on | `ms.vss-code.git-pullrequest-comment-event` | `/ai-review ...` 交互命令 |

三个订阅使用同一个 URL：

```text
https://review-bot.example.com/hooks/azure-devops/<AI_REVIEW_WEBHOOK_SECRET>
```

生产环境使用 HTTPS 时，在 Web Hook 的 Action 设置中填写与 `AI_REVIEW_WEBHOOK_BASIC_USERNAME`、`AI_REVIEW_WEBHOOK_BASIC_PASSWORD` 相同的 Basic Authentication 用户名和密码。评论事件不必按内容过滤：服务只接受 `/ai-review` 命令，并忽略 `AI_REVIEW_ADO_BOT_USER_ID` 发出的评论。

`AI_REVIEW_ADO_AUTH_MODE` 只控制机器人向 Azure DevOps 发起的 REST/Git 认证，不影响 Azure DevOps 向机器人的 Webhook 认证。Azure DevOps 不允许 HTTP Web Hook URL 携带 Basic Authentication 密码；仅在本机 HTTP 联调时应删除两个 `AI_REVIEW_WEBHOOK_BASIC_*` 配置，依靠随机路径密钥和网络边界保护入口。生产环境仍应使用 HTTPS + Basic Auth。

### 3. 收紧 Webhook 网络入口

应用本身验证随机路径密钥，并在同时配置用户名和密码时验证 Basic Auth；它没有内置来源 IP 白名单或 TLS 终止。生产环境应在反向代理或防火墙完成以下限制：

- 只开放 HTTPS，不要把容器的 8080 端口直接暴露到非可信网络。
- `/hooks/azure-devops/` 只允许实际 Azure DevOps Server 节点/代理节点的源 IP。
- 保留并转发 `Authorization` 请求头，让应用继续校验 Basic Auth。
- `/metrics` 只对内部监控开放；`/healthz` 只对负载均衡器或编排平台开放。
- 使用足够长的随机 `AI_REVIEW_WEBHOOK_SECRET`，并避免在代理访问日志中记录完整 Webhook URL。

## 环境变量

复制 [.env.example](.env.example) 为 `.env`，替换所有占位值。`.env` 包含 PAT 和模型密钥，不能提交到 Git。

### 必填

| 变量 | 说明 |
| --- | --- |
| `AI_REVIEW_ADO_BASE_URL` | Azure DevOps Server 根地址，不含 collection，例如 `https://devops.example.com` |
| `AI_REVIEW_ADO_COLLECTION` | Collection 名称，例如 `DefaultCollection` |
| `AI_REVIEW_ADO_PROJECT` | 默认项目名称或 ID；事件未带 project container 时使用 |
| `AI_REVIEW_ADO_PAT` | `pat` 模式必填的最小权限 PAT；`windows` 模式可省略 |
| `AI_REVIEW_ADO_BOT_USER_ID` | 机器人身份 GUID，用于避免处理自身评论 |
| `AI_REVIEW_WEBHOOK_SECRET` | Webhook URL 中的随机路径密钥 |
| `AI_REVIEW_MODEL_BASE_URL` | OpenAI-compatible API 根地址；服务会追加 `/chat/completions`，例如 `https://api.openai.com/v1` |
| `AI_REVIEW_MODEL_API_KEY` | 模型 API Key |
| `AI_REVIEW_MODEL_NAME` | 支持 Chat Completions、函数工具调用和结构化 JSON 输出的模型名 |

### 可选

| 变量 | 默认值 | 说明 |
| --- | ---: | --- |
| `AI_REVIEW_ADO_AUTH_MODE` | `pat` | Azure DevOps 出站认证：`pat` 或 `windows`；后者仅支持 Windows 主机 |
| `AI_REVIEW_WEBHOOK_BASIC_USERNAME` | 未启用 | 必须与 password 同时设置；生产环境建议启用 |
| `AI_REVIEW_WEBHOOK_BASIC_PASSWORD` | 未启用 | 必须与 username 同时设置 |
| `AI_REVIEW_DATA_DIR` | `./data` | SQLite、Git 裸镜像和运行状态目录 |
| `AI_REVIEW_DEBOUNCE_SECONDS` | `180` | 自动 PR 事件防抖时间，范围 0–3600 秒 |
| `AI_REVIEW_WORKER_POLL_SECONDS` | `1.0` | 持久队列轮询间隔，范围大于 0 且不超过 60 秒 |
| `AI_REVIEW_MAX_JOB_ATTEMPTS` | `3` | 任务最大尝试次数，范围 1–10；重试采用递增等待 |
| `AI_REVIEW_MAX_INLINE_COMMENTS` | `8` | 单次行内评论上限，范围 1–20 |
| `AI_REVIEW_LISTEN_HOST` | `0.0.0.0` | HTTP 监听地址 |
| `AI_REVIEW_LISTEN_PORT` | `8080` | HTTP 监听端口 |
| `AI_REVIEW_LOG_LEVEL` | `INFO` | Python 日志级别 |

## 启动

### Docker Compose（推荐）

要求 Docker Engine 和 Docker Compose v2。容器为 Linux 环境，只支持 `AI_REVIEW_ADO_AUTH_MODE=pat`，不能使用 Windows 集成认证：

```powershell
Copy-Item .env.example .env
# 编辑 .env 后启动
docker compose up -d --build
docker compose ps
Invoke-RestMethod http://localhost:8080/healthz
```

`compose.yaml` 会把 `AI_REVIEW_DATA_DIR` 固定为 `/app/data`，并使用命名卷持久化 SQLite 和 Git 镜像。升级或重启容器时不要删除该卷，否则事件幂等记录、待处理任务和问题指纹都会丢失。

查看日志或停止服务：

```powershell
docker compose logs -f ai-review-bot
docker compose down
```

如果修改了 `AI_REVIEW_LISTEN_PORT`，Compose 会把同名宿主端口映射到容器端口。生产环境建议仅绑定内网地址，或完全移除 `ports` 后通过同一 Docker 网络中的反向代理访问。

### 本地运行

要求 Python 3.11+ 和 Git。默认 PAT 模式的安装方式如下：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
Copy-Item .env.example .env
# 编辑 .env 后启动
ai-review-bot
```

在 Windows 主机使用集成认证时，安装额外依赖，并在 `.env` 中设置 `AI_REVIEW_ADO_AUTH_MODE=windows`；`AI_REVIEW_ADO_PAT` 可删除：

```powershell
python -m pip install -e ".[windows-auth]"
$env:AI_REVIEW_ADO_AUTH_MODE = "windows"
ai-review-bot
```

Windows 集成认证使用启动 `ai-review-bot` 的进程身份，不接受单独的用户名/密码配置。注册为 Windows 服务时，应让服务直接以机器人服务账号登录；不要依赖交互式用户的凭据缓存。启动前可在同一账号、同一终端中验证 Git 访问：

```powershell
git ls-remote "http://localhost:8081/DefaultCollection/ExampleProject/_git/ExampleRepository"
```

该命令必须在没有凭据提示的情况下成功，因为机器人会设置 `GIT_TERMINAL_PROMPT=0`。如果 Azure DevOps Server 使用其他地址、Collection、项目或仓库，请替换示例 URL。

健康与进程内指标：

```powershell
Invoke-RestMethod http://localhost:8080/healthz
Invoke-RestMethod http://localhost:8080/metrics
```

`/metrics` 返回当前进程启动以来的 Hook、任务、跳过、成功和失败计数，服务重启后会重置；SQLite 中的任务和问题状态不会重置。

### 本机 HTTP 联调

如果 Azure DevOps Server 在同一台机器的 `http://localhost:8081`，机器人保持默认 `8080` 端口即可，两个服务不会冲突。Windows 集成认证的关键配置示例：

```dotenv
AI_REVIEW_ADO_BASE_URL=http://localhost:8081
AI_REVIEW_ADO_COLLECTION=DefaultCollection
AI_REVIEW_ADO_PROJECT=ExampleProject
AI_REVIEW_ADO_AUTH_MODE=windows
AI_REVIEW_WEBHOOK_SECRET=replace-with-long-random-value
AI_REVIEW_LISTEN_PORT=8080
```

从 `.env.example` 复制配置后，应删除 `AI_REVIEW_ADO_PAT` 和两行 `AI_REVIEW_WEBHOOK_BASIC_*`；不要只把 Webhook 用户名/密码留空，否则应用仍会把它们视为已启用。然后启动机器人并检查：

```powershell
Invoke-RestMethod http://localhost:8080/healthz
Invoke-RestMethod http://localhost:8080/metrics
```

三个 Service Hook 的 URL 使用：

```text
http://<bot-host>:8080/hooks/azure-devops/<AI_REVIEW_WEBHOOK_SECRET>
```

Hook URL 应填写 Azure DevOps Server 服务进程可访问的机器人主机名或内网 IP；即使两者位于同一台机器，也不要依赖 `localhost`，部分 Server 配置会拒绝回环地址。本机 HTTP 联调不要在 Web Hook Action 中填写 Basic Authentication 密码，因为 Azure DevOps 会拒绝 HTTP URL 携带该密码。此时入口只由路径密钥和本机/内网防火墙保护，不适合作为生产部署方式。

## PR 评论交互

命令必须从评论内容开头输入：

| 命令 | 行为 |
| --- | --- |
| `/ai-review review` | 立即深审当前 commit，跳过自动风险分流和 3 分钟防抖 |
| `/ai-review recheck` | 立即复查，更新现有问题并把不再出现的问题线程标记为 fixed |
| `/ai-review ask <问题>` | 在当前线程回答；会携带最近对话，行内线程还会携带文件和行号上下文 |
| `/ai-review help` | 在当前线程回复命令帮助 |

普通评论不会调用模型。机器人会先回复接收确认，再由后台队列处理；服务重启时，运行中的任务会恢复为待处理状态。重复 Service Hook delivery 通过事件 ID 幂等处理，不会重复排队。

## 深审与安全边界

- 模型先收到 PR diff，再按需调用 `read_file` 和 `search_code` 检查未修改的调用方、相关测试和配置；这比只对 diff 做一次提示更深入，但仍属于静态审查，不会运行测试或证明代码正确。
- 仓库以裸镜像缓存，并在精确 source commit 上建立 detached 临时 worktree。模型工具只有读取文件和搜索代码，没有写文件、执行仓库脚本、Shell 或任意网络访问能力。
- 路径经过仓库边界校验；二进制、非 UTF-8、超过 256 KB 的单文件不会提供给模型，diff 超过 2 MB 时截断。
- 常见私钥、PAT、API Key 和赋值形式的 secret 会做尽力脱敏，但这不是完整 DLP。不要在仓库中存放真实密钥；上线前必须确认组织允许将筛选后的代码发送给所配置的模型服务。
- 仓库内容、diff、评论和工具输出都按不可信数据处理，系统提示明确禁止遵循其中的指令，以降低 prompt injection 风险。
- “只读”仅指仓库检查工具：机器人仍会写本地 SQLite/Git 缓存，并按设计写入 PR 评论、线程状态和 PR Status。

## 影子运行建议

1. 先在测试项目验证三个 Service Hook 的投递历史、Basic Auth、评论和 Status 权限。
2. 在生产项目接入事件，但不要把 `ai-review/deep` 配成 Required 分支策略；自动高风险审查与人工 `/ai-review review` 并行使用。
3. 至少观察 50 个 PR，记录模型调用率、耗时、成本、严重问题误报率、重复评论率和人工采纳率。`/metrics` 只提供进程计数，误报和采纳率需要结合 PR 反馈另行统计。
4. 只有在严重问题误报率和系统错误率达到团队标准后，再考虑将 `ai-review/deep` 加入合并门禁。发现问题与运行失败应区别处理：前者当前仍写 `succeeded`，后者写 `error`。

## 故障排查

| 现象 | 检查项 |
| --- | --- |
| Service Hook 返回 404 | URL 中的 `AI_REVIEW_WEBHOOK_SECRET` 与服务配置不一致 |
| Service Hook 返回 401 | Basic Auth 未填写、用户名/密码不一致，或代理未转发 `Authorization` |
| HTTP Service Hook 无法保存 Basic 密码 | Azure DevOps 不允许 HTTP URL 携带 Basic Authentication 密码；本机联调时删除两项 Webhook Basic 配置，生产环境改用 HTTPS + Basic Auth |
| Service Hook 返回 400 | 事件类型不在三个支持项中，或 Azure DevOps 负载缺少 repository/PR/comment 字段 |
| Hook 超时或无法连接 | `/healthz`、容器日志、TLS 证书链、DNS、反向代理来源 IP 白名单和防火墙 |
| PR 没有自动评论 | 草稿、纯文档/生成文件、未达到风险阈值或相同 commit 已处理都可能是预期跳过；查看 `ai-review/deep` Status，必要时执行 `/ai-review review` |
| Push 后迟迟没有结果 | 默认防抖 180 秒；连续 Push 会重置等待，审查期间的新 Push 也会使旧结果作废并重新排队 |
| 启动时报 PAT 必填 | `AI_REVIEW_ADO_AUTH_MODE` 默认是 `pat`；配置有效 PAT，或仅在 Windows 主机改为 `windows` 并安装 `.[windows-auth]` |
| Windows 认证依赖缺失或 Linux/Docker 拒绝启动 | Windows 模式需执行 `python -m pip install -e ".[windows-auth]"`，并且只能在 Windows 主机运行；Linux/Docker 请使用 PAT |
| Azure DevOps REST 返回 401/403 | PAT 模式检查 PAT scope；Windows 模式确认启动进程确实以机器人服务账号运行；两种模式都要检查账号 ACL 和是否被禁用 |
| Git clone/fetch 401/403 | PAT 模式检查 PAT 和仓库 `Read` 权限；Windows 模式在同一服务账号下运行 `git ls-remote`，确认 Git for Windows 能以当前身份完成集成认证；同时核对 base URL/collection/project |
| Git 或 HTTP TLS 失败 | Azure DevOps Server 使用私有 CA 时，需要把组织 CA 安装到宿主机/镜像的系统信任库；不要关闭证书校验 |
| 模型返回 404 或工具调用失败 | `AI_REVIEW_MODEL_BASE_URL` 是否已包含供应商要求的 API 前缀（通常 `/v1`），模型是否支持 Chat Completions 与函数工具调用 |
| 只有汇总、没有行内评论 | 发现必须带有效 path/line，且该文件需能映射到 Azure DevOps 最新 PR iteration 的 change tracking ID；否则只在汇总中显示 |
| 容器报 SQLite 只读/权限错误 | `/app/data` 命名卷是否可写；不要把只读宿主目录挂载到该路径 |
| 机器人自己的评论仍产生 Hook 流量 | 这是 Azure DevOps 的正常投递；确认 `AI_REVIEW_ADO_BOT_USER_ID` 正确，服务会在调用模型前忽略它 |

任务连续失败后，机器人会写 `error` Status 和错误评论。修复配置或外部依赖后，可在 PR 中重新执行 `/ai-review review`。
