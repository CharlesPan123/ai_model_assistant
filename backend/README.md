# AI Model Assistant · 后端

Python 后端（MySQL + PyMySQL），提供：

- 用户名 / 密码注册登录（PBKDF2 密码哈希 + HttpOnly 会话 Cookie）
- 项目 API Key 管理（创建 / 列表 / 注销，明文仅创建时返回一次）
- 厂商 API Key 配置（每个用户独立配置自己的厂商，密钥 Fernet 加密后保存到 MySQL，接口仅返回脱敏末四位）
- 统一 OpenAI 兼容接口 `POST /v1/chat/completions`：按 API Key 所属用户的配置与优先级尝试免费模型渠道，模型免费期已过或调用失败（限流 / 额度耗尽 / 密钥失效等）时自动切换到下一个，并携带完整上下文
- 错误分类与冷却：区分可切换 / 不可切换错误，`Retry-After` 与指数退避冷却持久化到 `candidate_health`；请求前按模型上下文窗口预检；同一候选并发受限
- 流式响应（SSE）：`stream: true` 时在首个有意义内容提交前可无感切换上游，提交后失败不再切换；支持 `stream_options.include_usage`
- 用量统计：按 API Key、按厂商 / 模型统计当前用户自己的请求数、累计耗时、自动切换次数、Token 用量与最近调用记录（含跳过原因、首 token 延迟、提交标记与冷却截止时间；失败请求同样记录最后尝试的厂商 / 模型；最近调用记录支持分页，默认每页 5 条）
- 全功能按用户（租户）隔离：管理员与其他角色权限完全一致，每个账户只能看到并使用自己的 API Key、厂商配置、模型路由、调用日志与统计
- MySQL 存储：启动时自动建库建表（`ai_model_assistant`），所有表与字段均带中文注释

## 目录结构

```
backend/
├── .env.example                  # 配置示例（MySQL、服务参数；厂商 API Key 不写这里）
├── pyproject.toml                # 依赖、命令入口、pytest 配置
├── README.md
├── data/secret.key               # 首次保存厂商 Key 时自动生成的加密密钥（已 gitignore）
├── src/ai_model_assistant/
│   ├── __init__.py
│   ├── __main__.py               # python -m ai_model_assistant（CLI）
│   ├── api_keys.py               # 项目 API Key 管理
│   ├── assistant.py              # CLI 对话上下文
│   ├── auth.py                   # 用户注册、登录、会话
│   ├── candidate_health.py       # 候选冷却 / 健康状态（内存 + MySQL 写穿）
│   ├── cli.py                    # 命令行入口
│   ├── config.py                 # 环境变量 / .env / MySQL 配置
│   ├── context_window.py         # 上下文窗口目录、token 估算与预检
│   ├── db.py                     # MySQL 连接、建库建表（python -m ai_model_assistant.db）
│   ├── error_policy.py           # 错误分类、冷却策略、Retry-After 解析与脱敏
│   ├── lanes.py                  # 每 (用户, 候选) 并发通道
│   ├── model_router.py           # 免费模型自动切换路由器（含流式 route_stream）
│   ├── provider_configs.py       # 厂商配置 CRUD、密钥加密与候选模型加载
│   ├── security.py               # 密码哈希、令牌、Fernet 加解密
│   ├── server.py                 # HTTP 服务（账号、Key、统计、渠道、厂商配置、/v1 接口与 SSE）
│   ├── stream_relay.py           # SSE 头提交、心跳、chunk 重写与提交点状态机
│   ├── usage.py                  # 调用日志与用量统计查询
│   ├── prompts/system.txt
│   ├── sql/schema.sql            # MySQL 表结构（含完整表注释与字段注释）
│   └── providers/
│       ├── __init__.py
│       ├── base.py               # Provider 抽象、ProviderError 与流式默认实现
│       ├── openai_compat.py      # OpenAI 兼容调用、SSE 解析与错误分类
│       └── registry.py           # 24 个免费厂商定义、默认地址/模型与配置解析
└── tests/                        # pytest 测试（使用独立的 ai_model_assistant_test 库）
```

