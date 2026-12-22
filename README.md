# AI Model Assistant

AI 模型助手全栈项目：登录注册 + 多租户个人空间，签发每账户专属 API Key；后端按账户聚合多家厂商的免费模型，自动在免费模型之间切换并保持对话上下文，同时统计当前账户每个 Key 使用了哪个厂家的模型、调用耗时多久。

## 功能概览

- **账号体系（按用户隔离）**：用户名 + 密码注册登录；每个账户相当于独立租户，**业务功能均按用户相互隔离**，管理员与其他角色都可以配置厂商、管理 API Key 与查看自己的统计，API Key、厂商配置、模型路由、调用记录与用量统计都只能自己看、自己用（管理员也不能查看或操作其他账户的业务数据）
- **管理员用户管理页**：管理员侧边栏额外拥有「用户管理」页面，可查看已注册用户总数与列表，并可禁用 / 恢复指定账号登录；禁用后该账号无法登录，已有会话与 API Key 调用立即失效，管理员不能禁用自己
- **API Key 管理**：每个账户管理自己的 Key 列表（名称 / Key ID / 脱敏 Key / 创建时间 / 上次使用时间 / 所属人 / 删除），完整 Key 仅在创建时显示一次
- **厂商 API Key 配置**：无论管理员还是普通用户，登录后都可在「厂商 API Key 配置」页面填写自己各厂商的 API Key、模型列表、免费截止时间、接口地址与优先级；密钥加密保存到 MySQL（Fernet 对称加密，仅展示末四位），保存后仅对当前账户立即生效，**无需写进 `.env`，也无需重启服务**
- **免费模型聚合与自动切换**：内置智谱 BigModel、DeepSeek、硅基流动 SiliconFlow、通义千问 DashScope、Groq、OpenRouter、Google Gemini、NVIDIA NIM、魔搭 ModelScope、讯飞星火 Spark、百度千帆、Cloudflare Workers AI、SambaNova Cloud、Kilo Gateway、Cohere Trial、Requesty、Typhoon、模力方舟 Moark、Gonka Broker、MegaNova AI、SEA-LION、商汤 SenseNova、火山方舟 Volcengine Ark、腾讯云 TokenHub 共 24 家厂商（统一 OpenAI 兼容适配，已填写 API Key 且启用的厂商才参与路由）
  - 模型免费期已过（可配置截止时间）或接口报错（限流 / 额度耗尽 / 余额不足 / 密钥失效 / 网络异常等）时自动切换到下一个免费模型
  - 错误按类型分类处理：请求参数错误 / 内容审核 / 上下文超窗不冷却厂商；额度耗尽 / 密钥失效等进入持久化冷却（支持 `Retry-After` 与指数退避）；同一候选并发受限
  - 请求发出前按模型上下文窗口预检，放不下的候选直接跳过；切换时携带同一份完整对话上下文，新厂商可以接着上文继续回答
  - 支持 `stream: true` 的 SSE 流式响应（OpenAI Chat Completions 兼容）：首个有意义内容发出前仍可无感切换上游，提交后失败返回 SSE 错误事件，不再切换
  - 多模态图片透传：OpenAI 标准分段数组里的 `image_url` 会原样转发给支持视觉的厂商；含图片的提问按视觉聊天处理，不会被误判成生图
  - 生图意图识别与兜底：文字描述触发生图（中英文常见说法均支持）；若所有模型都"不支持生图"，自动把同一条消息按普通聊天重试，避免误判导致失败（额度 / 网络等真实故障不兜底）
  - 档位内路由策略：默认 `order`（保持原顺序不变）；可选 `pace` 让快到期的免费额度优先用掉，计费档位（免费 → 积分 → 付费）始终是第一排序键，策略不越档
  - 会话保持：默认复用上次成功的模型（session）；可选关闭，让每次请求都从头按策略路由
  - 长对话档位上限（可选）：超过 token 阈值时只用指定计费档位以内的模型，避免长对话落到付费大模型；默认关闭
  - 直到所有已接入的免费模型都在冷却 / 过期，返回明确错误（全部放不下时为 `400 context_length_exceeded`，否则为 `503 all_models_exhausted`）并在冷却结束后自动恢复
