# 借鉴 magpie 的改造方案

> 状态：**P0–P2 已实现**（2026-12-22），全量测试 215 passed，前端构建通过
> 参考文档：https://usemagpie.ai/docs/zh/start （2026-12-22 读取全文）
> 适用代码：`backend/src/ai_model_assistant/`、`frontend/src/`
> 目标：从 magpie 中挑出**与本项目定位契合**的能力，给出可验收、可回滚的改造路径；明确划出不借鉴的部分。

## 实现状态总览（2026-12-22）

| 项 | 状态 | 关键实现 | 验证 |
|---|---|---|---|
| P0-1 多模态图片透传 | ✅ 已实现 | `server.py:normalize_messages` 保留 `image_url` 分段；`providers/image.py:image_prompt` 对多模态消息返回 None 走视觉聊天 | `test_multimodal_messages.py` + 集成测试 |
| P0-2 生图识别兜底 | ✅ 已实现 | `image.py` 正则扩充中英文变体；`server.py` 生图"不支持"时回退聊天（额度/网络故障不回退） | `test_image.py` + `test_image_unsupported_falls_back_to_chat` |
| P1-3 档位内策略 + 会话保持 | ✅ 已实现 | `model_router.py:apply_routing_strategy`（order/pace，档位不越界）+ `AI_ROUTING_STRATEGY`；`session_sticky` + `AI_SESSION_STICKY` | `test_routing_strategy.py` |
| P1-4 长对话档位上限 | ✅ 已实现 | `model_router.py:apply_long_context_limit` + `AI_LONG_CONTEXT_TOKENS` / `AI_LONG_CONTEXT_MAX_TIER`，默认关闭 | `test_long_context_limit.py` |
| P2-5 上下文构成分析 | ✅ 已实现 | `context_window.py:analyze_context_composition` + `usage_logs.context_json` + 前端展示；**只存数字不存原文** | `test_context_composition.py` + 集成测试 |
| 不做/暂缓项 | ⏸/❌ | 见第 0、6 节 | — |

**新增环境变量**（均有安全默认值，不设置即保持原行为）：
- `AI_ROUTING_STRATEGY`：默认 `order`；设 `pace` 让快到期的免费额度先用
- `AI_SESSION_STICKY`：默认 `on`；设 `off` 每次从头路由
- `AI_LONG_CONTEXT_TOKENS`：默认 `0`（关闭）；设阈值（如 `50000`）后长对话只用 `AI_LONG_CONTEXT_MAX_TIER`（默认 `paid`）以内档位

**重要取舍说明**：
- per-Key 会话缓存隔离未做——`router_state` 主键是 `user_id` 且有外键约束，改为 per-Key 是破坏性迁移；当前 per-user 成功缓存已提供会话亲和，且本项目多租户按 user 隔离。会话保持改为通过 `AI_SESSION_STICKY` 开关控制，不动 schema。
- 工具调用（tools/tool_calls）透传未做——调用方确认只发文字。

**回滚**：所有新环境变量删除即恢复原行为；schema 新增列 `context_json` 为可空列，不删除不影响运行。

---

## 0. 结论先行：该借鉴什么，不该借鉴什么

magpie 和本项目是**两类产品**，不能照搬。先看定位差异：

| | magpie | 本项目（AI Model Assistant） |
|---|---|---|
| 形态 | 跑在本机的桌面应用 + 托盘 + 网关 | 服务端 HTTP 网关 + Web 管理后台，多租户 |
| 核心动作 | 改写本机 Agent 配置文件，给每个 Agent 选模型 | 每账户一个 API Key，后端在 24 家厂商间自动切换 |
| 模型来源 | 订阅登录 / 厂商 Key / 本地模型 / 自定义 URL | 24 家厂商预设 Key，加密存 MySQL |
| 计费观 | 多账号按额度/价格/速度智能路由，省钱是手段之一 | **免费 → 积分 → 付费 是产品核心承诺**（`model_router.py:1`） |
| 协议 | OpenAI / Anthropic / Gemini 三协议互转 | 仅 OpenAI `/v1/chat/completions`，出站统一 OpenAI 兼容 |