## 快速开始

要求 Python 3.10+，并可访问 MySQL 8.0+。

```powershell
cd D:\py_workspace\ai_model_assistant\backend

# 1. 复制并填写 .env（只需 MySQL 连接与服务参数）
copy .env.example .env

# 2. 安装（依赖 PyMySQL、cryptography）
pip install -e ".[dev]"

# 3. 启动 HTTP API（默认 http://127.0.0.1:8000，首次启动自动建库建表）
ai-assistant-server

# 可选：单独初始化数据库
python -m ai_model_assistant.db

# 可选：命令行对话（走 AI_BASE_URL / AI_API_KEY / AI_MODEL，与管理后台无关）
ai-assistant
ai-assistant -p "你好"
```

不安装时（在 `backend` 目录下）：

```powershell
$env:PYTHONPATH = "src"
python -m ai_model_assistant.server
```

服务默认会在 `frontend/dist` 存在时直接托管前端页面：生产环境先执行 `npm run build`，然后访问 `http://127.0.0.1:8000` 即可。

## 数据库（MySQL）

- 数据库名：`MYSQL_DATABASE`（默认 `ai_model_assistant`），字符集 `utf8mb4`，排序规则 `utf8mb4_unicode_ci`
- 表结构文件：`src/ai_model_assistant/sql/schema.sql`，包含 5 张表：
  - `users`：用户表（含 `is_admin` 与 `disabled` 禁用登录标记；旧库启动时自动补列）
  - `sessions`：用户登录会话表
  - `api_keys`：项目 API Key 表
  - `provider_configs`：模型厂商配置表（以 `(user_id, provider)` 为主键，保存每个用户自己的厂商 API Key 密文、模型、免费截止时间、优先级等）
  - `usage_logs`：API 调用用量日志表
- 所有表与字段均有中文 `COMMENT`
- 后端启动时 `db.init_db()` 会自动执行 `CREATE DATABASE IF NOT EXISTS` 与 `CREATE TABLE IF NOT EXISTS`（幂等），也可以运行 `python -m ai_model_assistant.db` 手动初始化
- 所有时间字段均以 UTC 存储；API 返回时为 Unix 时间戳（秒）

## 模型渠道配置（每个用户在页面独立配置，不走 .env，按账户隔离）

厂商 API Key 等配置保存在 MySQL `provider_configs` 表中，每个用户（无论是否为管理员）均可登录后在「厂商 API Key 配置」页面填写自己的配置；配置仅本人可见可用，不会影响其他账户：

- 读取：`GET /api/provider-configs`，返回当前用户全部 24 家厂商的配置信息，API Key 只返回 `has_key` 与末四位脱敏值
- 保存：`PUT /api/provider-configs/<厂商>`，可提交 `api_key`、`models`、`free_until`、`base_url`、`priority`、`enabled`、`clear_api_key`；`api_key` 留空表示保持原密钥，`clear_api_key: true` 表示清除
- 清除：`DELETE /api/provider-configs/<厂商>`，只清除当前用户自己的配置
- 保存/清除后服务会立即从数据库重新加载当前用户的候选模型并重建其专属路由器，无需重启；其他用户的路由状态不受影响
- 旧库升级时 `db.init_db()` 会自动把原全局配置迁移到原修改人（`updated_by`）名下，并按 `(user_id, provider)` 调整主键

安全说明：

- 厂商 API Key 使用 Fernet（AES-128-CBC + HMAC）对称加密后存入 `api_key_cipher` 字段，数据库不保存明文
- 加密密钥文件默认是 `backend/data/secret.key`，首次保存配置时自动生成（已 gitignore），也可通过 `AI_SECRET_KEY_FILE` 环境变量指定路径；请妥善备份，丢失后无法解密已保存的密钥
- 任何接口都不会回传厂商 API Key 明文，前端只显示末四位

支持 24 家 OpenAI 兼容协议的免费模型厂商：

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