- **用量统计**：按当前账户、按 API Key、按厂商 / 模型统计请求数、成功率、累计调用耗时、平均耗时、自动切换次数、Token 用量、最近调用记录（含跳过原因、首 token 耗时、是否已提交与冷却截止时间；失败请求同样记录最后尝试的厂商 / 模型，最近调用记录支持分页且默认每页 5 条，仅本人可见）；展开逐次明细可看**上下文构成**（按系统提示 / 用户输入 / 助手回复统计 token 占比与图片分段数，**只存统计数字、不保存任何提示词原文**）
- **模型渠道状态**：`/api/providers` 与后台页面展示当前账户已加载模型的状态（可用 / 冷却中 / 免费期已过）、上下文窗口、冷却截止时间与原因
- **统一 OpenAI 兼容入口**：`POST /v1/chat/completions`，用项目签发的 `sk-aima-...` 作为 Bearer Key 即可调用
- **MySQL 存储**：数据库 `ai_model_assistant`，共 10 张表（`users`、`sessions`、`api_keys`、`provider_configs`、`usage_logs`、`usage_attempts`、`claim_tasks`、`router_state`、`candidate_health`、`model_catalog`），所有表与字段均有完整中文注释；旧库启动时自动幂等迁移

## 目录结构

```
ai_model_assistant/
├── .dockerignore                         # Docker 构建上下文忽略规则
├── .gitignore
├── Dockerfile                            # 多阶段构建：Vue 前端 + Python 后端（单镜像）
├── docker-compose.yml                    # Docker 部署：应用连接外部 MySQL
├── docker-compose.with-mysql.yml         # 可选：叠加一个容器内 MySQL 8.0
├── deploy/                               # Nginx 反向代理部署
│   ├── docker-compose.yml                # 应用（不直接暴露端口）+ Nginx 容器
│   ├── nginx.docker.conf                 # 容器内 Nginx 配置（托管前端静态页面并代理 /api、/v1）
│   └── nginx.conf.example                # 宿主机 Nginx 配置示例（转发到 127.0.0.1:8000）
├── README.md
├── backend/                              # Python 后端项目（MySQL + 标准库 HTTP 服务）
│   ├── .env.example                      # 配置示例（MySQL、服务参数、路由策略；不含厂商 Key）
│   ├── .env                              # 本地实际配置（已 gitignore）
│   ├── pyproject.toml                    # 依赖：PyMySQL、cryptography；开发：pytest、ruff
│   ├── README.md                         # 后端详细文档（接口、切换规则等）
│   ├── data/secret.key                   # 首次保存厂商 Key 时自动生成的加密密钥（已 gitignore）
│   ├── src/ai_model_assistant/
│   │   ├── __init__.py
│   │   ├── __main__.py                   # python -m ai_model_assistant（CLI）
│   │   ├── api_keys.py                   # 项目 API Key 创建 / 列表 / 校验 / 吊销
│   │   ├── assistant.py                  # CLI 对话上下文
│   │   ├── auth.py                       # 注册、登录、会话管理
│   │   ├── candidate_health.py           # 候选冷却 / 健康状态（内存 + MySQL 写穿）
│   │   ├── cli.py                        # 命令行交互入口
│   │   ├── config.py                     # .env / MySQL 配置
│   │   ├── context_window.py             # 模型上下文窗口目录、token 估算与预检
│   │   ├── db.py                         # MySQL 连接与自动建库建表
│   │   ├── error_policy.py               # 错误分类、冷却策略、Retry-After 解析与脱敏
│   │   ├── lanes.py                      # 每 (用户, 候选) 并发通道
│   │   ├── model_router.py               # 免费模型自动切换路由器（含流式 route_stream）
│   │   ├── provider_configs.py           # 厂商配置（MySQL CRUD + 密钥加密/脱敏）
│   │   ├── security.py                   # PBKDF2 密码哈希、令牌、Fernet 加解密
│   │   ├── server.py                     # HTTP API 服务（含 SSE 输出）
│   │   ├── stream_relay.py               # SSE 头提交、心跳、chunk 重写与提交点状态机
│   │   ├── usage.py                      # 调用日志与统计查询
│   │   ├── prompts/system.txt
│   │   ├── sql/schema.sql                # MySQL 表结构（完整表注释 + 字段注释）
│   │   └── providers/
│   │       ├── __init__.py
│   │       ├── base.py                   # Provider 抽象接口（含流式）
│   │       ├── openai_compat.py          # OpenAI 兼容调用、SSE 解析与错误分类
│   │       └── registry.py               # 免费厂商定义、默认地址/模型与配置解析
│   └── tests/                            # pytest 测试（使用独立的 ai_model_assistant_test 库）
│       ├── conftest.py
│       ├── test_assistant.py
│       ├── test_candidate_health.py
│       ├── test_context_window.py
│       ├── test_error_policy.py
│       ├── test_lanes.py
│       ├── test_provider_configs.py
│       ├── test_registry.py
│       ├── test_router.py
│       ├── test_router_p0.py
│       ├── test_server.py
│       ├── test_store.py
│       └── test_streaming.py
└── frontend/                             # Vue 3 + Vite 前端项目
    ├── .env.example
    ├── index.html
    ├── package.json
    ├── package-lock.json
    ├── vite.config.js                    # 开发环境将 /api 代理到 http://127.0.0.1:8000
    └── src/
        ├── main.js
        ├── App.vue                       # 登录态判断：未登录显示登录/注册，登录后进入后台
        ├── api.js                        # 后端接口封装
        ├── style.css
        ├── utils/format.js               # 时间、耗时、数字格式化
        ├── views/
        │   ├── AuthView.vue              # 登录 / 注册页
        │   └── DashboardView.vue         # 后台框架（侧边栏 + 顶栏，管理员多一个用户管理页）
        └── components/
            ├── ApiKeysPanel.vue          # API Key 管理
            ├── StatsPanel.vue            # 使用统计（仅当前账户）
            ├── ProvidersPanel.vue        # 模型渠道与可用状态
            ├── ProviderConfigPanel.vue   # 厂商 API Key 配置（每账户独立）
            └── AdminUsersPanel.vue       # 管理员：注册用户数量与禁用 / 恢复登录
```