基于这个差异，判断如下：

| 能力 | 是否借鉴 | 理由 |
|---|---|---|
| **请求级模型指定（轻量版"给 Agent 选模型"）** | ⏸ 暂缓（2026-12-22 重估） | 调用方契约已明确：只对接 `/v1` 统一网关、不指定模型、不区分聊天/生图。无真实需求，不做 |
| **路由策略化 + 会话保持** | ✅ 推荐（约束见下） | 现有硬编码排序是策略的一个特例，泛化风险低；但**默认排序不变**（见第 3 节） |
| **规则式分流（长对话/压缩走便宜模型）** | ⭕ 可选 | 契合省钱诉求；但调用方不传模型/意图，收益有限，优先级下调 |
| **模型 ID 别名 / 统一命名** | ⏸ 暂缓 | 调用方不指定模型，别名失去主要用途 |
| **调用方无关的生图/聊天自动识别** | ✅ 强推荐（改造点五） | 调用方"只发 /v1、不区分模式"是硬约束，当前实现有真实缺口 |
| **用量：上下文构成分析** | ⭕ 可选 | 有 trace 基础，属于锦上添花 |
| **Anthropic / Gemini 入口与协议转换** | ❌ 不做 | 调用方只对接 OpenAI 兼容 `/v1`；设计文档亦列为 P1/P2（`docs/design-p0-gateway.md:17`） |
| **方案保存（一键切换所有设置）** | ⭕ 暂缓 | 多租户下价值弱于单机场景 |
| **Agent 配置管理（Claude Code/Codex 等）** | ❌ 不借鉴 | 定位冲突：本项目是服务端多租户，无本机 Agent 配置文件可改 |
| **订阅 OAuth 登录 / 本机账号发现** | ❌ 不借鉴 | 架构冲突 + 合规与维护成本高，与"免费 Key 聚合"路线不同 |
| **桌面应用 / 托盘 / daemon / 多机同步** | ❌ 不借鉴 | 部署形态完全不同 |

**一句话**：借鉴 magpie 的**路由智能**；不借鉴它的**模型可选性 / 本机 Agent 管理 / 桌面应用形态**。

### 2026-12-22 已确认的四项决策

1. **调用方契约**：调用方只对接 `/v1/chat/completions` 统一网关，不区分普通对话与生图模式，不指定模型，不要求 Anthropic 协议。→ 改造点一（请求级模型指定）**降级为暂缓**；Anthropic 协议**不做**。
2. **会话边界**：以 **API Key** 作为会话边界（各 Key 本就相互隔离）。→ 会话保持按 Key 维度实现。
3. **策略优先级**：**保持现状——免费 → 积分 → 付费**。`pace`（到期前用完）**不压过** `billing_type`，只在同一计费档位内生效。→ 默认排序不变，这是兼容性红线。
4. **调用方是普通应用**：只发文字、收文字 + 生图，**不发 `tools`/`tool_calls`/采样参数**。→ 5.5.3（参数透传 / 工具调用）**不做，保持现状**。这是与 magpie"工具调用支持"的唯一实质差距点，但当前无需求，接受该差距。

> 约束变更带来的新关注点：调用方不区分模式意味着网关必须**自动、可靠地区分聊天与生图**，且要能处理它发来的任意 OpenAI 格式请求。第 4 节厂商对接审查聚焦于此。

---

## 1. 知识卡