- `note`：只读的厂商特殊配置提醒，随厂商定义返回（配置页在列表显示「特殊配置」标记、在编辑弹窗显示醒目提醒横幅）
- `cloudflare`：接口地址包含占位符，保存时若仍包含 `{account_id}` 会被拒绝，必须先替换为实际账户 ID
- `cohere`：免费试用 Key 每月 1000 次、仅限评估测试，不可生产/商用
- `requesty`：免费模型约 200 次/天、20 RPM，名单会变动，部分模型记录提示词或用于训练
- `typhoon`：永久免费研究展示 API，主打泰语/英语，调用数据用于改进模型
- `moark`：需 Gitee 登录及开发者认证，每天共 100 次免费调用（所有模型合计）
- `gonka`：每月至少 100 万 Tokens、每月 1 日重置，可能需手机号验证
- `meganova`：免绑卡，每个免费模型 50 次/天，输入内容授权范围较宽，勿发敏感信息
- `sealion`：概念验证 Key（约 10 RPM、需 Google 登录），不保证可用性或有效期
- `sensenova`：公测期免费（约每模型 1500 次/5 小时），需手机号及实名认证
- `volcengine`：需实名；Doubao-Lite 据活动长期免费但约 2 QPS，务必开启「安心体验」防止后付费，模型可改填 `ep-` 接入点 ID
- `tencent_tokenhub`：限时新人福利（截至 2026-12-31），每个语言模型 100 万 Tokens，需实名认证，非长期免费

字段规则：

- `api_key`：该厂商 API Key；未填写或已停用的厂商会被自动跳过
- `models`：逗号分隔的模型列表，留空使用默认模型；支持 `模型名@2026-12-31T23:59:59+08:00` 为单个模型单独设置免费截止时间
- `free_until`：该厂商所有模型的免费截止时间（ISO 8601，如 `2026-12-31T23:59:59+08:00`），可选，留空表示不限，过期后自动跳过；厂商真实截止时间无法自动获知，后台快捷按钮可自动生成相对时间
- `base_url`：自定义接口地址（可选，需以 `http://` 或 `https://` 开头；留空使用默认地址）
- `priority`：`0-9999` 的整数，数字越小越靠前；相同优先级按上表内置顺序
- `enabled`：是否启用该厂商
- 各厂商的免费模型名称会随时间调整，请以厂商控制台为准，在后台页面修改模型列表即可

### 自动切换规则

1. 模型配置的 `free_until` 已过期（`free_expired`）的候选直接跳过；冷却中（`resting`）、上下文窗口放不下（`context_overflow`）或并发名额已满（`busy`）的候选也会跳过并记入尝试明细。
2. 没有成功缓存时，按配置顺序逐个尝试候选（免费 → 积分 → 付费，同类按优先级）；错误按类型处理：请求参数错误（400/413/422）、内容审核拦截不切换也不冷却；额度耗尽 / 密钥失效 / 限流 / 5xx / 超时 / 网络异常等切换并进入冷却；上下文超窗只切换不冷却。
3. 一旦某个模型成功，它会被记入成功缓存：**后续请求优先只调用这个缓存的模型**，不再逐个尝试其他候选；冷却中的候选排到最后，每轮最多探测最早恢复的一个，成功调用后清空冷却与连续失败计数。
4. 缓存的模型失败时立即从缓存移除，并在本次请求内继续兜底尝试其余候选；厂商被停用、模型被删除或免费期过期时缓存同样会被删除。
5. 每次切换都把**同一份完整 messages 上下文**发给下一个模型，因此新厂商可以接着上文继续对话。
6. 当所有已配置模型都不可用 / 免费期已过时，返回 `503` 和 `all_models_exhausted`；若所有候选都因上下文超窗而不可用且无其他实质失败，返回 `400` 和 `context_length_exceeded`；两种失败都会记录日志。
7. 流式请求在首个有意义内容发给客户端之前可无感切换候选；提交后失败不再切换，改为发送 SSE 错误事件与 `[DONE]`；客户端主动断开不冷却厂商也不清除成功缓存。全部候选在提交前失败时尚未发送 SSE 头，仍返回普通 JSON 错误响应。
8. 成功缓存持久化到 MySQL 的 `router_state` 表：聊天（`preferred_key`）与生图（`image_preferred_key`）分开缓存、互不覆盖，跨进程、跨服务重启生效；冷却 / 失败状态持久化到 `candidate_health` 表（生图使用 `provider:model|image` 独立健康键）；修改厂商配置后路由器会立即重建，缓存中的厂商/模型若已失效会被自动清除，且只清对应类型的缓存。
9. 生图请求不写入聊天成功缓存、聊天请求也不写入生图成功缓存；生图缓存的模型生成失败 / 不可用时，本次请求自动切换其他模型，成功后更新生图缓存。