## 快速开始

### 1. 启动后端（Python 3.10+）

```powershell
cd D:\py_workspace\ai_model_assistant\backend

# 1) 复制配置并填写 MySQL 连接（backend/.env 已创建，按需确认 MYSQL_* 即可）
#    厂商 API Key 不要写进 .env，登录后台后在页面中配置
copy .env.example .env

# 2) 安装依赖
pip install -e ".[dev]"

# 3) 启动 HTTP API（默认 http://127.0.0.1:8000；首次启动自动创建 ai_model_assistant 库和表）
ai-assistant-server
```

MySQL 库表也可手动初始化：`python -m ai_model_assistant.db`（会创建 `ai_model_assistant` 数据库及带注释的表，旧库自动幂等迁移）。

### 2. 启动前端（Node.js 18+）

```powershell
cd D:\py_workspace\ai_model_assistant\frontend
npm install
npm run dev        # 打开 http://localhost:5173
```

开发状态下 `/api` 请求由 Vite 代理到 `http://127.0.0.1:8000`。生产部署可先 `npm run build`，然后直接访问后端地址 `http://127.0.0.1:8000`（后端会自动托管 `frontend/dist`）。

### 3. 使用流程

1. 打开前端页面，注册账号并登录进入后台（每个账号都是独立空间；第一个注册的账号自动成为管理员，但角色不影响功能隔离）
2. 进入「**厂商 API Key 配置**」页面，点击对应厂商的“配置”，填写自己的厂商 API Key（可选填写模型列表、免费截止时间、接口地址、优先级、是否启用）并保存
   - 密钥加密后保存到 MySQL，页面后续只显示末四位；保存后仅当前账户的路由立即生效，无需重启后端
   - 未填写 API Key 或已停用的厂商会被自动跳过；其他账户看不到也用不到你的配置
3. 在「模型渠道」查看当前账户已加载的免费模型及状态（可用 / 冷却中 / 免费期已过）
4. 在「API Key 管理」中点击“新建 API Key”，复制创建时显示的 `sk-aima-...` 完整密钥
5. 用项目 API Key 调用统一入口：

```bash
curl -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-aima-你的密钥" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"你好"}]}'
```

Python（openai SDK）示例：

```python
from openai import OpenAI

client = OpenAI(api_key="sk-aima-你的密钥", base_url="http://127.0.0.1:8000/v1")
resp = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)
```

流式调用（SSE）示例：

```python
stream = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "你好"}],
    stream=True,
    stream_options={"include_usage": True},
)
for chunk in stream:
    delta = chunk.choices[0].delta.content if chunk.choices else None
    if delta:
        print(delta, end="")
```

