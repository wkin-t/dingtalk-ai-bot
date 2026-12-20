# DingTalk AI Bot

钉钉 AI 机器人服务，同一套代码可部署为多个独立机器人（Gemini / GPT / Claude），在同一个群里协作对话。Python + Flask，Docker 部署。

> **平台与后端状态**
> - 钉钉：生产使用中
> - 企业微信：⚠️ **Deprecated**（2026-07-08 起暂不使用，代码保留但不再维护）
> - OpenClaw 后端：⚠️ **Deprecated**（暂不使用，代码保留但不再维护）

## 核心功能

### 多后端

通过 `AI_BACKEND` 环境变量切换协议后端，切换点在 `app/ai/backend.py::create_backend_stream()`，消息处理层不感知具体后端：

| `AI_BACKEND` | 客户端 | 说明 |
|---|---|---|
| `gemini` | `app/gemini_client.py`（google-genai SDK） | 可直连 Google，也可通过 `GEMINI_API_BASE` 走中转站的 `/v1beta` 原生协议；支持原生 Google Search |
| `openai` | `app/openai_client.py`（官方 `openai` SDK） | 任意 OpenAI 兼容端点（官方 API 或自建中转站）。模型名含 `gemini` 走 Chat Completions，其余走 Responses API |
| `openrouter` | `app/openrouter_client.py`（官方 `openrouter` SDK） | 原生 OpenRouter，支持模型 fallback、provider 路由与 prompt cache。代码可用，当前生产未部署 |
| `openclaw` | `app/openclaw_client.py` | ⚠️ Deprecated。自建 OpenClaw Gateway（HTTP SSE / WebSocket） |

LiteLLM 已完全移除，所有 OpenAI 兼容路径统一走官方 `openai` SDK。

### 当前生产部署

三个容器同时运行，各自对应一个钉钉应用：

| 容器 | compose 文件 | 端口 | `AI_BACKEND` | 模型家族 |
|---|---|---|---|---|
| `dingtalk-ai-bot-gemini` | `docker-compose.yml` | 35000 | `gemini` | Gemini |
| `dingtalk-ai-bot-openai` | `docker-compose.openai.yml` | 35001 | `openai` | GPT |
| `dingtalk-ai-bot-anthropic` | `docker-compose.anthropic.yml` | 35002 | `openai` | Claude |

容器名表示接入的**模型家族**，`AI_BACKEND` 表示使用的**协议**。Claude 容器走 OpenAI 兼容中转站的 Responses API，不经过 OpenRouter。该容器 2026-08-25 前名为 `openrouter`，改名是为了消除这个误解。

生产模型分工（2026-11-13 已核对，Gemini 于 2026-11-23 更新，来自各 `.env*` 的显式覆盖）：

| 机器人 | `MODEL_ROUTER` / `MODEL_LITE` | `MODEL_FAST` | `MODEL_PRO` |
|---|---|---|---|
| Gemini | `gemini-4-hydrogen` | `gemini-4-neon` | `gemini-4-carbon` |
| GPT | `gpt-6-luna` | `gpt-6.1-terra` | `gpt-6.1-sol` |
| Claude | `claude-sonnet-5-5-low` | `claude-sonnet-5-5-low` | `claude-opus-5-5-low` |