## Docker

仓库根目录提供 `Dockerfile`、`docker-compose.yml`、`docker-compose.with-mysql.yml`，前端构建产物与后端在同一个镜像中，后端通过 `AI_STATIC_DIR=/app/frontend/dist` 托管页面。

```powershell
cd D:\py_workspace\ai_model_assistant
copy backend\.env.example backend\.env   # 已有 backend\.env 可跳过

# 连接外部 MySQL（读取 backend/.env）
docker compose up -d --build

# 或叠加一个容器内 MySQL 8.0
docker compose -f docker-compose.yml -f docker-compose.with-mysql.yml up -d --build
```

- 访问地址：http://127.0.0.1:8000（可用 `APP_PORT` 修改映射端口）
- 镜像内以非 root 用户运行，后端监听 `0.0.0.0:8000`，健康检查为 `GET /api/health`
- 加密密钥保存在命名卷 `ai_secret_data` 的 `/app/data/secret.key`，不要用 `docker compose down -v` 误删
- 镜像构建不包含 `backend/.env` 与 `backend/data`，敏感配置只在运行时注入；厂商 API Key 仍然登录后台“厂商 API Key 配置”页面填写
- Nginx 反向代理部署见 `deploy/`：`deploy/docker-compose.yml` + `deploy/nginx.docker.conf`（应用仅内部暴露 8000；Nginx 镜像由根目录 `Dockerfile` 的 `nginx` 阶段构建，托管前端静态页面并代理 `/api`、`/v1`，宿主机端口默认 18080，避免与 80 / 8080 等已有服务冲突，可用 `HTTP_PORT` 修改）；宿主机 Nginx 配置示例为 `deploy/nginx.conf.example`
  ```powershell
  cd D:\py_workspace\ai_model_assistant\deploy
  docker compose up -d --build
  # 访问 http://127.0.0.1:18080
  ```

## HTTP API