- 仅当请求体 `"stream": true`（严格布尔）时返回 `Content-Type: text/event-stream`；`stream_options.include_usage` 也须严格为 `true` 才会在末尾转发 usage 尾块。
- 首个有意义内容（非空文本 / 推理内容 / 工具调用 / 非空 finish_reason 等）发出前，失败会自动无感切换上游；提交后失败不再切换，改为发送 SSE 错误事件与 `data: [DONE]`。纯 role 占位块、空 delta 不会提前锁定候选。
- 客户端断开不会冷却厂商，也不会清除成功缓存。图片生成请求即使带 `stream: true` 仍按非流式 JSON 返回。
- 明确画图请求会按路由顺序逐个尝试已配置模型调用 `/images/generations`，模型是否支持生图完全由厂商返回结果决定，生成失败（不支持、内容被拒、网络或额度异常）会自动切换下一个模型；无需手工标记，旧配置中的 `image:` 前缀仍兼容（会自动忽略前缀）。生图与聊天分别缓存各自最近成功的模型（`router_state.image_preferred_key` / `preferred_key`），互不干扰，缓存模型不可用时自动切换并更新生图缓存。
- 反向代理必须关闭缓冲（仓库的 `deploy/nginx*.conf` 已配置 `proxy_buffering off; proxy_cache off;`），否则事件会被攒到流结束才输出。

6. 回到后台「使用统计」查看当前账户每个 API Key 使用了哪个厂商和模型、累计耗时、切换次数与 Token 用量；逐次尝试明细会显示跳过原因、流式/首 token 耗时、是否已提交与冷却截止时间（仅本人可见）。

## 后台配置的免费模型厂商

| 厂商标识 | 显示名称 | 默认接口地址 | 默认模型 | 默认优先级 |
| --- | --- | --- | --- | --- |
| `zhipu` | 智谱 BigModel | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` | 10 |
| `deepseek` | DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` | 20 |
| `siliconflow` | 硅基流动 SiliconFlow | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-7B-Instruct` | 30 |
| `dashscope` | 通义千问 DashScope | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-turbo` | 40 |
| `groq` | Groq | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` | 50 |
| `openrouter` | OpenRouter | `https://openrouter.ai/api/v1` | `meta-llama/llama-3.3-70b-instruct:free` | 60 |
| `gemini` | Google Gemini | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.0-flash` | 70 |
| `nvidia` | NVIDIA NIM | `https://integrate.api.nvidia.com/v1` | `meta/llama-3.3-70b-instruct` | 80 |
| `modelscope` | 魔搭 ModelScope | `https://api-inference.modelscope.cn/v1` | `Qwen/Qwen2.5-7B-Instruct` | 90 |
| `spark` | 讯飞星火 Spark | `https://spark-api-open.xf-yun.com/v1` | `lite` | 100 |
| `qianfan` | 百度千帆 | `https://qianfan.baidubce.com/v2` | `ernie-speed-128k` | 110 |
| `cloudflare` | Cloudflare Workers AI | `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1` | `@cf/meta/llama-3.3-70b-instruct-fp8-fast` | 120 |
| `sambanova` | SambaNova Cloud | `https://api.sambanova.ai/v1` | `gpt-oss-120b` | 130 |
| `kilo` | Kilo Gateway | `https://ai-gateway.kilo.ai/api/v1` | `kilo-auto/free` | 140 |
| `cohere` | Cohere Trial | `https://api.cohere.ai/compatibility/v1` | `command-a-03-2025` | 150 |
| `requesty` | Requesty | `https://router.requesty.ai/v1` | `google/gemma-4-31b-it` | 160 |
| `typhoon` | Typhoon (SCB 10X) | `https://api.opentyphoon.ai/v1` | `typhoon-v2.5-30b-a3b-instruct` | 170 |
| `moark` | 模力方舟 Moark | `https://api.moark.com/v1` | `DeepSeek-V4.1-Flash-1214` | 180 |
| `gonka` | Gonka Broker | `https://proxy.gonkabroker.com/v1` | `MiniMaxAI/MiniMax-M2.7` | 190 |
| `meganova` | MegaNova AI | `https://api.meganova.ai/v1` | `meganova-ai/manta-mini-1.0` | 200 |
| `sealion` | SEA-LION (AI Singapore) | `https://api.sea-lion.ai/v1` | `aisingapore/Qwen-SEA-LION-v4.5-27B-IT` | 210 |
| `sensenova` | 商汤 SenseNova | `https://token.sensenova.cn/v1` | `sensenova-6.8-flash-lite` | 220 |
| `volcengine` | 火山方舟 Volcengine Ark | `https://ark.cn-beijing.volces.com/api/v3` | `doubao-lite-32k` | 230 |
| `tencent_tokenhub` | 腾讯云 TokenHub | `https://tokenhub.tencentmaas.com/v1` | `hy4-flash` | 240 |