- **任务**：确定 magpie 中值得本项目借鉴的能力，并给出改造方案
- **版本/环境**：本项目 Python 3.10+ / 标准库 `http.server` + PyMySQL + Vue 3（无框架）；magpie 文档为中文站 `start` 页，2026-12-22 读取
- **已查来源**：
  1. magpie 官方文档：`https://usemagpie.ai/docs/zh/start` —— 供应商/Agent/网关/路由组/规则/用量/CLI/FAQ 全文
  2. 项目设计文档：`docs/design-p0-gateway.md:17` 明确本轮不做"路由组与策略枚举、会话亲和、Anthropic /v1/messages 与 Responses 入口、每 Key 配额、成本核算"
  3. 路由实现：`backend/src/ai_model_assistant/model_router.py:167-291`（候选排序、成功缓存）
  4. 候选模型：`backend/src/ai_model_assistant/providers/registry.py:285-303`（`ModelCandidate` 字段）、`:612-674`（排序规则）
  5. 数据模型：`backend/src/ai_model_assistant/sql/schema.sql`（`provider_configs`、`router_state`、`candidate_health`、`model_catalog`）
  6. 请求入口：`backend/src/ai_model_assistant/server.py:_post_chat`（`model` 字段当前**未被读取**）
- **关键结论**：
  - 当前路由是"计费档位固定排序 + 成功缓存置顶 + 冷却 + 上下文预检"，本质是**一个写死的单策略**
  - `ModelCandidate` 已有 `billing_type/priority/free_until`，足以支撑策略化改造，无需重做数据模型
  - 请求不读 `model` 字段，导致本项目无法像 magpie 那样"按 Agent 选模型"——这是最大的可借鉴缺口
- **仍不确定**：
  - 真实调用方是否有"指定模型"或"Anthropic 协议"需求（需用户确认，见第 7 节）
  - 多租户下"会话"边界如何定义（当前无会话概念，只有 API Key）
- **验证方法**：每个改造点在实现前先写单测与最小复现，见各节"验收标准"
- **假设与风险**：假设"免费优先"为不可破坏的默认值；任何策略化改造必须保证默认行为与现在逐字节一致

---

## 2. 改造点一：请求级模型指定（⏸ 暂缓，2026-12-22 重估）

> **重估结论**：调用方契约已明确——只对接 `/v1`、不区分模式、不指定模型。此改造点**不做**，保留以下设计供以后有真实需求时启用。

### 2.1 为什么这是最该借鉴的

magpie 的招牌功能是"给每个 Agent 选模型"，它靠**改写 Agent 配置文件**实现——这对本项目是完全错误的路径（服务端管不到用户本机配置）。

但它要达到的**效果**——"同一个网关，不同调用方用不同模型"——本项目可以用一个字段实现：让 `/v1/chat/completions` 读取 `model` 字段。Claude Code、Codex、Cursor 等几乎所有 Agent 都会在请求里带 `model`，只要网关认这个字段，**不用改任何 Agent 配置**就能达到 magpie 的效果。

### 2.2 现状

- `server.py:_post_chat`（约 1242-1519 行）只解析 `max_tokens` / `max_completion_tokens` / `stream` / `stream_options`，**完全忽略 `model`**
- 路由完全由候选排序 + `router_state.preferred_key` 决定

### 2.3 目标契约

| 请求 `model` | 行为 | 兼容性 |
|---|---|---|
| 缺省 / `auto` / `magpie-auto` | 现有自动路由（免费→积分→付费） | 完全不变 |
| 具体模型名（如 `glm-4-flash`） | 只在该模型的候选中路由；不存在则退回自动路由并记录告警 | 新增 |
| `provider:model`（如 `zhipu:glm-4-flash`） | 精确指定候选；不存在则 4xx + 明确错误 | 新增 |

**失败语义**：指定模型不可用时，**不跨模型静默降级**（否则用户以为在用 A，实际用了 B，与"免费优先"的透明降级语义不同）。返回 4xx 并在 `usage_attempts` 记录。

### 2.4 涉及文件

- `backend/src/ai_model_assistant/server.py:1333-1345`：请求体解析，新增 `model` 字段透传
- `backend/src/ai_model_assistant/model_router.py:277-291`：`_ordered_candidates()` 增加按指定 key 过滤的分支
- `backend/src/ai_model_assistant/usage.py`：记录 `requested_model` 字段
- `backend/src/ai_model_assistant/sql/schema.sql`：`usage_logs` 增列 `requested_model VARCHAR(255)`
- `frontend/src/components/StatsPanel.vue`：最近调用里展示"请求模型 / 实际模型"