### 管理后台接口（会话 Cookie 认证）

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/api/health` | 公开 | 健康检查 |
| `POST` | `/api/auth/register` | 公开 | `{"username","password"}`，注册并自动登录；首个注册用户自动成为管理员（角色不影响功能隔离） |
| `POST` | `/api/auth/login` | 公开 | 登录并写入 HttpOnly `session` Cookie |
| `POST` | `/api/auth/logout` | 登录 | 退出登录 |
| `GET` | `/api/auth/me` | 登录 | 当前登录用户 |
| `GET` | `/api/keys` | 登录 | 仅返回当前用户自己的 API Key 列表 |
| `POST` | `/api/keys` | 登录 | `{"name"}` 为当前用户创建 API Key，响应中 `key` 为完整明文（仅此一次） |
| `DELETE` | `/api/keys/<id>` | 登录 | 删除（软吊销）自己的 API Key；不能删除他人 Key（管理员同样不可） |
| `POST` | `/api/usage/report` | 项目 API Key | 外部工作流上报一次模型调用（Bearer `sk-aima-...`），立即写入统计 |
| `GET` | `/api/stats` | 登录 | 仅返回当前用户自己的用量统计；支持 `&key_id=<id>`（`scope` 参数不再生效，始终按用户隔离）；最近调用记录分页：`&recent_page=<页码>&recent_page_size=<每页条数>`（默认第 1 页、每页 5 条），响应附带 `recent_total` / `recent_page` / `recent_page_size` / `recent_total_pages` |
| `GET` | `/api/providers` | 登录 | 当前用户已加载的模型渠道及状态，附 `known_providers`（全部内置厂商的官网地址、是否已配置等） |
| `GET` | `/api/provider-configs` | 登录 | 查看当前用户自己的厂商配置（厂商 API Key 仅返回脱敏信息） |
| `PUT` | `/api/provider-configs/<id>` | 登录 | 保存当前用户自己的厂商配置并立即重载其专属路由 |
| `DELETE` | `/api/provider-configs/<id>` | 登录 | 清除当前用户自己的厂商配置并立即重载其专属路由 |
| `GET` | `/api/admin/users` | 管理员 | 查看已注册用户列表与总数（`users`、`total`） |
| `PUT` | `/api/admin/users/<id>/disabled` | 管理员 | `{"disabled": true/false}` 禁用 / 恢复指定账号登录；禁用后清理其会话并拒绝其 API Key 调用，不能禁用自己 |

### 统一调用接口（Bearer 项目 API Key 认证）

`/v1/chat/completions` 与 `/v1/models` 均按 API Key 所属用户隔离：只使用该用户自己的厂商配置与路由状态。

```bash
curl -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-aima-你的密钥" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "auto",
    "messages": [
      {"role": "system", "content": "你是一个乐于助人的助手"},
      {"role": "user", "content": "你好"}
    ]
  }'
```

- 兼容 OpenAI Chat Completions 请求 / 响应格式，`model` 字段可随意填写（由后端自动路由）；非流式响应额外包含 `provider`（最终命中的厂商标识）
- 成功响应中 `usage` 包含 `prompt_tokens` / `completion_tokens` / `total_tokens`
- 上下文由客户端在每次请求的 `messages` 中携带（标准 OpenAI 用法），切换厂商时后端原样传递完整历史
- 全部模型不可用时返回 `503`：`{"error":{"code":"all_models_exhausted",...},"attempts":[...]}`；全部候选上下文超窗且无其他实质失败时返回 `400`（`context_length_exceeded`）
- 流式响应：请求体 `"stream": true`（严格布尔；其他值视为非流式）时返回 `Content-Type: text/event-stream; charset=utf-8`，响应头含 `Cache-Control: no-cache, no-transform`、`X-Accel-Buffering: no`、`Connection: close`。每个 chunk 重写为统一的 `chat.completion.chunk`（同一 `id`、`object`、`model`、`provider`）；仅当 `"stream_options": {"include_usage": true}` 时转发末尾的 usage 尾块；结束发送 `data: [DONE]`。提交后失败发送 `data: {"error": {...}}` 再发 `[DONE]`；客户端断开不冷却厂商。图片生成请求即使带 `stream: true` 仍按非流式 JSON 返回
- SSE 经 Nginx 反代时必须关闭缓冲（`proxy_buffering off; proxy_cache off;`），仓库的 `deploy/nginx.docker.conf` 与 `deploy/nginx.conf.example` 已配置
- `GET /v1/models`（同样需要 Bearer Key）返回当前已加载的模型列表

### 外部工作流调用记录上报（无法经过本服务时使用）

如果钉钉机器人 / 工作流直接调用厂商接口，请求不会经过本服务，也就无法自动记录。可以让工作流在每次模型调用完成后，用项目 API Key 上报一次：

```bash
curl -X POST http://127.0.0.1:8000/api/usage/report \
  -H "Authorization: Bearer sk-aima-你的密钥" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "zhipu",
    "provider_name": "智谱 BigModel",
    "model": "glm-4.5",
    "status": "success",
    "duration_ms": 1200,
    "prompt_tokens": 10,
    "completion_tokens": 20,
    "total_tokens": 30,
    "attempts": [
      {"provider":"zhipu","provider_name":"智谱 BigModel","model":"glm-4.5","status":"success","duration_ms":1200}
    ]
  }'