- **特殊配置提醒**（会在后台配置列表显示「特殊配置」标记，打开配置弹窗时以醒目横幅提醒）：
  - **Cloudflare Workers AI**：接口地址包含占位符，必须把 `{account_id}` 替换为 Cloudflare 账户 ID 后才能保存，否则后端会拒绝保存并提示替换占位符
  - **讯飞星火 Spark**：需先在讯飞控制台开通对应版本，API Key 填该版本的 APIPassword，免费模型名为 `lite`
  - **百度千帆**：需实名认证；仅 ERNIE-Speed / Lite / Tiny 系列长期免费，其他模型为限时赠送额度
  - **魔搭 ModelScope**：需手机号并绑定阿里云账号，免费额度按每日魔粒计算
  - **Google Gemini**：OpenAI 兼容地址为 `/v1beta/openai`，不要填成原生 `/v1beta`
  - **DeepSeek**：官方 API 已改为付费，建议设置免费截止时间或仅作兜底
  - **SambaNova / Kilo Gateway**：免费层限流较严（分别约 20 RPM/20 RPD、200 次/小时/IP）
  - **Cohere Trial**：每月共 1000 次调用、约 20 RPM，仅限评估测试，不可用于生产或商业用途
  - **Requesty**：未充值组织免费模型合计约 200 次/天、20 RPM；免费名单会变动；部分模型会记录提示词或用于训练，勿发送敏感数据
  - **Typhoon**：永久免费研究展示 API，主打泰语/英语；调用数据会用于改进模型，生产用途请走官方推荐合作方
  - **模力方舟 Moark**：Gitee 账号登录并完成开发者认证；每账号每天共 100 次免费调用（所有模型合计），超限返回 400，模型 ID 以模型广场为准
  - **Gonka Broker**：每月至少 100 万 Tokens（每月 1 日重置、不结转），注册可能要求手机号验证，额度用完即报错
  - **MegaNova AI**：免绑卡，免费模型每个 50 次/天、60 RPM；偏角色扮演/开源模型，平台对输入内容有较宽授权，勿发送敏感信息
  - **SEA-LION**：免费试验 Key 约 10 RPM、需 Google 登录，仅限概念验证，不保证可用性或有效期，主攻东南亚语言
  - **商汤 SenseNova**：公测期免费（约每模型 1500 次/5 小时，以控制台为准），需手机号及实名认证，公测结束或额度规则可能调整
  - **火山方舟 Volcengine Ark**：需手机号 + 实名认证；Doubao-Lite 据活动长期免费但约 2 QPS，其他模型多为一次性或每日签到额度；默认可能产生后付费，请先开启「安心体验」并确认免费状态，也可把模型改填 `ep-` 开头的接入点 ID
  - **腾讯云 TokenHub**：**限时**新人福利（活动截至 2026-12-31，非长期免费），每个语言模型 100 万 Tokens、领取后有效期最长 1 年，需腾讯云实名认证，额度用尽后未开后付费会自动停止
- **模型列表**：逗号分隔，留空使用默认模型；支持 `模型名@2026-12-31T23:59:59+08:00` 为单个模型设置免费截止时间
- **免费截止时间**：可选，留空表示不限（推荐）。厂商活动截止时间无法通过接口自动获知，留空后额度耗尽、限时结束或 Key 失效时由自动切换兜底；确需设置时填 ISO 8601（如 `2026-12-31T23:59:59+08:00`），后台也提供「7 天后 / 30 天后 / 本月底 / 清空」快捷按钮自动生成时间；过期后该厂商所有模型自动跳过
- **优先级**：`0-9999` 的整数，数字越小越靠前；相同优先级按上表内置顺序
- **启用**：取消启用后该厂商不参与路由
- 各厂商的免费模型名称可能随时间调整，请以厂商控制台为准，在配置页面修改模型列表即可
- 加密密钥文件默认为 `backend/data/secret.key`（首次保存配置时自动生成，已 gitignore），请妥善备份；也可用环境变量 `AI_SECRET_KEY_FILE` 指定其它路径。密钥文件丢失后已保存的厂商 API Key 将无法解密，需要在页面重新填写