### 2.5 验收标准

1. `model` 缺省时，响应、路由顺序、failover 数与改造前**逐字节一致**（回归测试）
2. `model="glm-4-flash"` 时只命中该候选，用量明细显示请求模型与实际模型
3. `model="不存在的模型"` 时返回 4xx，`usage_attempts` 有记录，且不发起任何上游请求
4. 流式（SSE）与非流式两条路径都覆盖

### 2.6 风险与回滚

- 风险：某些 Agent 发的 `model` 值与本项目模型名不一致，导致误判为"指定模型"。**缓解**：只把 `model` 当精确候选 key 匹配，不匹配一律退回 `auto` 并告警，不 4xx（精确 `provider:model` 形式才 4xx）
- 回滚：默认路径无改动；新增字段加列是幂等迁移（`db.init_db()` 每次执行 `schema.sql`），回滚只需去掉透传分支

---

## 3. 改造点二：路由策略化 + 会话保持（强推荐）

### 3.1 借鉴来源

magpie 的 `routing` 策略：`smart/order/drain/pace-drain/rotate/usage/pace/weight/fast/cheap/free-cheap/fit`，以及会话保持 `auto/session/turn/off/strict`（文档第 98-100 行）。

### 3.2 现状与可复用点

- 排序硬编码在 `registry.py:625-630`：`(billing_rank, priority, _PROVIDER_ORDER)`
- 成功缓存 `model_router.py:277-288`：一旦成功永久置顶，直到失败
- `ModelCandidate` 已有 `billing_type / priority / free_until`，`context_window.py` 已有窗口目录与 `fit_window()`，`model_catalog` 已有价格列（P1 预留）

这些说明：**策略化不需要新造数据模型，只需把排序函数参数化**。

### 3.3 建议落地的策略（按契合度排序）

| 策略 | magpie 语义 | 本项目映射 | 优先级 |
|---|---|---|---|
| `free-cheap` | 先免费，再最便宜 | 现有"免费→积分→付费"默认策略的泛化 | P0（默认，不变） |
| `pace` / `pace-drain` | 到期前用完 | 对接 `free_until`，**仅在同一计费档位内生效，不越档** | P1 |
| `fit` | 小上下文优先 | 复用 `context_window.fit_window()`，**仅档位内生效** | P1 |
| `order` | 按顺序 | 现有 priority 排序即特例 | P1 |
| `rotate` | 轮流 | 需要对 `router_state` 增加轮转游标 | P2 |
| `weight` | 按权重 | 需要新增权重配置字段，档位内生效 | P2 |
| `usage` | 剩余额度最多优先 | 依赖额度数据，本项目没有 | ❌ 不做 |
| `fast` | 速度优先 | 需要首 token 采样（已有 `first_token_ms`） | P2 可选 |
| `smart` | 智能额度排序 | 依赖多账号额度数据，本项目没有 | ❌ 不做 |

> **2026-12-22 决策**：默认排序保持现状——** billing_rank（免费→积分→付费）永远是第一排序键**，任何策略（含 `pace`）只能在同档位内部调整顺序，不得让付费模型排到免费模型前面。

**会话保持**：以 **API Key** 作为会话边界（各 Key 本就相互隔离），实现 magpie 的 `turn`（默认，每轮重路由）/ `session`（Key 生命周期内保持）/ `off`（每请求重路由）三档。`strict` 语义等价于"指定模型不降级"；因调用方不指定模型（改造点一暂缓），`strict` 本次不做。

### 3.4 涉及文件

- `backend/src/ai_model_assistant/providers/registry.py:625-630`：`sort_key` 提升为可注入的 `RoutingPolicy`
- `backend/src/ai_model_assistant/model_router.py:167-291`：构造函数注入策略；`_ordered_with_preferred` 改为策略 + 会话保持共同决定
- `backend/src/ai_model_assistant/sql/schema.sql`：`api_keys` 增列 `routing_policy`、`session_sticky`（默认 `free-cheap` / `turn`）
- `backend/src/ai_model_assistant/api_keys.py`：创建/更新 Key 时接受策略参数
- `frontend/src/components/ApiKeysPanel.vue`：Key 表单增加策略与会话保持下拉
- `frontend/src/views/DashboardView.vue:19`：如需全局策略，增加配置入口