```

`status` 为 `success` / `failed`；`provider`、`model` 必填；`duration_ms`、Token 数、`attempts`、`failover_count`、`error` 可选。写入成功后返回 `201 {"ok": true}`，统计页会自动刷新显示。

## 测试

```powershell
cd D:\py_workspace\ai_model_assistant\backend
pytest
```

测试会自动读取 `backend/.env` 的 MySQL 连接信息，使用独立的 `ai_model_assistant_test` 数据库并在结束后清理，不影响正式库 `ai_model_assistant`；加密密钥使用临时文件，不会写入 `backend/data/`。

## 其它环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AI_SESSION_DAYS` | `7` | 登录会话有效天数 |
| `AI_COOKIE_SECURE` | `0` | 设为 `1` 时 Cookie 附加 `Secure`（HTTPS 部署） |
| `AI_STATIC_DIR` | `frontend/dist` | 后端托管的前端构建产物目录 |
| `AI_SECRET_KEY_FILE` | `backend/data/secret.key` | 厂商 API Key 加密密钥文件路径 |
| `AI_CHAT_TIMEOUT_SECONDS` | `60` | 单次上游请求网络超时（秒）；流式响应下作用于每次 socket 读 |
| `AI_STREAM_HOLD_HEARTBEAT_SECONDS` | `3` | 首个有意义内容前发送 SSE 心跳注释的间隔（秒） |
| `AI_STREAM_KEEPALIVE_SECONDS` | `5` | 内容提交后无新 chunk 时发送 keep-alive 注释的间隔（秒） |
| `AI_STREAM_TOTAL_TIMEOUT_SECONDS` | `600` | 单次流式响应的总超时（秒） |
| `AI_CANDIDATE_MAX_CONCURRENCY` | `3` | 每 `(用户, 候选模型)` 同时进行的上游调用上限（仅本进程） |
| `AI_CANDIDATE_QUEUE_SECONDS` | `5` | 并发名额已满时等待的最长秒数，超时后跳过该候选（`busy`） |
| `AI_CONTEXT_SAFETY_FACTOR` | `1.15` | 上下文窗口 token 估算安全系数（小于 1 时回退默认值） |

### 通过聊天接口生成图片

无需为生图模型做特殊标记。明确要求画图的聊天消息会按免费、积分、付费及优先级顺序，逐个尝试已配置模型的 `/images/generations` 接口：模型能否生图完全由厂商返回结果决定，不支持的模型会被跳过并自动切换到下一个模型，所有模型都失败时才返回 503；文字对话不会调用生图接口。生图成功记录与冷却使用独立的健康键，不影响同一模型继续用于聊天。请确认渠道返回可访问的图片 URL，上游客户端需要能显示 Markdown 图片。当前不支持仅返回 Base64 的生图服务，以及图片编辑和多轮修改；意图识别使用保守规则，流程图 / 图片描述等文本请求不会误触发。旧配置中的 `image:` 前缀仍兼容（自动忽略前缀）。

### 控制聊天响应时长

`/v1/chat/completions` 支持将上游传入的 `max_tokens` 或 `max_completion_tokens` 转发至模型渠道（只能指定一个正整数）；请根据任务设置合适的输出上限。较小的上限可能截断答案，具体支持情况以渠道为准。默认等待完整回复（非流式 JSON）；传入 `"stream": true` 可获取 SSE 流式响应。统计页显示每次调用的输入、输出 Token、是否流式、首 token 延迟及模型尝试耗时，可用于排查。`AI_CHAT_TIMEOUT_SECONDS` 可配置单次请求的网络超时（默认 60 秒），超时后会尝试其他候选；它并非整体请求时限，过短可能增加失败、重复请求和费用。流式请求另有 `AI_STREAM_HOLD_HEARTBEAT_SECONDS` / `AI_STREAM_KEEPALIVE_SECONDS` / `AI_STREAM_TOTAL_TIMEOUT_SECONDS` 可调。