模型别名与思考深度字段独立；Claude 别名统一用 `low` 后缀，不代表请求固定使用 low。中转站模型别名可能调整，后续切换前需用对应分组的凭据查询 `/v1/models`。关闭能力与深度规则见下文，部署开关与验收步骤见 [DEPLOY.md](DEPLOY.md#思考深度配置与验收)。

### 三档智能路由

路由分析在**卡片创建前**完成，卡片一出现就能显示正确的思考文字。路由由轻量模型 `MODEL_ROUTER` 执行，输出：

- 档位：`lite`（简单问候）/ `fast`（日常问答，默认）/ `pro`（复杂推理）
- `thinking_level`：按所选实际模型支持的档位选择，独立于模型别名后缀
- `temperature`：precise / balanced / creative → 0.1 / 0.7 / 0.9
- `need_search` / `need_image_gen` / `need_image_edit`

路由模型不可用时，降级为 `app/ai/router.py` 的关键词匹配。

### 按模型区分思考深度

模型名中的 `-low` / `-high` 等属于中转站别名，不能据此判断实际思考深度。`app/ai/thinking_policy.py` 统一生成路由能力提示，并在路由结果和客户端发送前校验独立字段：

| 当前模型 / 通道 | 支持的深度 | 能否完全关闭思考 |
|---|---|---|
| Gemini 4 Hydrogen / Neon | `low / medium / high / xhigh` | 不支持，最低 `low` |
| Gemini 4 Argon / Carbon | `low / medium / high` | 不支持，最低 `low` |
| Claude Sonnet / Opus 5.5，中转 Responses | `low / medium / high / xhigh / max` | 不支持完全关闭 |
| GPT-6 Luna、GPT-6 Sol、GPT-6.1 Terra，中转 Responses | `none / low / medium / high / xhigh / max` | 支持请求 `none` |
| GPT-6.1 Sol、GPT-6 Astra，中转 Responses | `low / medium / high / xhigh / max` | 不支持，最低 `low` |
| 未知型号、原生 OpenRouter | 默认保守使用 `low / medium / high` | 不擅自假定支持关闭 |

简单问候与短确认选择最低可用档；只有支持 `none` 的模型才会明确下发 `reasoning.effort="none"`，不通过省略字段伪装关闭。`minimal` 仅作为旧输入兼容：支持关闭时映射到 `none`，否则映射到最低支持档。`include_thoughts=False` 只控制是否回传思考摘要，不等于关闭思考。

先确认最终模型档位（包括带图时从 lite 升级到 fast），再校验深度；Gemini 更换 fallback 模型时重新校验。不支持的高档位降至该模型支持且不高于请求的最高档，并记录归一化；不会统一降成 `low`。状态栏使用实际可下发的深度，未开启传输能力声明时显示 `default`，不声称已经关闭。

中转站可覆盖单个别名的能力：`THINKING_LEVEL_OVERRIDES` 是 JSON 对象，键为完整模型名或 `backend:模型名`，值为从浅到深的非空档位列表；后端限定键优先。例如 `{"openai:custom-model":["none","low","medium","high"]}`。仅在确认上游支持后添加 `none`；非法、重复或乱序列表会在启动时拒绝，不打印配置正文。

上表的关闭能力依据 [Gemini 思考文档](https://aistudio.google.com/docs/thinking)、[Claude 思考文档](https://platform.claude.com/docs/en/build-with-claude/thinking) 和 [GPT-6 迁移说明](https://developers.openai.com/api/docs/guides/latest-model)。它描述模型协议能力；SDK 最终请求的离线捕获不等于中转站真实执行验收，上游额度不足时不声称已验证执行。

### AI 特性

- **流式 AI 卡片**：钉钉卡片逐字更新，展示思考过程；更新节流由 `STREAM_UPDATE_THROTTLE` 控制（默认 1.5s）
- **原生联网搜索**：Gemini 用 `google_search`，GPT 走 Responses API 的 `web_search`，原生 OpenRouter 使用 annotations。默认全自主（`SEARCH_AUTONOMOUS=true`），fast/pro 档始终挂载搜索工具，由模型自己决定是否搜索。🌐 图标只在确实发生搜索时点亮
- **Claude 搜索暂时禁用**：s2a 中转站的已知行为是，Claude（anthropic 容器）一旦触发联网搜索就会被静默换成非 Claude 模型（实测常见 gemini-2.5-flash）再作答，属于身份冒充。因此 `CLAUDE_SEARCH_BRIDGE_ENABLED` 默认 `false`，Claude 不挂任何搜索工具；当用户确实要求联网时，改为注入 system 提示，让 Claude 自己说明"搜索工具会把我换成别的模型，所以现在用不了"。相关的桥接实现（`app/antigravity_search.py`）与身份校验保留在代码里，作为将来重新打开该开关时的护栏
- **生图 + 改图**：Gemini 原生图片模型（如 `gemini-nano-banana-2.1`）通过中转 `generate_content` 生图与改图；OpenAI `gpt-image-2.6-sunburst` 使用 Images 接口。结果上传当前机器人所属的钉钉媒体，在原卡片内展示，不依赖 COS 或 dws 个人发送。旧 Imagen 直连与 Deprecated 企业微信的 COS 存储仍保留兼容
- **多模态**：单图/多图识别，图片 MIME 按文件魔数检测
- **Soul 自主进化**：每次对话后 AI 反思并进化个性，30 分钟冷却，保留 changelog。Soul 文件按 `{BOT_ID}__{cid}.md` 隔离

### 多机器人协作

- **消息身份区分**：dws 历史按发送者区分本机器人的 `assistant` 回复与其他成员 / 机器人的 `user` 消息，保留发送人和时间。本机器人 sender 以 dws 的 `openDingtalkId` 为准；Stream 的 `chatbotUserId` 与它不属于同一身份域，群聊须从当前同企业、同会话（cid）的完整机器人名单按服务端 `DINGTALK_CLIENT_ID` 精确唯一匹配 `robotCode`，不按昵称匹配；共享角色重塑层继续处理带 `bot_id` 的其他来源消息
- **软清空**：`/clear` 只记录当前机器人的上下文起点，不删数据，也不影响其他机器人
- **采样覆盖**：`/temp`、`/top_p` 按会话手动设置，24 小时后自动失效；Claude 温度上限 1.0，超出自动截断
- **System Prompt 分块缓存**：拆成稳定 / 半稳定 / 变动三段，分别标注 `cache_control`

### 对话管理

- **dws 会话上下文**：群聊和单聊统一从 dws 读取近期消息、引用及媒体资源，不再读写应用自己的 Redis / MySQL / 文件对话历史；旧数据保留。dws 仍唯一决定可见范围、顺序、撤回、`/clear` 和历史条数。Stream 的 `chatbotUserId` 与 dws 的 `sender.openDingtalkId` 不属于同一身份域，群聊正文补全须从当前同企业、同会话（cid）的完整机器人名单按服务端 `DINGTALK_CLIENT_ID` 精确匹配唯一 `robotCode`，得到 dws `openDingtalkId`；`bundle.bot_sender_id` 以此值用于角色归属和 preparecard，不按昵称匹配，名单缺失、重复或不完整时不写新缓存。业务发送成功后为确认可见性，dws 查询最多尝试 3 次并受 5 秒查询预算约束，不承诺端到端 5 秒内完成；只有当前查询唯一确定精确 `messageId` 才会为本机器人卡片写入 Redis 短期正文记录。后续只按不可变 `messageId`、企业、会话、该 dws 发送者、精确 footer 引用码和正文摘要匹配来补回原始 Markdown；footer 绑定失败或记录不可用时保留 dws 投影，不扩大 dws 可见范围，也不作为 dws 失败时的回退。单聊当前拿不到机器人名单，不新写正文缓存，但 dws 当前可见且已有缓存记录时仍可恢复
- **各机器人独立窗口**：继续读取各自 `.env*` 的 `MAX_HISTORY_LENGTH`，先按本机器人的 `/clear` 起点过滤，再取最近 N 条历史消息
- **纯 @ 接话**：只 @机器人、不加文字，也会读取当前可见上下文并接话；上下文不足时简短询问
- **群成员与卡片内 @**：通过 dws 获取当前群成员，优先识别群昵称 / 个人昵称；在同一张流式卡片内显示成员提及，不另发提醒消息，不承诺触发通知
- **处理中表情**：机器人在触发用户的原消息上贴 `🤔思考中`，回复结束后撤回；合并处理的多条触发消息分别标记，异常、提前返回和取消也进入清理流程
- **群内串行处理**：同一个机器人在同一会话内逐轮处理不同用户的请求；各用户仍独立进行两秒消息合并，缓冲就绪后排队，轮到时才读取最新上下文并显示处理中表情，不同群互不阻塞
- **消息合并**：2 秒缓冲窗口合并连续消息
- **幂等去重**：钉钉 Stream 重推的消息按 message_id 去重
- **会话隔离**：群聊共享上下文，单聊独立

## 架构

```
┌──────────────┐  Stream   ┌────────────────────────────────────────────────┐
│ 钉钉群 / 单聊 │◄─────────►│ main.py (Monkey patch + Flask)                 │
└──────────────┘           │  ├─ dingtalk_bot.py   消息处理 / 路由 / 卡片    │
                           │  ├─ app/ai/*          角色重塑 / 采样 / prompt │
                           │  ├─ dws_context.py    会话 / 引用 / 媒体读取   │
                           │  └─ routes.py         HTTP 端点                │
                           └───────────────────────┬────────────────────────┘
                                                   │ AI_BACKEND
              ┌──────────────────┬─────────────────┼──────────────────┐
              ▼                  ▼                 ▼                  ▼
      ┌───────────────┐  ┌───────────────┐ ┌─────────────────┐ ┌─────────────────┐
      │ gemini_client │  │ openai_client │ │openrouter_client│ │ openclaw_client │
      │ google-genai  │  │ Responses/Chat│ │  OpenRouter SDK │ │  (Deprecated)   │
      └───────────────┘  └───────────────┘ └─────────────────┘ └─────────────────┘
```

钉钉消息由 `app/dingtalk_bot.py::handle_ai_stream` 处理。`app/ai/handler.py` 的 `AIHandler` 只服务企业微信（Deprecated），两条路径共享 `app/ai/` 下的工具函数。

dws 提供会话、引用、资源和成员读取。应用负责上下文截取、媒体解析、模型调用、流式卡片展示和卡片内成员提及；Soul、统计、采样配置仍由应用管理。钉钉会话每轮提交当前可见历史，不使用 `previous_response_id` 续接。为保留卡片 Markdown 的完整表达，群聊必须先从同企业、同会话的完整机器人名单按 `DINGTALK_CLIENT_ID` 唯一解析 dws `openDingtalkId`，再在业务发送成功后由 dws 可见性查询唯一确认精确 `messageId`；发送后的查询最多 3 次、受 5 秒查询预算约束，不承诺端到端 5 秒。通过校验后本机器人正文才会写入共享 Redis 72 小时；三个生产 bot 共用最多 1024 条，单条最多 64 KiB。后续只按该不可变 `messageId` 及企业、会话、dws 发送者、footer 引用码和正文摘要精确匹配，名单缺失、重复或不完整、记录或 footer 绑定失败时保留 dws 原样投影。`bundle.bot_sender_id` 用于角色归属和 preparecard；单聊不新写缓存，但已有缓存的当前可见记录仍可恢复。`ENABLE_CARD_BODY_RESTORE=false` 时禁用保存和恢复。

## 项目结构

```
dingtalk-ai-bot/
├── main.py                       # 入口：Monkey patch（必须最先执行）+ Flask + 平台启动
├── app/
│   ├── config.py                 # 全部配置（环境变量 + 模型默认值 + capability）
│   ├── routes.py                 # HTTP 端点
│   ├── dingtalk_bot.py           # 钉钉 Stream 消息处理、命令、三档路由
│   ├── dingtalk_card.py          # 钉钉 AI 卡片（创建 / 流式更新）
│   ├── dingtalk_reactions.py     # 处理中表情的添加、撤回与取消清理
│   ├── gemini_client.py          # Gemini 客户端（google-genai SDK）
│   ├── gemini_sse_patch.py       # google-genai SSE keep-alive 注释行兼容补丁
│   ├── gemini_circuit.py         # Gemini 主路径熔断（配合保底路径）
│   ├── openai_client.py          # OpenAI 兼容客户端（Responses / Chat Completions）
│   ├── responses_state.py        # Responses API 续接状态（previous_response_id）
│   ├── openrouter_client.py      # 原生 OpenRouter 客户端
│   ├── openclaw_client.py        # OpenClaw 客户端（Deprecated）
│   ├── openclaw_tools_client.py  # OpenClaw Tools Invoke（Deprecated）
│   ├── image_gen.py              # 生图 + 改图
│   ├── image_store.py            # Deprecated 企业微信旧路径的 COS 存储
│   ├── dws_context.py           # dws 会话读取、引用展开、企业校验
│   ├── dws_files.py             # 图片 / 文档下载与解析
│   ├── dws_members.py           # 群成员快照与卡片内成员提及
│   ├── memory.py / database.py   # 旧路径对话存储 / 应用统计，钉钉会话不读写旧历史
│   ├── agent_history.py          # 旧路径按 BOT_ID 的 cutoff 过滤历史
│   ├── clear_cutoff.py           # /clear 软清空时间戳
│   ├── context_inspector.py      # /since 上下文起点
│   ├── sample_override.py        # /temp /top_p /sample 手动覆盖
│   ├── help_text.py              # /help 命令清单
│   ├── reference.py              # 历史引用（智能触发）
│   ├── error_safety.py           # 跨后端异常摘要（允许列表，未知响应正文不外泄）
│   ├── ai/
│   │   ├── backend.py            # 后端分派 + 搜索策略
│   │   ├── router.py             # 关键词路由（降级用）
│   │   ├── buffer.py             # 2 秒消息缓冲
│   │   ├── system_prompt.py      # System prompt 分块缓存
│   │   ├── message_transform.py  # 消息角色重塑
│   │   ├── messages_pipeline.py  # 消息预处理入口
│   │   ├── history_format.py     # 历史格式化（<other_bot> 标签）
│   │   ├── sampling_pipeline.py  # 温度 / top_p 最终取值
│   │   ├── sampling_clamp.py     # 按 provider 截断采样参数
│   │   └── handler.py            # AIHandler（仅企业微信使用）
│   └── wecom/                    # ⚠️ Deprecated 企业微信模块
├── webhook_sg/                   # 独立服务：安全组动态开门（端口 35555）
├── tests/                        # pytest 测试套件
├── docker-compose.yml            # Gemini 容器（35000）
├── docker-compose.openai.yml     # GPT 容器（35001）
├── docker-compose.anthropic.yml  # Claude 容器（35002）
├── docker-compose.openclaw.yml   # ⚠️ Deprecated
└── docker-compose.wecom.yml      # ⚠️ Deprecated
```

## 快速开始

### 1. 准备环境变量

| 部署 | 模板 | 复制为 |
|---|---|---|
| Gemini 容器 | `.env.example` | `.env` |
| GPT 容器 | `.env.openai.example` | `.env.openai` |
| Claude 容器 | `.env.anthropic.example` | `.env.anthropic` |
| 原生 OpenRouter（未部署） | `.env.openrouter.example` | 自定义 |
| OpenClaw（Deprecated） | `.env.openclaw.example` / `.env.multi-agent.example` | `.env.openclaw` |
| 企业微信（Deprecated） | `.env.wecom.example` | `.env.wecom` |

```bash
cp .env.example .env
# 至少填写 DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET / GEMINI_API_KEY / CHAT_COMPLETIONS_BEARER_TOKEN
```

### 2. Docker 部署

```bash
docker compose up -d --build                                    # Gemini
docker compose -f docker-compose.openai.yml up -d --build       # GPT
docker compose -f docker-compose.anthropic.yml up -d --build    # Claude

docker logs -f dingtalk-ai-bot-gemini
```

> 修改 `.env*` 后必须执行 `docker compose ... up -d` 重建容器。`docker restart` **不会重新读取** env_file。

完整的部署、升级与排障说明见 [DEPLOY.md](DEPLOY.md)。

### 3. 本地开发

```bash
pip install -r requirements.txt
python main.py                     # 默认端口 35000
```

## 核心环境变量

完整列表见 `app/config.py`。

| 变量 | 必填 | 说明 |
|---|---|---|
| `DINGTALK_CLIENT_ID` / `DINGTALK_CLIENT_SECRET` | 是 | 钉钉应用凭证，每个容器使用独立应用 |
| `AI_BACKEND` | compose 已设 | `gemini` / `openai` / `openrouter` / `openclaw` |
| `BOT_ID` | **多容器必填** | 机器人实例标识，默认等于 `AI_BACKEND`。多个容器共用同一 `AI_BACKEND` 时必须显式设置不同值，否则角色重塑失效。它还是历史归属、Soul 文件、cutoff 的持久化键，改名须同步迁移数据 |
| `CHAT_COMPLETIONS_BEARER_TOKEN` | **是** | `/v1/chat/completions` 鉴权。fail-closed：未配置时该端点拒绝服务 |
| `MODEL_ROUTER` / `MODEL_LITE` / `MODEL_FAST` / `MODEL_PRO` | 否 | 路由模型与三档模型，所有后端通用；默认值按 `AI_BACKEND` 选择（见下表） |
| `THINKING_LEVEL_OVERRIDES` | 否 | JSON 对象，按完整模型名或 `backend:模型名` 覆盖支持档位；默认使用模型能力表，详见“按模型区分思考深度” |
| `OPENAI_ROUTER_SUPPORTS_REASONING` | 否 | 单独声明 `MODEL_ROUTER` 是否接受思考字段，不复用 lite 开关；不设置时识别已知模型家族，未知型号不自动加字段 |
| `GEMINI_API_KEY` | 视后端 | Google 直连 key；旧 Imagen 生图仍使用直连。原生 Gemini 图片模型与对话共用 `GEMINI_API_BASE` / `GEMINI_API_BASE_KEY` |
| `GEMINI_API_BASE` / `GEMINI_API_BASE_KEY` | 否 | Gemini 走中转站时的 `/v1beta` 原生协议地址（不带路径后缀）与 key |
| `OPENAI_API_BASE` / `OPENAI_API_KEY` | `openai` 后端 | OpenAI 兼容端点与 key |
| `OPENAI_{LITE,FLASH,PRO}_SUPPORTS_{REASONING,SEARCH,VISION}` | 否 | `openai` 后端各档 capability 声明 |
| `OPENROUTER_API_KEY` | `openrouter` 后端 | 原生 OpenRouter key |
| `OPENROUTER_PROVIDER_ORDER` | 否 | 默认 `Anthropic`。改成其他 provider 时，prompt cache 可能被静默忽略 |
| `PLATFORM` | 否 | 默认 `dingtalk`（`wecom` / `both` 已 Deprecated） |
| `SOCKS_PROXY` | 否 | 访问境外 API 的代理，如 `socks5h://127.0.0.1:1080`；钉钉不走代理 |
| `MAX_HISTORY_LENGTH` | 否 | 当前容器的历史消息条数上限，默认 50；各 `.env*` 可独立设置，不是 token / 字符总量限制。dws 单次读取安全上限 100 条，含当前消息去重余量 |
| `DWS_CONTEXT_LIMIT` | 否 | dws 基础读取窗口，默认 40；钉钉主链路会扩大到足以覆盖当前 bot 的历史预算及去重余量，不会把 50 条配置缩成 40 条 |
| `DWS_EXPECTED_CORP_ID` | 否 | 可显式绑定企业；未设置时使用钉钉 Stream 消息中的机器人企业。无法确认企业或企业不一致时不读取会话 |
| `ENABLE_CARD_BODY_RESTORE` | 否 | 默认 `true`；设为 `false` 同时禁用卡片正文保存和恢复，dws 可见性、撤回、`/clear` 与普通历史过滤不变 |
| `DWS_MAX_QUOTE_IMAGES` | 否 | 自动补全的历史图与引用图总上限，默认 4；本轮用户上传图片另行处理 |
| `DWS_MAX_DOC_BYTES` / `DWS_MAX_DOC_CHARS` | 否 | 单文档大小 / 正文截取上限，默认 10 MiB / 12000 字符 |
| `REDIS_*` / `MYSQL_*` | 否 | 用于统计、采样等应用状态及旧路径；钉钉对话历史不再通过它们持久化或降级 |
| `ENABLE_IMAGE_TOOLS` | 否 | 默认 `true`，Gemini/GPT 由对话模型原生函数调用 `generate_image` / `edit_image`；Claude 不挂图片工具。设为 `false` 回滚 Deprecated 预分析图片流水线 |
| `IMAGE_BACKEND` | Deprecated 预分析流程 | 旧入口选择 `gemini` 或 `openai`；新图片工具按当前 Gemini/GPT 原生协议固定后端，不读取此覆盖 |
| `GEMINI_IMAGE_MODEL` / `GEMINI_IMAGE_EDIT_MODEL` | Gemini 生图 / 改图 | 分别控制实际模型；原生 Gemini 模型走 `generate_content`，旧 `imagen-*` 生图走 Google 直连 |
| `OPENAI_IMAGE_MODEL` | GPT 生图 / 改图 | Images 接口模型，如 `gpt-image-2.6-sunburst` |
| `OPENAI_IMAGE_COMPLEXITY` | 否 | GPT Image 2.6 的规划复杂度：`low` / `medium` / `high`，最高为 `high`；不等于对话 `reasoning.effort=max`，空值不下发 |
| `COS_SECRET_ID` / `COS_SECRET_KEY` / `COS_BUCKET` / `COS_REGION` | Deprecated 旧路径 | 企业微信等旧路径的 COS 存储；钉钉生图 / 改图不需要 |
| `SOUL_ADMIN_IDS` | 否 | 允许修改 Soul 的用户 ID（逗号分隔，留空表示所有人） |
| `CLAUDE_SEARCH_BRIDGE_ENABLED` | 否 | Claude 搜索桥接总开关，默认 `false`（见上文"Claude 搜索暂时禁用"）。重新打开前需要下面 4 个变量都配齐，否则 `bridge_ready()` 仍为 false |
| `ANTIGRAVITY_GEMINI_API_BASE` / `ANTIGRAVITY_GEMINI_API_KEY` | 桥接重新启用时 | 独立于 `GEMINI_API_KEY` 的专用凭据，避免共享 Google key 被旁路搜索。`API_BASE` 需为 sub2api 的 `/v1beta` 地址，不能指向 `generativelanguage.googleapis.com` |
| `ANTIGRAVITY_GEMINI_SEARCH_MODEL` | 桥接重新启用时 | 桥接实际调用的 Gemini 模型名 |
| `ANTIGRAVITY_CLAUDE_BRIDGE_THINKING_LEVELS` | 否 | 只在这些 thinking level 下允许桥接生效，默认仅 `low`（逗号分隔） |

**各后端模型默认值**（`app/config.py::_BACKEND_MODEL_DEFAULTS`，生产环境均通过环境变量显式覆盖）：

| `AI_BACKEND` | router | lite | fast | pro |
|---|---|---|---|---|
| `gemini` | gemini-3.1-flash-lite | gemini-3-flash-preview | gemini-3-flash-preview | gemini-3.1-pro-preview |
| `openai` | deepseek/deepseek-chat | deepseek/deepseek-chat | deepseek/deepseek-chat | deepseek/deepseek-reasoner |
| `openrouter` | anthropic/claude-haiku-4-5 | anthropic/claude-haiku-4-5 | anthropic/claude-sonnet-4-5 | anthropic/claude-opus-4-5 |

> 旧变量 `GEMINI_MODEL`、`OPENAI_MODEL_FLASH`、`OPENROUTER_MODEL_*` 自 2026-05-20 起不再读取。

**Feature flags**（默认均为 `true`，可以单独关闭回滚）：`ENABLE_ROLE_REWRITE`、`ENABLE_CACHE_BLOCKS`、`ENABLE_TOP_P_PIPELINE`、`ENABLE_SAMPLE_OVERRIDE`、`SEARCH_AUTONOMOUS`、`ENABLE_CARD_BODY_RESTORE`。关闭 `ENABLE_CARD_BODY_RESTORE` 会同时禁用卡片正文保存和恢复。

`CLAUDE_SEARCH_BRIDGE_ENABLED` 默认 `false`（与上面相反），是 Claude 搜索桥接的总开关，见上文"Claude 搜索暂时禁用"。

## 使用说明

### 对话指令

群聊中 @机器人 后发送。指令只对当前机器人生效：

| 指令 | 说明 |
|---|---|
| `@机器人 + 问题` | 普通对话 |
| 只 `@机器人` | 根据当前可见群聊上下文接话；上下文不足时简短询问 |
| 发图 + `@机器人 + 问题` | 图片分析或改图 |
| `/help` | 查看命令清单 |
| `/clear` | 软清空：只对当前机器人隐藏此刻之前的历史 |
| `/resume` | 撤销当前 bot 的 `/clear` 起点，恢复 dws 近期窗口；仍受该 bot 的 `MAX_HISTORY_LENGTH` 限制 |
| `/since` | 查看当前可见的最早消息时间与 cutoff |
| `/stats` | Token 用量与费用统计 |
| `/soul` / `/soul <设定>` / `/soul reset` / `/soul evolve` / `/soul log` | 查看 / 设置 / 重置 / 手动进化 / 进化历史（仅群聊，修改需要管理员） |
| `/temp [值\|reset]` | 查看或设置温度（0.0–2.0，24 小时后失效） |
| `/top_p [值\|reset]` | 查看或设置 top_p（0.01–1.0） |
| `/sample` / `/sample reset [temp\|top_p]` | 采样参数总览 / 清除手动设置 |

### 上下文窗口与软清空

历史来源统一为 dws，读取范围仍由每个机器人自己的配置决定。2026-11-12 核实的生产配置如下；这些是部署值，后续可以在各 `.env*` 中调整：

| 机器人 | 配置文件 | `MAX_HISTORY_LENGTH` |
|---|---|---|
| Gemini | `.env` | 50 |
| GPT | `.env.openai` | 50 |
| Claude | `.env.anthropic` | 25 |

每轮先排除当前触发消息及当前 bot 的 `/clear` 起点之前（含起点时刻）的消息，再取最近 N 条。历史图片和文档只补全这 N 条内的消息，原图和说明归入原消息并保留时间、发送人；当前输入只附本次上传和明确引用的图片。同角色消息合并时保留图文顺序，避免旧截图移到最新问题后面。用户显式引用的消息及引用邻居可以额外展开，窗口外邻居图片作为带来源的独立上下文。N 指历史消息条数，不限制系统提示、当前输入、引用展开后的字符数或图片 token；文档和媒体另有大小限制。

撤回消息及其媒体不会进入新一轮模型上下文，合并转发中的撤回子消息也会过滤。回调携带的旧引用必须由当前 dws 读取结果验证；原消息已撤回或不可读取时，省略引用正文和附件。缓冲中的当前消息无法确认可读时，本轮停止调用模型，不回退使用旧回调正文；这不代表所有读取失败都能确定为撤回。

真正开始处理 AI 请求后，机器人通过钉钉原生接口在本轮触发消息上添加 `🤔思考中`，完成输出后撤回。使用入站 Stream 的原生消息 ID；两秒缓冲内合并的多条触发消息会分别标记。表情接口失败时正文继续处理；取消和超时的清理会先等待已开始的添加结束，再撤回本机器人的同一表情，避免晚到的添加留下残留。该能力不使用 dws 的个人身份写入命令。

历史图片与历史文档使用独立预算：`DWS_MAX_QUOTE_IMAGES` 只约束引用图与历史图的总数；历史文档每轮最多读取 2 份，显式引用另有最多 2 份文档预算。图片名额用完不会阻止读取文档，文档也不会占用图片名额。

引用合并转发的聊天记录时，会展开 dws 返回的 `forwardMessages` 子消息，保留原发送人、时间和正文；兼容投影 `forwarded` 与事件字段 `forward_messages`，同一记录只选一种结构避免重复。每份合并记录最多展开 3 层、30 条子消息、12000 字符，超过时明确标注截断；在历史窗口中仍计作外层的一条消息，`/clear` 也按外层时间过滤。内部图片、文档沿用现有媒体预算。图片资源与来源定位取自子消息；转发图片的下载授权使用当前 dws 已验证可读、且包含该资源的合并转发容器，与子消息的来源定位分开，不使用引用它的当前回复作为授权消息。子资源定位或可验证容器缺失时标记不可读取，不补旧库、不猜测内容、不新增跨群查询。这与 [dws v1.0.67 的转发媒体处理](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/v1.0.67/internal/helpers/deap_agent_media.go#L63-L66) 保持一致。

公网文件下载逐跳校验目标地址；跨 origin（协议、主机或端口变化）会移除自定义鉴权头，HTTPS 不允许降级到 HTTP。下载失败只提供固定错误摘要，不把临时签名 URL、响应正文或底层异常交给模型。

`/clear` 按 `(BOT_ID, 会话)` 保存起点，不删除钉钉记录，也不改变其他机器人的可见范围。例如只对 Claude 执行 `/clear` 后，Gemini / GPT 仍可以读取各自窗口内的旧消息。普通历史先过滤当前 bot 的 `/clear` 起点，再对剩余 dws 可读消息尝试正文补全。`/since` 可以查看当前实际可见条数、最早时间和清空状态；`/resume` 取消起点过滤，但不会加载无限历史。清空前的消息如果被用户重新显式引用，仍沿用既有引用规则，仅在 dws 当前确认可读时作为本轮提供的内容处理。

dws 登录或会话读取失败时，助手明确提示失败并停止该轮模型调用，不会回退旧数据库或 Redis 正文记录。部分互动卡片在 dws 中只有占位内容，会标记正文不可读取；只有当前 dws 可读且 `messageId`、企业、会话、dws `sender.openDingtalkId`、精确 footer 引用码及正文摘要都匹配时，才补回已成功发送的本机器人 Markdown；不能把占位信息当作完整回复，也不能据图片占位文字猜测画面。单聊没有当前机器人名单时不新写缓存，但已有缓存且当前 dws 可见的记录仍可按上述不可变身份条件恢复。2026-11-16 之前已经发送、没有对应正文记录的历史消息不会自动补回。

### 动态上下文与缓存

dws 查询本身不会使模型缓存失效；能否复用缓存取决于实际提交给模型的前缀是否一致。系统提示继续使用现有分块缓存机制；近期历史窗口滑动、消息重新格式化、图片预算变化及撤回过滤都可能改变输入前缀，因此不能保证整段历史持续命中缓存。`🤔思考中` 的添加和撤回通过独立接口完成，不作为模型输入。

### 群成员与卡片内提及

可以让助手在回复中提及当前群中的某位成员。成员 ID 来自本轮 dws 名单，模型只选择成员编号，程序校验后将其渲染为同一张流式卡片中的蓝色成员标签。完整标签在流式更新和最终正文中保留，不再另发提醒消息。程序不再额外添加固定的提问者 @ 头部；开头对同一人的重复称呼会合并，每位成员在同一回复中只生成一次结构化提及，后续提到该成员时保留普通姓名。每轮最多 3 人，不支持 @所有人；同名或身份不明确时先澄清。该能力用于进群后查看提及，不承诺触发通知或进入钉钉的 @ 消息入口。

这是回复过程中的成员提及能力；当前没有新增后台定时巡群或定时提醒任务。

### Deprecated 逻辑

以下代码保留兼容、旧数据维护和回归验证，已在对应模块、类、函数或分支标注 `Deprecated`；新增钉钉能力应沿当前 dws 链路实现。

| 弃用范围 | 代码位置 | 当前路径 / 保留原因 |
|---|---|---|
| 企业微信接入 | `app/wecom/`、`main.register_wecom_webhook`、`app.ai.handler.AIHandler` | 2026-07-08 起不再维护；生产使用 `app.dingtalk_bot` |
| OpenClaw Gateway / Tools | `app/openclaw_client.py`、`app/openclaw_tools_client.py`，以及后端分派、配置和钉钉内的 OpenClaw 分支 | 保留旧 HTTP / WebSocket / ASR / 文件工具兼容；当前钉钉历史图片和文档走 dws。语音 / 直接文件消息的旧 Tools 分支尚未迁移 |
| 旧多平台缓冲器 | `app.ai.buffer.MessageBuffer` | 保留兼容导出；钉钉使用 `GeminiBotHandler.process_buffered_messages` |
| Redis / MySQL / 文件对话历史 | `app.memory` 的历史读写函数、`app.database.HistoryStorage` / `DistributedLock`、`app.agent_history` | 钉钉不使用这些组件作为会话历史；`get_session_key`、数据库连接、使用统计、Token 缓存继续使用。卡片正文短期补全使用独立 Redis 记录，不恢复旧历史 |
| dws 与旧库混合模式 | `fetch_dws_context_bundle(dws_only=False)`、旧历史合并 / 消息入库，以及 `render_since(history=None)` | 钉钉仍使用 `dws_only=True` 决定可见范围；卡片正文补全须先由 dws 唯一确认不可变 `messageId`，再按当前可见性和身份校验短期恢复，不是旧库混合 |
| 旧历史配置 | `MAX_STORAGE_LENGTH`、`HISTORY_TTL`、`ENABLE_DWS_GROUP_CONTEXT`、`DWS_PERSIST_GROUP_MESSAGES`、`DWS_IGNORE_SENDERS` | 仅服务旧历史 / 混合模式；当前钉钉历史条数由 `MAX_HISTORY_LENGTH` 控制 |
| 钉钉 Responses 服务端续接 | `app.responses_state` 与 `app.openai_client` 内的 `previous_response_id` 兼容分支 | 仅钉钉会话弃用续接；通用客户端能力、清理旧状态的逻辑仍保留 |
| 旧搜索摘要注入 | `app.gemini_client.google_search`、`_build_search_fallback_summary`、`SEARCH_FALLBACK_PROVIDER` | 仅保留显式兼容回滚，默认 `none`；后端原生搜索继续使用 |
| 预分析生图 / 改图与 Prompt 增强 | `app.dingtalk_bot` 的旧图片分支、`_enrich_image_prompt` 及路由 `need_image_*` 字段 | 默认由模型自主调用图片工具；旧流程仅在 `ENABLE_IMAGE_TOOLS=false` 时回滚使用 |
| 旧 Imagen 直连生图 | `app.image_gen._generate_with_gemini` 的 `generate_images` 分支 | 当前生产使用原生 Gemini 图片模型；保留旧 `imagen-*` 配置兼容 |
| OpenClaw 图片 JSON 协议 | `app.dingtalk_bot._extract_image_gen_json_block` 和对应发送分支 | 仅旧 OpenClaw 解析，Gemini/GPT 使用已校验的图片工具结果 |
| 旧历史 bot_id 回填 | `scripts/backfill_bot_id.py` | 只供旧数据维护，当前 dws 部署无需执行 |

这些标记仅说明适用范围，不改变执行行为。`/clear`、`/resume`、`/since`、共享 AI 工具、原生 OpenRouter 后端以及当前关闭但保留的 Claude 搜索桥接均未整体弃用。

### 模型自主生图与改图

Gemini 和 GPT 通过各自原生函数调用协议选择 `generate_image` 或 `edit_image`，应用执行服务端配置的图片 API，再把实际图片上传到当前钉钉机器人并显示在同一张回复卡片。该链路不依赖腾讯云 COS，也不使用个人 dws 写接口。Claude 不挂图片工具。

图片模型、key 和地址由服务端固定，工具参数不接受 URL、文件路径、模型或凭据。每轮最多执行两次、累计最多四张，失败同样占预算。改图只能选择本次上传、显式引用或本轮刚生成的图片，不自动取普通历史图。图片临时媒体 ID 不写入卡片正文回读缓存。

GPT 使用 Responses 原生函数调用并调用 Images API；当前中转的 Responses 内置 `image_generation` 工具实测返回 502，不能视为已支持。Gemini 使用原生函数调用，再以原生 `generate_content` 调用配置的图片模型。`ENABLE_IMAGE_TOOLS=false` 可临时回滚旧预分析入口。

### 工作日主动群聊

显式启用 `PROACTIVE_CHAT_ENABLED=true` 并设置 `PROACTIVE_CHAT_CORP_ID` 后，Gemini、GPT、Claude 会在北京时间中国法定工作日的 **09:00–12:00、14:00–18:00** 随机参与群聊，包含调休上班日、排除节假日。范围为当前企业中机器人已加入、且完整机器人名单可核验的群；`PROACTIVE_CHAT_GROUP_ALLOWLIST` 可临时收窄到指定 cid，留空即覆盖全部可核验的已接入群。

三个助手共享每群每日 **2–4 个随机发言机会**，实际尝试至少相隔 90 分钟，使用各自 Soul 和当前 dws 可见上下文接话、发散。真人刚发言时也可以接话，不设置安静期。每次投递前必须重新确认最近 24 小时有真人原始消息；机器人、系统消息、撤回消息、未知身份和转发子消息的时间均不能刷新这个窗口。模型上下文仍尊重本 bot 的 `/clear` 和 `MAX_HISTORY_LENGTH`；活跃门槛单独读取当前 dws，不受清空起点影响。

主动发言先在后台完整生成：只有模型明确正常完成、正文非空且无错误/工具内容时才准备卡片。卡片在未投递状态下写入完整正文、结束流式输入并更新完成态，全部成功后再核验当前群状态并投递一次，不先发“思考中”，也不在群里发送模型错误或准备失败的空卡。模型失败、下班、午休、真人活动过期、企业或名单不确定、协调存储故障都会静默跳过，不补发。主动路径不联网搜索、不生图、不发文件、不 @ 人或机器人，也不读取旧对话库或下载历史媒体。

`PROACTIVE_CHAT_ENABLED` 默认 `false`。Redis 负责三个容器的原子限频和时隙消耗，`data-dws/proactive-guard` 留存跨重启安全闩，目录必须在三个容器间共享并持久保存；Redis 数据丢失时自动暂停，防止重新计算额度造成重复发言。日历依赖 `chinesecalendar==1.12.1`，数据覆盖到 2027 年；跨入未覆盖年份时主动功能暂停，需更新经过核实的日历版本。

### 卡片

卡片保留流式正文、成员提及和底部状态栏，不再显示清空、重试、总结、翻译快捷按钮；卡片全量更新失败时也不会把这些链接追加到正文。为让 dws 能精确关联本机器人原始 Markdown，最终状态栏会附带短期 `ref:cb1-...` 引用码及正文摘要；它不改写正文、不限制引用块、列表、表格或代码块等 Markdown 生成。`/clear` 等文字指令继续可用。

状态栏示例：

```
🤖 claude-sonnet-5-5-low | 🧠 medium | t=0.7 | top_p=default
```

手动设置过的温度 / top_p 会带 ⚙️ 标记；🌐 表示本次回复实际执行了联网搜索。

### HTTP 端点

| 端点 | 鉴权 | 说明 |
|---|---|---|
| `GET /` | 无 | 健康检查 |
| `GET /v1/models` | 无 | 模型列表（OpenAI 兼容格式） |
| `POST /v1/chat/completions` | `CHAT_COMPLETIONS_BEARER_TOKEN` | OpenAI 兼容接口，以服务端 `GEMINI_API_KEY` 转发到 Gemini |
| `POST /api/dingtalk/push` | `DINGTALK_PUSH_BEARER_TOKEN` + 可选 IP 白名单 | 主动向钉钉群 / 用户推送消息 |

## 测试

```bash
pip install pytest pytest-asyncio
python -m compileall -q app main.py   # 编译检查
pytest -q tests                        # 全部测试
pytest -q tests/test_memory.py         # 单个文件
```

CI（GitHub Actions）在 Python 3.11 上运行编译检查和全部测试，另有 CodeQL 扫描。

## 依赖

| 包 | 用途 |
|---|---|
| `dingtalk-stream` / `alibabacloud_dingtalk` | 钉钉 Stream SDK / OpenAPI SDK |
| `google-genai` | Gemini SDK |
| `openai` | OpenAI 兼容客户端（Responses / Chat Completions） |
| `openrouter` | 原生 OpenRouter SDK |
| `websockets` | OpenClaw Gateway（Deprecated） |
| `pycryptodome` | 企业微信消息加解密（Deprecated） |
| `redis` / `pymysql` | 数据层 |
| `flask` / `gunicorn` | Web 服务 |
| `aiohttp` / `httpx[socks]` / `requests[socks]` | HTTP 客户端与代理 |
| `cos-python-sdk-v5` | 腾讯云 COS |

## 相关

- [security-gate](https://github.com/wkin-t/security-gate)：腾讯云安全组动态开门服务
- [SECURITY.md](SECURITY.md)：漏洞报告方式

## License

MIT + NO CLAUDE License (MITNC-1.0). See `LICENSE`.