### 3.5 验收标准

1. 默认策略 `free-cheap` + `turn` 的行为与改造前逐字节一致（**必须**，这是兼容性红线）
2. `pace` 策略下，最接近 `free_until` 的候选优先，且到期后自动切换（用注入的 `clock` 单测）
3. `fit` 策略下，长请求跳过窗口放不下的候选，与现有上下文预检结果一致
4. `session` 保持下，同一 Key 连续请求命中同一候选；不同 Key 互不影响
5. 策略切换后 `router_signature` 变化，触发候选重建（`model_router.py:59-74` 已有指纹机制）

### 3.6 风险与回滚

- 风险：策略与"免费优先"承诺冲突（如 `weight` 把付费模型排到免费前）。**缓解**：策略内部强制 billing_rank 为第一排序键；`weight` 只在同档内生效
- 回滚：策略字段有默认值，老 Key 自动走默认策略；去掉注入点即回到原实现

---

## 4. 改造点三：规则式分流（推荐，P1）

### 4.1 借鉴来源

magpie 的规则（文档第 102-114 行）：按 `tokens ≥ N`、带图片、要求推理、压缩上下文、意图、文件夹等条件，把某一轮对话交给指定模型。

### 4.2 本项目可落地的子集

| 规则 | 本项目可行性 | 价值 |
|---|---|---|
| `tokens ≥ N` → 走便宜/免费模型 | ✅ 已有 `estimate_required_tokens` | 长对话省钱，最实用 |
| 压缩上下文 → 走便宜模型 | ⭕ 需识别 `/compact` 类请求，本项目不感知 | 中 |
| 带图片 → 走支持图片的模型 | ✅ 已有 `image_prompt()` 与生图路由 | 中 |
| 意图 → 分类模型判断 | ⚠️ 需额外调模型，增加成本与延迟 | 低，暂不做 |
| 文件夹 / Agent 类型 | ❌ 服务端无工作目录信息 | 不做 |

### 4.3 建议

先只做 **token 阈值分流**：在 `_post_chat` 计算出 `required_tokens` 后，若超过阈值，强制把 `free-cheap` 策略的最高优先级候选排到前面（其实默认已经是免费优先，所以本条对默认策略无变化），主要价值是让用户可配置"长对话只用免费小模型，不用付费大模型"。

**注意**：这条与改造点二高度重叠，建议**合并进策略层**（作为 `fit` 策略的一部分），不单独建规则引擎。除非用户明确需要多规则组合，否则不引入 magpie 那套规则 DSL。

### 4.4 验收标准

- 阈值以下：走默认策略
- 阈值以上：只命中免费档候选，且用量明细标注"规则命中"
- 无候选满足时：按默认策略兜底，不报错

---

## 5. 改造点四：模型 ID 别名（⏸ 暂缓，2026-12-22 重估）

> **重估结论**：调用方不指定模型，别名失去主要用途。保留设计供以后启用。

### 5.1 借鉴来源

magpie 的 `magpie model id`（文档第 96 行）：把供应商的怪模型名（如 `grok-4.6@500k`）映射成统一 id，列出/路由/限流/统计都用统一 id。

### 5.2 本项目价值

24 家厂商模型名不统一（`glm-4-flash`、`deepseek-chat`、`Qwen/Qwen2.5-7B-Instruct`…），用户指定模型时体验差。别名可以：
- 对外暴露统一 id（如 `free-chat` → 当前最优免费模型）
- 与改造点一的"请求级模型指定"配合，让 Agent 用稳定 id

### 5.3 涉及文件

- `backend/src/ai_model_assistant/sql/schema.sql`：新增 `model_aliases` 表（user_id, alias, provider, model）
- `backend/src/ai_model_assistant/providers/registry.py`：候选构建后套用别名
- 前端：新增别名管理入口（可放在 `ProviderConfigPanel.vue`）