## Docker 部署

项目提供一个多阶段 `Dockerfile`（Node 构建前端 → Python 运行时托管前端与 API），无需在宿主机安装 Python 或 Node。

### 方式一：连接已有 MySQL（默认，使用 `backend/.env`）

```powershell
cd D:\py_workspace\ai_model_assistant

# 确认 backend\.env 中的 MySQL 连接信息（不存在时先复制 backend\.env.example）
copy backend\.env.example backend\.env

# 构建并启动（首次会自动建库建表）
docker compose up -d --build

# 查看日志 / 健康状态
docker compose logs -f ai-model-assistant
docker compose ps
```

启动完成后访问 http://127.0.0.1:8000 ，注册账号并登录后，在「厂商 API Key 配置」页面填写自己的厂商 Key（所有账户均可独立配置）。

- 修改宿主机端口：`$env:APP_PORT=18081; docker compose up -d`（访问 http://127.0.0.1:18081）
- 国内网络构建慢时可指定镜像源：
  ```powershell
  $env:NPM_REGISTRY="https://registry.npmmirror.com"
  $env:PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple"
  docker compose up -d --build
  ```
- `backend/.env` 中的 `MYSQL_HOST` 如果填的是 `127.0.0.1`，容器内无法访问宿主机 MySQL，请改为宿主机 IP 或 `host.docker.internal`（compose 已添加 `host-gateway` 映射）
- 厂商 API Key 不要写进 `.env`，仍然登录后台页面配置；加密密钥保存在命名卷 `ai_secret_data`（容器内 `/app/data/secret.key`）
- 停止服务：`docker compose down`（**不要**加 `-v`，否则会删除保存加密密钥的卷，已保存的厂商 Key 将无法解密）

### 方式二：同时启动容器内 MySQL 8.0

```powershell
# MySQL root 密码默认 aima_root_password，可先设置 $env:MYSQL_ROOT_PASSWORD 覆盖
docker compose -f docker-compose.yml -f docker-compose.with-mysql.yml up -d --build
```

该方式会启动 `mysql` 服务并让应用通过内部网络连接，数据保存在命名卷 `ai_mysql_data` 中，不需要提前准备 MySQL。首次启动后同样访问 http://127.0.0.1:8000 。`docker compose down -v` 会同时清空 MySQL 数据与加密密钥，请谨慎使用。

> 以上 compose 命令同样适用于安装了 Docker Desktop 的 Windows / macOS 或带 Docker Compose v2 的 Linux 服务器。

### 方式三：Nginx 反向代理（推荐生产使用）

`deploy/` 目录提供带 Nginx 的部署编排：应用容器只在 Docker 内部网络暴露 `8000`，Nginx 容器由根目录 `Dockerfile` 的 `nginx` 阶段构建（内置前端构建产物 `/usr/share/nginx/html`），直接托管前端静态页面，并把 `/api/*` 与 `/v1/*` 反向代理到应用容器。对外端口默认映射为 **18080**，避免与常见的 80 / 443 / 8080 等其他服务冲突。

```powershell
cd D:\py_workspace\ai_model_assistant\deploy

# 连接已有 MySQL：读取仓库根目录的 backend/.env
docker compose up -d --build

# 如 18080 也被占用，可改用其它空闲端口（例如 18081）
$env:HTTP_PORT=18081; docker compose up -d

# 查看状态 / Nginx 日志
docker compose ps
docker compose logs -f nginx
```

启动后访问 http://127.0.0.1:18080 （或 `http://服务器IP:18080`）。前端静态页面由 Nginx 直接返回，`/api/*` 管理接口和 `/v1/*` OpenAI 兼容接口经 Nginx 代理到应用，统一走同一个入口。