### 5.4 风险

别名会改变 `router_signature`，需确保切换别名时正确重建路由器；别名指向的模型被删除时要能检测并告警。

---

## 5.5 厂商对接方式审查（用户第 4 问，2026-12-22）

> 结论：**对接厂商的方式本身没有硬伤**——24 家统一走 OpenAI 兼容 `/chat/completions`、密钥加密存 MySQL、`base_url` 可自定义，这套是稳的，符合"调用方只对接 /v1"的定位。但按"调用方不区分聊天/生图、只管发 /v1"这个契约，有 **3 个真实缺口建议修**，以及 1 个可优化项。

### 5.5.1 缺口一：多模态消息被静默降级为纯文本（建议修，风险中）

**证据**：`server.py:586-591` 的 `normalize_messages` 把 `content` 数组里的 `image_url` 分段**直接丢弃**，只保留 `type == "text"` 的部分：

```python
if isinstance(content, list):
    parts: list[str] = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
    content = "\n".join(parts)
```

**影响**：调用方若按标准 OpenAI 格式传图片（视觉理解 / 图文混排），图片会被静默删掉，模型只收到文字，用户以为发了图实际没发。这是"只对接 /v1"契约下最容易被踩的坑。

**建议**：`normalize_messages` 保留 `image_url` 分段（原样透传给支持视觉的厂商），不支持视觉的厂商由上游报错后走现有冷却/切换机制，而不是在入口就删图。需同步处理 `image_prompt()` 对 list content 的读取（`image.py:55-56` 目前假定 `content` 是 str）。

### 5.5.2 缺口二：生图意图识别是纯正则，且只看最后一条消息（建议修，风险中）

**证据**：`image.py:41-56` 用一组正则匹配最后一条 user 消息来判定是否生图；`server.py:1354` 据此把请求分流到生图接口。

**影响**：调用方"不区分模式"意味着它把生图请求也当普通 `/v1` 消息发，全靠这个正则兜底。当前正则排除了"流程图/架构图/图片描述"等，但若调用方用英文、或描述里带"生成一张关于……的图片"变体，可能漏判（走聊天模型，返回文字而非图）或误判（把讨论图片的请求发去生图）。

**建议**：
- 扩充正则覆盖，并加一层"上游返回 `unsupported` 时自动按聊天重试"的兜底（当前是换下一个模型继续生图，最终全失败）。
- 更稳妥的做法：在网关层暴露一个显式信号（如 `model` 字段里带 `image` 关键字，或独立 `/v1/images/generations` 端点），但调用方契约说"不区分模式"，所以**优先保持单一 `/v1` 入口 + 改进正则**，不改调用方。

### 5.5.3 缺口三：请求参数透传不全（❌ 已确认不做，2026-12-22）

**证据**：`server.py:1333-1345` 只解析 `max_tokens` / `max_completion_tokens`；`openai_compat.py:77-78, 133-136` 转发时只带这两个 + `stream` / `stream_options`。`temperature`、`top_p`、`response_format`、`stop`、`tools`/`tool_calls` 等一律丢弃。`normalize_messages` 也只接受 `system/user/assistant` 三种 role（`:583`），`tool` role 会被拒。

**影响**：如果调用方只发纯文本对话 + 上面几种参数，问题不大；但**如果调用方是 Agent 类工具、会发 `tools` 做工具调用，当前网关完全不支持**——这与 magpie"工具调用都支持"的核心能力差距最大。

**结论**：已确认调用方只发文字、收文字 + 生图，不发 `tools`/`tool_calls`/采样参数。**保持现状，不做无谓扩展**。以下为以后若调用方变更时的备选方案：在 `normalize_messages` 允许 `tool` role + 保留 `tool_calls` 字段，并在 `complete_with_options` / `stream_with_options` 透传白名单参数。

### 5.5.4 可优化项：厂商默认模型名可能已过时（低风险，运维层面）

**证据**：`registry.py:306-545` 的 24 家默认模型名多为 2024–2025 年的版本（如 `glm-4-flash`、`gemini-2.0-flash`、`llama-3.3-70b-versatile`）。到 2026 年部分可能已下线或改名。

**建议**：默认模型名只影响"用户未填模型时的预设值"，用户可在后台改。建议定期用现有的 `fetch-models`（`server.py:1123`）核对默认值是否仍有效，不作为代码改造项。

### 5.5.5 厂商对接方式小结

| 项 | 现状 | 是否要改 |
|---|---|---|
| 统一 OpenAI 兼容 `/chat/completions` | 24 家全覆盖，稳定 | ❌ 不改 |
| 密钥加密存 MySQL + base_url 可自定义 | 符合多租户，安全 | ❌ 不改 |
| 免费→积分→付费排序 | 产品核心承诺 | ❌ 不改（决策 3） |
| 多模态 `image_url` 透传 | 入口静默删图 | ✅ 建议修（5.5.1） |
| 生图/聊天自动识别 | 纯正则，鲁棒性有限 | ✅ 建议修（5.5.2） |
| `tools` / 采样参数透传 | 未透传 | ❌ 不做（调用方只发文字，5.5.3） |
| 默认模型名时效 | 部分可能过时 | ⭕ 运维核对，非代码项 |

---

## 6. 不借鉴的部分（明确边界）

以下内容**本次不做**，理由已列在第 0 节，此处记录以便后续追溯：

1. **Agent 配置文件改写**（Claude Code / Codex / Gemini CLI 等）—— 用改造点一替代
2. **订阅 OAuth 登录 / 本机账号发现** —— 架构冲突
3. **Anthropic `/v1/messages`、Gemini 入口、协议转换** —— `docs/design-p0-gateway.md:17` 已划为 P1/P2，等真实需求
4. **桌面应用 / 托盘 / daemon / 多机同步** —— 部署形态不同
5. **方案保存 / 意图路由** —— 价值弱或成本高

---

## 7. 分阶段路线图与验收门槛（2026-12-22 重排）

| 阶段 | 内容 | 前置条件 | 验收门槛 |
|---|---|---|---|
| P0 | 厂商对接缺口：5.5.1 多模态图片透传 + 5.5.2 生图识别兜底 | 无 | 图片消息不再被静默删除 + 聊天/生图分流回归用例通过 |
| ❌ 不做 | 5.5.3 参数透传 / 工具调用 | — | 调用方只发文字，确认不做 |
| P1 | 改造点二（策略化，档位内 pace/fit/order，按 Key 会话保持） | P0 | 默认排序逐字节一致 + 档位内策略单测通过 |
| P2 | 改造点三（token 分流合并进策略） | P1 | 阈值上下路由用例通过 |
| ⏸ 暂缓 | 改造点一（指定模型）、改造点四（别名） | 真实调用方需求 | 另起方案 |
| ❌ 不做 | 协议转换 / 方案保存 / Agent 配置 / 订阅登录 | — | — |

---

## 8. 开放问题状态

已确认（2026-12-22）：
1. ✅ 调用方只对接 `/v1`、不指定模型、不要求 Anthropic 协议 → 改造点一暂缓，协议转换不做
2. ✅ 以 API Key 作为会话边界（各 Key 相互隔离）
3. ✅ 策略优先级保持"免费→积分→付费"，`pace` 不压过 `billing_type`，只档位内生效

4. ✅ 调用方是普通应用（发文字、收文字 + 生图），不发 `tools`/采样参数 → 5.5.3 参数透传/工具调用**不做**，接受与 magpie 工具调用能力的差距

仍待确认：
5. **文档落位**：本方案确认后，是否要更新 `README.md` 的"模型选择优先级"章节

---

## 9. 交付证据要求（实现阶段）

按项目规则，实现时必须提供：
- 变更文件清单 + 每处设计理由
- 测试命令与输出（`pytest`、`ruff`、最小复现 curl）
- 测试覆盖：Happy Path + 边界 + 兼容 + 失败路径
- 未覆盖范围、风险、回滚步骤