- Nginx 配置：`deploy/nginx.docker.conf`（已挂载到容器 `/etc/nginx/conf.d/default.conf`），配置 `root /usr/share/nginx/html`、SPA `try_files` 回退、`/api/` 与 `/v1/` 代理，以及 `resolver 127.0.0.11` 动态解析应用容器名，应用容器重建后无需重启 Nginx
- 若想同时启动容器内 MySQL 8.0（不连接现有 MySQL），在仓库根目录执行：
  ```powershell
  cd D:\py_workspace\ai_model_assistant
  docker compose -f deploy/docker-compose.yml -f docker-compose.with-mysql.yml up -d --build
  ```
- 加密密钥卷已固定命名为 `ai_model_assistant_secret`，与根目录 `docker-compose.yml` 共用；停止时用 `docker compose down`，**不要加 `-v`**
- 如果之前用根目录 `docker-compose.yml` 启动过，先执行 `docker compose down`，避免同名容器 `ai-model-assistant` 冲突
- 配置域名 / HTTPS：编辑 `deploy/nginx.docker.conf` 的 `server_name`，或在宿主机 Nginx / 云负载均衡上终止 HTTPS、再转发到 Nginx 容器映射的 18080 端口；服务器防火墙需放行 `HTTP_PORT` 对应端口
- 端口被占用时，Docker 会报 `Bind for 0.0.0.0:18080 failed: port is already allocated`，换一个 `HTTP_PORT` 重新执行 `docker compose up -d` 即可；可用 `netstat -ano | findstr :端口` 或 `ss -lntp` 检查占用
- 使用宿主机已有 Nginx 时，可复制 `deploy/nginx.conf.example` 到 Nginx 配置目录，修改 `server_name` 后执行 `nginx -t && nginx -s reload`（上游地址为 `http://127.0.0.1:8000`，适用于应用直接跑在宿主机或使用根目录 compose 暴露 8000 端口的情况）

## 模型切换与上下文说明

- 每次 `POST /v1/chat/completions` 按 免费模型 → 积分模型 → 付费模型 及优先级顺序尝试候选；免费期已过、冷却中、上下文放不下或并发已满的候选会被跳过并记录原因
- 错误按类型处理：限流（429，尊重 `Retry-After`）、额度 / 余额耗尽（402 或额度关键词）、密钥失效（401/403）、5xx / 超时 / 网络异常等切换候选并进入冷却；请求参数错误（400/413/422）、内容审核拦截、上下文超窗不会冷却厂商（上下文超窗仍可切换）
- 冷却持久化到 `candidate_health` 表，默认额度耗尽 / 密钥失效 30 分钟、限流 60 秒、其他错误 15 秒，连续失败按 2 倍指数退避（有上限）；冷却中的候选排到最后，每轮最多探测最早恢复的一个；模型成功调用后清空冷却与连续失败计数
- 请求发出前按模型上下文窗口估算 token 并预留输出空间，放不下的候选跳过；若所有候选都因上下文超窗而不可用且无其他实质失败，返回 HTTP 400（`context_length_exceeded`），否则返回 HTTP 503（`all_models_exhausted`）；失败调用同样会记录到用量统计
- 当所有候选在流式提交前都失败时，因尚未发送 SSE 响应头，返回普通 JSON 错误（400 / 503）；提交后的失败写入 SSE `error` 事件并以 `[DONE]` 结束
- 切换时同一请求的 `messages` 原样发给新模型，保证当前请求上下文不丢失；多轮对话请按 OpenAI 标准方式在每次请求中传入完整历史（包含之前模型生成的 assistant 回复），新模型即可接着上文继续
- 多模态：`content` 为分段数组时，纯文本分段仍拼接为字符串（兼容旧行为）；含 `image_url` 分段时整个数组原样透传。带图的消息按视觉聊天处理，不会误走只接受文字 prompt 的生图接口
- 生图兜底：当所有模型的生图尝试都因"不支持生图"失败时，自动按普通聊天重试同一条消息；额度 / 鉴权 / 网络 / 内容审核等失败不触发兜底，仍按 503 返回。明细会保留"先生图失败 → 再聊天"的完整过程
- 可用 `AI_CANDIDATE_MAX_CONCURRENCY` / `AI_CANDIDATE_QUEUE_SECONDS` / `AI_CONTEXT_SAFETY_FACTOR` / `AI_STREAM_*` 等环境变量调整并发、预检与流式超时（见 `backend/.env.example`）

### 路由策略与会话保持（可选）

以下环境变量均有安全默认值，**不设置即保持原有行为**（免费 → 积分 → 付费 + 优先级 + 复用上次成功模型）：

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `AI_ROUTING_STRATEGY` | `order` | 档位内排序策略。`order` 保持原顺序；`pace` 让免费截止时间更早的候选优先，无期限的排该档最后。**计费档位永远是第一排序键，策略不越档** |
| `AI_SESSION_STICKY` | `on` | 会话保持。`on` 复用上次成功的模型（按用户持久化）；`off` / `0` / `false` / `no` 则每次请求从头按策略路由 |
| `AI_LONG_CONTEXT_TOKENS` | `0` | 长对话档位上限阈值（估算 token 数）。`0` 关闭；设为正整数（如 `50000`）后，达到该阈值的请求只用 `AI_LONG_CONTEXT_MAX_TIER` 以内的档位 |
| `AI_LONG_CONTEXT_MAX_TIER` | `paid` | 长对话允许的最高计费档位：`free` / `credit` / `paid`。若该档位下没有任何候选，则保留原候选列表，避免请求必然失败 |

> 说明：当前成功缓存按用户维度隔离（`router_state` 表以 `user_id` 为主键），本项目本身是多租户按用户隔离；会话保持通过上述开关控制，不按单个 API Key 细分。工具调用（`tools` / `tool_calls`）暂不透传，统一入口面向纯文本对话与生图场景。

## 数据库表（MySQL）

数据库：`ai_model_assistant`（`utf8mb4` / `utf8mb4_unicode_ci`），建表 SQL 见 `backend/src/ai_model_assistant/sql/schema.sql`。

| 表名 | 表注释 | 说明 |
| --- | --- | --- |
| `users` | 用户表 | 用户名、PBKDF2 密码哈希、是否管理员、是否禁用登录、创建时间 |
| `sessions` | 用户登录会话表 | 会话令牌哈希、所属用户、创建 / 过期时间 |
| `api_keys` | 项目 API Key 表 | Key ID、名称、Key 哈希、脱敏前缀 / 末四位、所属用户、创建 / 上次使用 / 吊销时间 |
| `provider_configs` | 模型厂商配置表 | 所属用户、厂商标识（`(user_id, provider)` 联合主键）、API Key 密文与末四位、自定义接口地址、模型列表、免费截止时间、启用状态、优先级、修改人、创建 / 更新时间；每个用户独立配置、互不可见 |
| `usage_logs` | API 调用用量日志表 | 用户、API Key、命中的厂商 / 模型、状态、总耗时、是否流式、首 token 延迟、切换次数、各模型尝试明细 JSON、上下文构成 JSON（按角色 token / 条数 / 图片分段数，**不含提示词原文**）、Token 用量、错误信息、调用时间 |
| `usage_attempts` | API 调用逐次尝试明细表 | 每次候选调用 / 跳过一行：状态、错误类型与信息、耗时、首 token 延迟、是否已提交内容、冷却截止时间、缓存命中、Token 用量 |
| `candidate_health` | 候选冷却与健康状态表 | 每 (用户, 候选模型) 一行：冷却截止时间与原因、连续失败次数、累计失败次数、最近错误 / 尝试 / 成功时间 |
| `model_catalog` | 模型元数据目录表 | 全局共享的上下文窗口 / 最大输出 / 价格等元数据，供上下文预检使用；缺失时回退内置目录 |
| `router_state` | 路由器成功缓存表 | 每个用户聊天 / 生图各自实际命中的成功候选，分开缓存、跨进程 / 重启复用 |
| `claim_tasks` | 免费额度领取任务清单 | 按用户记录领取任务（ModelScope 每日额度等）上次手动标记已领取的时间 |

所有表与字段均带有中文 `COMMENT` 注释；表之间通过外键关联（用户删除时级联删除会话、Key 与其厂商配置，配置修改人置空）。旧库启动时 `db.init_db()` 会自动建新表、补齐新增列，并把原全局 `provider_configs` 数据迁移到原修改人名下、调整为按 `(user_id, provider)` 隔离的主键。

## 测试

```powershell
cd D:\py_workspace\ai_model_assistant\backend
pytest
```

测试会自动读取 `backend/.env` 的 MySQL 配置，使用独立测试库 `ai_model_assistant_test`（测试结束自动删除），不会影响正式库。测试还会使用临时加密密钥文件，不会写入 `backend/data/`。
