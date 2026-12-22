# P0 网关升级设计：流式提交点 · 冷却状态机 · 上下文预检与路由可视化

> 状态：已实现（P0）
> 适用代码：`backend/src/ai_model_assistant/`（Python 标准库 HTTP 服务 + PyMySQL + MySQL 8）
> 目标：在不引入新运行时依赖（仍只用 Python 标准库 + PyMySQL + cryptography）的前提下补齐三项 P0 能力。

---

## 0. 范围

本轮做三件事：

1. **流式 SSE + 提交点（commit point）**：`POST /v1/chat/completions` 支持 `stream: true`；在回复有任何内容发给客户端之前可自动切换候选，提交之后不再切换。
2. **错误分类 + 冷却状态机**：区分可切换/不可切换错误，冷却（rest）持久化到 MySQL，冷却中的候选排到最后且只探测最早恢复的一个，尊重 `Retry-After`；每候选并发上限。
3. **上下文窗口预检 + 路由 Trace**：请求发出前按模型窗口跳过放不下的候选；`usage_logs` / `usage_attempts` 增加首 token 耗时、提交标记、冷却截止时间，前端在现有"尝试明细"里展示可读的切换原因。

**本轮不做（预留接口）**：路由组与策略枚举（order/rotate/usage/smart）、会话亲和、Anthropic `/v1/messages` 与 Responses 入口、每 Key 配额、规则式脱敏、成本核算。这些在 P1/P2 中继续。

**兼容性承诺**：

- 非流式请求的请求/响应 JSON 结构不变，仅修正错误分类与冷却行为（README 已描述冷却，实现补齐）。
- 现有表只加列（`ALTER TABLE ... ADD COLUMN` 幂等迁移），新增表用 `CREATE TABLE IF NOT EXISTS`（`db.init_db()` 每次启动都会执行 `schema.sql`，旧库自动建新表）。
- 现有测试注入点（`AppContext.router_factory`、`provider_factory`、`clock`、`monotonic`）保持可用；未挂载新运行时的 `ModelRouter` 行为与现在一致，老单测不破。

---

## 1. 现状差距（对应到具体代码）

| 位置 | 现状 | 影响 |
|---|---|---|
| `providers/openai_compat.py:86` | `payload = {..., "stream": False}` | 客户端传 `stream: true` 仍返回普通 JSON；OpenAI SDK 流式调用无法工作 |
| `server.py:1130 _post_chat` | 无 `stream` 分支，仅调用 `router.route()` / `route_image()` | 同上；无 SSE 写路径 |
| `model_router.py:152 _mark_failure` | 注释明确"不再设置冷却" | README 承诺的冷却（额度 30 分钟/限流 60 秒/其他 15 秒）实际不存在，失效厂商每次请求都会被优先重试 |
| `model_router.py:242-265` | 任意 `ProviderError` 都 `continue` 切下一家 | 400 请求错误、上下文超长也会打满 24 家，放大延迟并污染调用记录 |
| `providers/openai_compat.py:108` | 解析了 `retry_after`，路由层未使用 | 429 限流时无视上游 `Retry-After` |
| `providers/openai_compat.py:64` | 错误信息直接包含上游响应体前 300 字 | 可能把回显的请求内容/密钥写进 `attempts`、`error` 与响应 |
| `model_router.py:221` | 无模型上下文窗口信息 | 长 prompt 会先被打到 32k/8k 的免费模型上失败再切换 |
| `usage_logs` / `usage_attempts` | 只有总耗时、错误类型 | 无法看到首 token 延迟、哪个候选最终"提交"了内容、冷却到何时 |
| `server.py` / `providers` | 无并发上限 | 多用户共享免费额度时容易触发 RPM 限流 |

---

## 2. 模块划分（新增 5 个扁平模块 + 修改 7 处）

沿用项目"扁平模块 + `providers/` 子包"的风格，不新建 `routing/` 子包。

| 文件 | 变更 | 职责 |
|---|---|---|
| `error_policy.py` | **新增** | HTTP/异常 → 错误类别；是否可切换；冷却时长（含指数退避、`Retry-After`）；错误文本脱敏 |
| `candidate_health.py` | **新增** | 冷却/健康状态内存表 + MySQL 写穿；排序辅助（ready / probe / skip） |
| `lanes.py` | **新增** | 每 `(user_id, candidate_key)` 并发信号量 + 有界等待 |
| `context_window.py` | **新增** | 模型窗口目录（内置 + `model_catalog` 表缓存）、token 估算、是否放得下 |
| `stream_relay.py` | **新增** | SSE 输出：header 提交、心跳注释、chunk 重写、提交点状态、错误事件、`[DONE]` |
| `providers/base.py` | 修改 | `Provider.stream_with_options()` 默认抛"不支持流式"；`RequestRejectedError` 或复用 `ProviderError` 标记 |
| `providers/openai_compat.py` | 修改 | 新增 `stream_with_options()`；分类改调 `error_policy.classify_http_error`（保留旧名导出） |
| `model_router.py` | 修改 | 共享候选计划；`route()` 使用冷却/并发/上下文预检/新分类；新增 `route_stream()`；`attach_runtime()` |
| `server.py` | 修改 | `AppContext` 持有 `health` / `lanes` / `catalog`；`get_router` 挂载运行时；`_post_chat` 分流 `stream`；SSE 写函数；错误码映射 |
| `usage.py` | 修改 | 新字段写入与读取：`stream`、`first_token_ms`、`committed`、`rest_until`；`_normalize_attempt_item` 保留新字段 |
| `sql/schema.sql` + `db.py` | 修改 | 新表 `candidate_health`、`model_catalog`；`usage_logs` / `usage_attempts` 加列 + 幂等迁移函数 |
| `frontend/src/components/StatsPanel.vue`、`ProvidersPanel.vue` | 修改 | 尝试明细显示跳过原因/冷却截止/首 token/已提交；模型渠道显示"冷却中" |
| `deploy/nginx.docker.conf`、`deploy/nginx.conf.example`、`README.md` | 修改 | SSE 关闭代理缓冲；补充流式与冷却说明 |

---

## 3. 流式 SSE 与提交点

### 3.1 接口形态

`POST /v1/chat/completions` 增加识别：

```python
stream = data.get("stream") is True            # 非 bool 视为 False，不报错（与 OpenAI 宽松度一致）
client_wants_usage = bool(
    isinstance(data.get("stream_options"), dict)
    and data["stream_options"].get("include_usage") is True
)
```

- `stream` 为假：走现有 `route()`，行为不变。
- 生图意图（`image_prompt(messages)` 为真）：进入 `route_image()`。模型是否具备生图能力完全由厂商在调用时决定，不再依赖 `image:` 前缀：按路由顺序对所有已配置模型调用 `/images/generations`，某个模型生成失败（不支持生图 / 内容被拒 / 网络、额度、服务异常等）一律切换到下一个模型，全部失败才返回 503 `all_models_exhausted`。
- `stream` 为真且为生图意图：沿用现有非流式 JSON 返回（图片不走流式，文档注明）。
- `stream` 为真：走 `router.route_stream(...)`，响应 `Content-Type: text/event-stream; charset=utf-8`。

SSE 响应头（由 `StreamRelay` 在 header 提交时写出）：

```
HTTP/1.1 200 OK
Content-Type: text/event-stream; charset=utf-8
Cache-Control: no-cache, no-transform
Connection: close
X-Accel-Buffering: no
Access-Control-Allow-Origin: *
```

> 现有 `BaseHTTPRequestHandler` 默认 `protocol_version = "HTTP/1.0"`，响应结束连接即关闭，不需要 chunked；加上 `Connection: close` 是为将来切 HTTP/1.1 留余量。Nginx 反代需设置 `proxy_buffering off; proxy_cache off;`，否则事件会被缓冲到流结束才吐出。

### 3.2 Provider 流式接口

`providers/base.py`：

```python
class Provider(ABC):
    ...
    def stream_with_options(self, messages, options: dict):
        """产出 OpenAI chat.completion.chunk 形状的 dict；默认不支持。"""
        raise ProviderError("该渠道暂不支持流式调用", kind="unsupported")
```

约定：**Provider 层只负责"把上游 SSE 解成 OpenAI chunk dict"**，不做重试/切换/重写。因为出站全是 OpenAI 兼容协议（`registry.py` 24 家），直接沿用 OpenAI chunk 结构，供应商私有字段（如 `reasoning_content`）原样保留，避免自建一套归一化模型。

`providers/openai_compat.py`：

```python
def stream_with_options(self, messages, options):
    payload = {"model": self.model, "messages": messages, "stream": True,
               "stream_options": {"include_usage": True}}
    payload.update({k: options[k] for k in ("max_tokens", "max_completion_tokens") if k in options})
    request = urllib.request.Request(url, data=..., headers=headers, method="POST")
    try:
        response = urllib.request.urlopen(request, timeout=self.timeout)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        policy = classify_http_error(exc.code, raw, retry_after=parse_retry_after(exc.headers.get("Retry-After")))
        raise ProviderError(policy.message, status=exc.code, kind=policy.kind) from exc
    except urllib.error.URLError as exc:
        raise ProviderError(f"无法连接模型接口：{exc.reason}", kind="network") from exc
    except TimeoutError as exc:
        raise ProviderError("请求模型接口超时", kind="timeout") from exc
    with response:
        yield from _iter_openai_sse(response)
```

`_iter_openai_sse(response)` 要点：

- 逐行读取（HTTPResponse 可迭代），按 SSE 规范：空行分隔事件；`:` 开头为注释（上游 keep-alive，忽略）；`data:` 允许多行，用 `\n` 拼接；遇到 `data: [DONE]` 结束。
- 每个 data JSON 解析失败：若此前没产出过任何有效 chunk → `ProviderError(kind="bad_response")`；已产出过 → `ProviderError(kind="stream_interrupted")`。
- 上游以 `event: error` 或 `data: {"error": {...}}` 形式报错：抽出 message/status 后按错误文本走 `classify_text_error()`（quota/auth 等关键词），抛 `ProviderError`。
- 读超时（`TimeoutError` / `socket.timeout`）统一转 `ProviderError(kind="timeout", ...)`（urllib 的 timeout 作用于每次 socket 读，正好充当"空闲读超时"）。
- `stream_options` 兼容：若上游用 400 且响应体提到 `stream_options`，本模块内部**最多一次**去掉该字段重发并记住（实例属性 `_stream_options_ok = False`），不进入路由切换；仍失败才抛错。

### 3.3 提交点（hold / commit）状态机

`stream_relay.py`：

```
状态：INIT ──(首个心跳或提交)──> HEADERS_SENT ──(首个有意义 chunk)──> COMMITTED ──> DONE
        │                              │
        └── 全部候选在提交前失败 ──> 返回 False，由 server 发送普通 JSON 错误（503/400）
                                       └── 全部候选在提交前失败 ──> 写 SSE error 对象 + [DONE]
```

关键定义：

- **header 提交**：第一次需要给客户端写字节时发 200 + SSE 头（心跳或首个内容）。
- **内容提交（commit point）**：某候选的第一个"有意义" chunk 被转发给客户端的瞬间。此前失败可无感切换；此后失败不再切换。
- **有意义 chunk**（`meaningful_delta(chunk)`）：`choices[].delta` 中任一非空 `content` / `reasoning_content` / `reasoning` / `tool_calls` / `function_call`，或 `choices[].finish_reason` 非空；或 `usage` 存在且无 choices（纯 usage 尾块）。**仅 `{"role":"assistant"}` 或空 delta 不算**（几乎所有 OpenAI 兼容上游首块都是这个）。
- **hold 期间缓存**：提交前收到的无意义 chunk（role 块）先缓存在内存；提交时先冲刷这些 chunk，再发触发提交的 chunk。切换候选时丢弃缓存，绝不把旧候选的 chunk 漏给客户端。

心跳：

- 从**第一个候选开始尝试**时起算；超过 `AI_STREAM_HOLD_HEARTBEAT_SECONDS`（默认 3s）仍无内容提交，则由后台 daemon 线程写 `: keep-alive\n\n`（先确保 header 已发），之后每 `AI_STREAM_KEEPALIVE_SECONDS`（默认 5s）一次。
- 心跳与内容写入共用同一把 `threading.Lock`，状态为 `COMMITTED`/`DONE` 后心跳线程立即退出并被 `join(timeout=0.1)` 回收。
- 心跳不代表任何候选，切换候选后继续复用同一连接与 header。

chunk 重写（每个转发 chunk 的顶层字段）：

- `id`：整个响应固定一个 `chatcmpl-<uuid4hex>`（提交时生成）；不沿用上游 id，避免切换候选后 id 变化。
- `object`：`"chat.completion.chunk"`。
- `created`：固定 `int(time.time())`。
- `model`：命中候选的 `candidate.model`（与非流式响应使用的 `result.model` 对齐）。
- `provider`：额外加 `candidate.provider`（与非流式响应里的 `provider` 字段对称，OpenAI SDK 会忽略未知字段）。
- 其余字段（`choices`、`usage`、`system_fingerprint`、供应商私有字段）**原样保留**。
- `usage` 尾块：上游因为我们要了 `include_usage` 会发；仅当客户端 `stream_options.include_usage=true` 时转发，否则丢弃（只用于记账）。
- 流正常结束时由 Relay 保证最后发 `data: [DONE]\n\n`（上游已发则不重复）。

### 3.4 写入客户端与异常

`StreamRelay` 不直接依赖 `BaseHTTPRequestHandler`，由 `server.py` 注入三个可调用对象，便于单测：

```python
class StreamRelay:
    def __init__(self, *, send_headers, write, close, clock=time.time,
                 hold_after=3.0, keepalive_every=5.0, emit_usage_to_client=False):
        ...
    @property
    def headers_sent(self) -> bool: ...
    @property
    def committed(self) -> bool: ...
    def commit(self, candidate) -> None: ...        # 生成响应 id、发 header（如需）、冲缓存、停心跳
    def send(self, chunk: dict) -> None: ...        # 重写并写 data: {...}\n\n
    def send_usage(self, usage_chunk: dict) -> None: ...  # 按 emit_usage_to_client 决定是否转发
    def fail(self, status: int, message: str, code: str) -> None: ...  # data: {"error": {...}} + [DONE]
    def finish(self) -> None: ...                   # data: [DONE]\n\n + 清理心跳
    def client_alive(self) -> bool: ...
```

- 客户端断开：写 `wfile` 抛 `BrokenPipeError` / `ConnectionResetError`，Relay 记录标志，路由层关闭上游 response 迭代并停止。记为 `status="failed", error="客户端断开连接", error_kind="client_disconnect"`；**不冷却该候选**，不视为厂商失败（如果已经提交，也不清除 preferred）。
- 提交后上游中断：`relay.fail(502, "上游流式响应中断", "stream_interrupted")` 写错误事件 + `[DONE]`，然后正常 `finish()` 收尾；该候选按 `stream_interrupted` 进入短冷却。
- 提交后但客户端没要 usage 时，日志用量为 0（上游 usage 缺失同理）；可选后续用字符数估算并另加 `usage_estimated` 字段，本轮不做。

### 3.5 ModelRouter.route_stream()

与 `route()` 共用同一份"候选计划"（见 §4.4）。核心循环（伪代码）：

```python
def route_stream(self, messages, *, options=None, relay, hooks...):
    attempts, now = [], self._clock()
    caller_deadline = now + self.request_timeout      # 整体兜底超时
    for step in self._plan(messages, options, now):
        if step.skip:
            attempts.append(step.skip); fire on_attempt_skip; continue
        cand, cache_hit = step.candidate, step.cache_hit
        handle = fire on_attempt_start(cand, cache_hit)
        started = self._monotonic()
        chunks_iter = None
        try:
            provider = self._factory(cand)
            chunks_iter = provider.stream_with_options(messages, options or {})
            held, committed_here, first_token_ms, usage, finish_reason = [], False, 0, None, ""
            for raw in chunks_iter:
                if not committed_here:
                    if not meaningful_delta(raw):
                        held.append(raw); continue
                    first_token_ms = ms_since(started)
                    relay.commit(cand)               # 发 header、冲 held、生成 id
                    for h in held: relay.send(h)
                    committed_here = True
                # 后续 chunk：usage 只记账/按需转发，其余直接转发
                usage = extract_usage(raw) or usage
                finish_reason = raw_finish_reason(raw) or finish_reason
                if is_usage_only(raw):
                    relay.send_usage(raw)
                else:
                    relay.send(raw)
                if monotonic() > caller_deadline:     # 提交后也不无限拖
                    raise ProviderError("流式响应超过总超时", kind="timeout")
            if not committed_here:
                raise ProviderError("上游流在产生任何内容前结束", kind="bad_response")
        except ClientDisconnected:
            close(chunks_iter); mark health untouched; return streaming_failed("client_disconnect", ...)
        except ProviderError as exc:
            policy = classify_exception(exc)
            if committed_here:
                # 已提交：不切换
                self._record_failure(cand, policy, exc)
                if relay.client_alive: relay.fail(...)
                return streaming_failed(exc.kind, ..., committed=cand, attempts=...)
            # 未提交：尝试下一个候选
            self._record_failure(cand, policy, exc) unless request-specific
            attempts.append(attempt(error...)); fire on_attempt_finish; continue
        # 成功完成
        self._record_success(cand); self._preferred_key = cand.key
        try: relay.finish()
        except ClientDisconnected: return streaming_failed("client_disconnect", ...)
        attempts.append(attempt(success, first_token_ms=..., committed=True, tokens...))
        return RouteResult(..., committed_key=cand.key, streamed=True, first_token_ms=...)
    # 全部候选未提交：
    if relay.headers_sent:
        relay.fail(503, "所有已接入的模型当前均不可用", "all_models_exhausted"); relay.finish()
        raise AllModelsExhaustedError(..., headers_sent=True)
    raise AllModelsExhaustedError(...)   # server 走现有 JSON 503
```

细则：

- **总超时**：保留 `request_timeout` 作为连接/首次响应超时；流式另加 `AI_STREAM_TOTAL_TIMEOUT_SECONDS`（默认 600s）防止长流挂死线程，仅作为极端兜底，不按"厂商失败"做长时间冷却（短冷却 15s 即可）。
- 提交后失败仍清 `preferred_key`（与现有"失败即清缓存"一致），下一次会先尝试其他候选。
- `RouteResult` 增加字段 `streamed: bool = False`、`first_token_ms: int = 0`（默认值保证老调用兼容）；流式时 `content=""`，`model` 用候选模型名（不累积全文，避免占内存）。
- `relay.commit` 内的 `BrokenPipeError` 同样按 `client_disconnect` 处理，且**不**记候选失败。

---

## 4. 错误分类与冷却状态机

### 4.1 `error_policy.py`：分类表

```python
@dataclass(frozen=True)
class ErrorPolicy:
    kind: str
    failover: bool              # 是否允许换下一个候选
    rest_base: int | None       # 冷却基准秒数；None 表示不冷却
    rest_cap: int | None
    client_http_status: int     # 只有不可切换错误才会直达客户端
    message: str                # 已脱敏、可对外展示的信息

QUOTA_KEYWORDS = ("quota", "insufficient", "balance", "billing", "exceeded your current",
                  "free tier", "余额", "额度", "欠费", "配额", "免费额度", "已用完", "已耗尽", ...)
CONTEXT_KEYWORDS = ("context length", "context_length", "maximum context", "too many tokens",
                    "prompt is too long", "input length", "tokens exceed", "超过最大长度",
                    "上下文", "令牌数", "最大长度", "input too long")
AUTH_KEYWORDS = ("invalid api key", "incorrect api key", "unauthorized", "authentication",
                 "api key not valid", "密钥无效", "无效的令牌", "未授权")
```

分类优先级（先特例后通例）：

| kind | 触发条件 | failover | 冷却基准 / 上限 | 说明 |
|---|---|---|---|---|
| `context_overflow` | 400/413/422 且 body 含 `CONTEXT_KEYWORDS` | 是（仅跳"已知窗口更大或未知"的候选） | 不冷却 | 请求本身对当前模型过大，换大窗口模型可能成功 |
| `invalid_request` | 400 / 422 / 413（非上面） | **否** | 不冷却 | 请求参数错，换谁都一样；直接回 400 |
| `content_filter` | 451 或 400 且含内容审核关键词 | **否** | 不冷却 | 回 400/451，不透传厂商细节 |
| `quota` | 402；或 400/403/429/5xx 且 body 含 `QUOTA_KEYWORDS` | 是 | 1800s / 86400s | 余额/额度耗尽，长冷却 |
| `auth` | 401/403（非 quota） | 是 | 1800s / 86400s | Key 无效，长冷却 |
| `rate_limit` | 429（非 quota） | 是 | 60s / 3600s；有 `Retry-After` 时用 `Retry-After`（上限 86400s） | 尊重上游限流 |
| `server` | 5xx（非 quota） | 是 | 15s / 300s | 上游故障 |
| `timeout` | urllib/socket 超时、总超时 | 是 | 15s / 300s | |
| `network` | `URLError`、`OSError`、连接重置 | 是 | 15s / 300s | |
| `bad_response` | 200 但 JSON/SSE 无法解析、空流、无 choices | 是 | 15s / 300s | 典型 "免费网关返回了 HTML 错误页" |
| `stream_interrupted` | 提交后上游流中断/读超时 | **否（已提交，不切换）** | 15s / 300s | 仍给该候选记冷却 |
| `busy` | 并发通道未在等待时间内拿到 | 是（仅跳过，不算失败） | 不冷却 | 见 §4.4 lanes |
| `unsupported` | 上游不支持此调用方式（如不支持流式、生图接口返回图片 URL 不可用） | 是（仅跳过） | 不冷却 | 生图路由会将其升级为 `image_unsupported` |
| `image_unsupported` | 生图接口 400/404/405/415/422/501（非内容审核）、错误体、无可用图片 URL | 是（生图路由始终切换下一个模型） | 3600s / 86400s | 使用独立健康键 `provider:model\|image`，不影响该模型继续用于聊天 |
| `unknown` | 其他 | 是 | 15s / 300s | |

其他规则：

- `retry_after` 解析同时支持秒数（可为小数）与 HTTP-date；解析失败回退默认。
- **指数退避**：实际冷却 `= min(rest_cap, rest_base * 2 ** min(failure_streak, 4))`，`failure_streak` 为连续进入冷却的次数，`record_success` 时清零；连续被 429 时 60s → 120s → 240s …（有 `Retry-After` 时优先 `Retry-After`，不退避）。
- **错误文本脱敏**：`sanitize_error_text(text, limit=300)`：截断；把 `sk-*`、`Bearer *`、`Bearer` 后面的 token、`key=*`、`token=*`、`password=*` 之类替换为 `***`；去掉控制字符；换行压成空格。所有写入 `attempts` / `usage_logs.error` / 返回给客户端的 message 都先过它。**不**保存/不回显上游响应体原文（现有 `classify_http_error` 拼进 message 的 `body[:300]` 改为脱敏后的短摘要）。
- `classify_http_error` 保留为兼容导出（`providers/openai_compat.py` 改为 `from ..error_policy import classify_http_error, parse_retry_after`；`(kind, message)` 旧返回变为 `ErrorPolicy`，全仓库仅 `openai_compat.py` 与测试使用，一并更新）。
- 分类函数是纯函数（无 IO、无全局状态），便于表驱动单测。

### 4.2 `candidate_health.py`：冷却状态存储

```python
@dataclass
class HealthState:
    rest_until: float | None = None
    rest_reason: str = ""
    failure_streak: int = 0
    last_error_kind: str = ""
    last_error: str = ""
    last_attempt_at: float | None = None
    last_success_at: float | None = None
    fail_count: int = 0

class HealthStore:
    def __init__(self, db_config: DatabaseConfig, *, clock=time.time):
        self._db_config = db_config
        self._clock = clock
        self._lock = threading.RLock()
        self._states: dict[tuple[int, str], HealthState] = {}

    def load(self, conn, user_id: int) -> None: ...        # 读 DB 合并进内存；失败静默保留内存值
    def describe(self, user_id: int, key: str) -> HealthState: ...
    def rest_until(self, user_id: int, key: str) -> float | None: ...
    def record_failure(self, conn, *, user_id, key, policy: ErrorPolicy, error: str) -> float | None: ...
    def record_success(self, conn, *, user_id, key) -> None: ...
    def forget_user(self, user_id: int) -> None: ...
```

行为：

- **内存为准，DB 写穿**：`record_*` 先改内存（即使 DB 不可用，本次进程内冷却/恢复也生效），再按 `router_state.py` 同样的"失败换新连接重试 2 次"模式写 MySQL；写失败只 `traceback` 不抛，绝不阻断模型响应。
- `load()` 在 `AppContext.get_router()` 里与 `provider_configs.load_candidates` 一起调用（仅当 `HealthStore` 还没有该用户的内存状态，或显式刷新时；每次请求都读 DB 太重）。进程重启后第一次请求靠 `load()` 恢复冷却。
- `record_failure`：
  - `policy.rest_base is None` 或 `not policy.failover`（如 `invalid_request`）且不是 `stream_interrupted`：只更新 `last_error*`、`fail_count`，**不**设 `rest_until`。
  - 否则 `streak += 1`；`rest_until = now + min(cap, base * 2**min(streak-1, 4))`（`rate_limit` 且带 `Retry-After` 时改用 `now + min(retry_after, 86400)`）；写回。
  - 返回 `rest_until` 便于 attempt 记录与 Trace 展示。
- `record_success`：清空 `rest_until/rest_reason/failure_streak/fail_count/last_error*`，更新 `last_success_at`；写回 DB（`ON DUPLICATE KEY UPDATE`）。
- `free_expired` 不写入 health（由 `candidate.free_until` 每次实时判断即可）。

### 4.3 路由顺序（ready → probe）

`ModelRouter` 的候选顺序（`route()` 与 `route_stream()` 共用）：

1. **免费期检查**（最先，永久性）：`free_until` 已过 → `skipped/free_expired`（不调用、不冷却）。
2. **成功缓存优先**：`preferred_key` 命中的候选排到最前（现有 `_ordered_candidates` 保留）。但其若在冷却中，同样按下面规则处理（不会被特殊放行）。
3. **ready 候选**：`rest_until is None or rest_until <= now`，保持 billing_rank + priority 原顺序。
4. **probe 候选**：所有 ready 候选都排完后，**至多选一个**休息中的候选：`rest_until` 最早结束的（并列取原顺序靠前者），作为"探测"尝试一次。这样即使全部候选都在冷却，仍有一次低成本探测机会；成功后 `record_success` 自动解除冷却；失败则 `streak` 增长、休息更久。
5. 其余仍在冷却的候选：不发起调用，记 `skipped/cooldown`，attempt 里带 `rest_until`。

attempt 中的冷却展示：`error_kind="cooldown"`，`error=f"冷却中，至 {本地可读时间} 恢复（原因：{rest_reason}）"`，`rest_until=<epoch>`。

### 4.4 并发通道 `lanes.py`

```python
class LanePool:
    def __init__(self, max_concurrency: int = 3, wait_seconds: float = 5.0):
        self._semaphores: dict[tuple[int, str], threading.BoundedSemaphore] = {}
        self._lock = threading.Lock()

    @contextmanager
    def acquire(self, user_id: int, key: str) -> Iterator[bool]:
        """yield True 表示拿到名额；yield False 表示等待超时（调用方应跳过该候选）。"""
```

- 每 `(user_id, candidate_key)` 一个信号量；`AI_CANDIDATE_MAX_CONCURRENCY`（默认 3）与 `AI_CANDIDATE_QUEUE_SECONDS`（默认 5s）可配。
- `acquire` 超时 → 该候选本轮跳过，attempt 记 `skipped/busy`（不冷却、不调用）；流式在提交前同样适用，**提交后不再释放重取**（名额在整个流期间持有，`finally` 释放）。
- 只在本进程生效；多进程/多实例部署需改用 DB/Redis 租约（文档注明限制，接口不变）。
- 释放放在 `route` / `route_stream` 每次尝试的 `finally`，包含异常与客户端断开路径。

### 4.5 非流式 `route()` 的行为修正

- 捕获 `ProviderError` 后：`policy = classify(exc)`；`rest_until = health.record_failure(...)`（`policy.failover` 或 `stream` 场景外均安全）；attempt 增加 `rest_until`；`if policy.failover: continue`；否则 `raise RequestRejectedError(policy)`。
- `RequestRejectedError`（放 `error_policy.py` 或 `model_router.py`）：携带 `policy`、`attempts`、`failover_count`。`server._post_chat` 捕获它 → 记录 `log_call(status="failed", ...)` → `_send_openai_error(policy.client_http_status, policy.message, "invalid_request_error", policy.kind, attempts=...)`（如 `context_length_exceeded`）。
- 上下文超长：`policy.kind == "context_overflow"` 且仍有后续候选 → 不冷却、继续；如果循环结束全部失败且**没有**任何候选成功，且所有失败均为 `context_overflow`/被跳过 → 抛 `RequestRejectedError`（400）。实现上：循环中记录 `saw_overflow`；结束时若 `saw_overflow` 且没有"实质失败"（网络/冷却/额度等）则按 400 返回，否则维持 503 `all_models_exhausted`。
- 图片路由 `route_image()`：模型是否支持生图由厂商决定，不再区分 chat / image 两类候选（旧配置的 `image:` 前缀仅做兼容剥离）。按路由计划（免费期 → 生图冷却 → 独立生图成功缓存优先）逐个模型调用生图接口，任何失败都切换到下一个模型；无生图冷却的候选继续尝试，`image_unsupported` 冷却中的候选不再探测。
- 聊天与生图成功缓存分开持久化到 `router_state.preferred_key` / `router_state.image_preferred_key`：读取、写入、清除均按列独立操作，跨进程/重启各自恢复；生图缓存模型不可用时清除生图缓存并在本次请求内切换其他模型，不影响聊天缓存，反之亦然。

---

## 5. 上下文窗口预检

### 5.1 模型元数据 `context_window.py`

```python
@dataclass(frozen=True)
class ModelMeta:
    context_window: int | None = None
    max_output_tokens: int | None = None
    source: str = "builtin"
```

- 内置表 `BUILTIN_META: dict[tuple[str, str], ModelMeta]`：覆盖 `registry.py` 中 24 家厂商的默认模型（`provider`, `model` 精确匹配）。数值以厂商文档为准填写；**填不准的模型宁可不填**（`None` 表示未知，预检放行）。
- 名称回退：精确键未命中时，用模型名最后一段（去掉 `org/` 前缀、小写）匹配一张"仅按模型名"的内置表，覆盖用户填写变体（如 `Qwen/Qwen2.5-7B-Instruct` 与 `qwen2.5-7b-instruct`）。
- 运行期可被 `model_catalog` 表覆盖（见 §6.2）：`ModelCatalog.load(conn)` 读全表到内存（TTL `AI_CATALOG_REFRESH_SECONDS` 默认 86400，过期后下次查询尝试刷新；失败保留旧值）。`provider` 列的 `*` 表示按模型名通配。
- API：`ModelCatalog.meta(provider, model) -> ModelMeta | None`。

### 5.2 Token 估算（纯 Python，无 tokenizer 依赖）

```python
def estimate_text_tokens(text: str) -> int:
    # 逐字符：CJK 统一表意文字/假名/韩文/全角符号 记 1.0 token；其余记 1/3.5 token；向上取整
def estimate_messages_tokens(messages: list[dict]) -> int:
    # 每条消息 +4（角色/分隔开销）；整个请求 +3（回复引导）
    # content 为 list 时：text 部分按上面算；image_url 部分每个记 1000 tokens（粗略常量，可配置）
    # 其他非文本 part（如 input_audio）记 1000 tokens
def fit_window(messages, options, meta: ModelMeta | None) -> Literal["ok", "unknown", "overflow"]:
    if meta is None or not meta.context_window:
        return "unknown"
    estimate = estimate_messages_tokens(messages)
    reserve = options.get("max_tokens") or options.get("max_completion_tokens") or 1024
    reserve = min(reserve, max(256, meta.context_window // 4))     # 预留输出不超过窗口 1/4
    needed = int(estimate * AI_CONTEXT_SAFETY_FACTOR) + reserve    # 默认 1.15
    return "overflow" if needed > meta.context_window else "ok"
```

- 估算偏保守：误判 overflow 只会跳过某候选（其他候选仍可服务，或返回 400 提示），误判 ok 时上游 400 会被 `context_overflow` 分类兜住，不会冷却厂商。
- 常量集中在 `context_window.py` 顶部，注明"启发式，可按实际模型校准"。

### 5.3 路由集成

- 计划阶段对每个候选：`free_expired` → `cooldown` → `fit_window`；`overflow` 记 `skipped/context_overflow`（`error=f"请求估算约 {needed} tokens，超过该模型窗口 {window}"`），不冷却、不调用。
- 未知窗口（`unknown`）：放行，照常调用。
- 生图路由不做上下文窗口预检（`check_context=False`）。
- 终止判定：若最终无候选成功，且存在 `saw_overflow` 且不存在非 overflow 的实质失败（`error` 状态的网络/额度/服务错误或冷却跳过）→ 返回 400 `context_length_exceeded`（`RequestRejectedError`）；否则返回现有 503 `all_models_exhausted`。
- `GET /api/providers`（`router.snapshot()`）：模型条目增加 `context_window`（可空），`ProvidersPanel.vue` 展示为 "32k" / "未知"。

---

## 6. 表结构变更

### 6.1 `candidate_health`（新表）

```sql
CREATE TABLE IF NOT EXISTS candidate_health (
    user_id BIGINT UNSIGNED NOT NULL COMMENT '所属用户ID',
    candidate_key VARCHAR(200) NOT NULL COMMENT '候选键（provider:model，与 ModelCandidate.key 一致）',
    provider VARCHAR(32) NOT NULL DEFAULT '' COMMENT '厂商标识',
    model VARCHAR(128) NOT NULL DEFAULT '' COMMENT '模型名称',
    rest_until DATETIME NULL DEFAULT NULL COMMENT '冷却截止时间（UTC；NULL 表示未冷却）',
    rest_reason VARCHAR(32) NOT NULL DEFAULT '' COMMENT '冷却原因（quota/auth/rate_limit/server/timeout/network/bad_response/stream_interrupted）',
    failure_streak INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '连续进入冷却次数（指数退避用，成功后清零）',
    fail_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '累计失败次数（成功后清零）',
    last_error_kind VARCHAR(32) NOT NULL DEFAULT '' COMMENT '最近一次失败类型',
    last_error VARCHAR(500) NOT NULL DEFAULT '' COMMENT '最近一次失败信息（已脱敏截断）',
    last_attempt_at DATETIME NULL DEFAULT NULL COMMENT '最近一次尝试时间（UTC）',
    last_success_at DATETIME NULL DEFAULT NULL COMMENT '最近一次成功时间（UTC）',
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最后更新时间（UTC）',
    PRIMARY KEY (user_id, candidate_key),
    KEY idx_candidate_health_rest_until (user_id, rest_until),
    CONSTRAINT fk_candidate_health_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='候选冷却与健康状态表（冷却中的模型排在最后，跨进程/重启生效）';
```

### 6.2 `model_catalog`（新表）

```sql
CREATE TABLE IF NOT EXISTS model_catalog (
    provider VARCHAR(32) NOT NULL COMMENT '厂商标识（* 表示按模型名通配）',
    model VARCHAR(128) NOT NULL COMMENT '模型名称',
    context_window INT UNSIGNED NULL DEFAULT NULL COMMENT '上下文窗口（token）',
    max_output_tokens INT UNSIGNED NULL DEFAULT NULL COMMENT '最大输出 token',
    input_price_per_mtok DECIMAL(12,6) NULL DEFAULT NULL COMMENT '输入列表价（美元/百万 token；P1 成本核算预留）',
    output_price_per_mtok DECIMAL(12,6) NULL DEFAULT NULL COMMENT '输出列表价（美元/百万 token；P1 预留）',
    source VARCHAR(24) NOT NULL DEFAULT 'manual' COMMENT '数据来源：builtin/models.dev/manual',
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最后更新时间（UTC）',
    PRIMARY KEY (provider, model)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='模型元数据目录（上下文窗口/价格；全局共享，仅由维护脚本或管理员写入）';
```

- 全局表，不按用户隔离；普通用户接口不提供写入口（防止污染其他租户的路由）。
- 后续可用脚本从 models.dev 快照 upsert（`source='models.dev'`）；本轮只需表 + 读取 + 手工 SQL 可写。

### 6.3 `usage_logs` 加列

```sql
ALTER TABLE usage_logs
    ADD COLUMN stream TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否流式请求：1是 0否' AFTER failover_count,
    ADD COLUMN first_token_ms INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '首 token 延迟（毫秒；仅流式且产生内容时大于 0）' AFTER duration_ms;
```

（实际以 `SHOW COLUMNS ... LIKE` 判断缺哪个加哪个，见 §6.5。）

### 6.4 `usage_attempts` 加列

```sql
ALTER TABLE usage_attempts
    ADD COLUMN first_token_ms INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '该候选首 token 延迟（毫秒；仅流式）' AFTER duration_ms,
    ADD COLUMN committed TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否为最终对外提交内容的候选（流式提交后不再切换）' AFTER first_token_ms,
    ADD COLUMN rest_until DATETIME NULL DEFAULT NULL COMMENT '本次失败后该候选的冷却截止时间（UTC；无冷却为 NULL）' AFTER committed;
```

`error_kind` 现有 `VARCHAR(32)` 足够容纳新增值：`cooldown`、`context_overflow`、`busy`、`client_disconnect`、`invalid_request`、`content_filter`、`unsupported`、`stream_interrupted`。

### 6.5 `db.py` 幂等迁移

```python
def _ensure_column(cursor, table: str, column: str, ddl: str) -> None:
    cursor.execute(f"SHOW COLUMNS FROM `{table}` LIKE %s", (column,))
    if cursor.fetchone() is None:
        cursor.execute(ddl)

def _migrate_p0_columns(cursor) -> None:
    _ensure_column(cursor, "usage_logs", "stream",
        "ALTER TABLE usage_logs ADD COLUMN stream TINYINT(1) NOT NULL DEFAULT 0 "
        "COMMENT '是否流式请求：1是 0否' AFTER failover_count")
    _ensure_column(cursor, "usage_logs", "first_token_ms",
        "ALTER TABLE usage_logs ADD COLUMN first_token_ms INT UNSIGNED NOT NULL DEFAULT 0 "
        "COMMENT '首 token 延迟（毫秒；仅流式且产生内容时大于 0）' AFTER duration_ms")
    _ensure_column(cursor, "usage_attempts", "first_token_ms", ...)
    _ensure_column(cursor, "usage_attempts", "committed", ...)
    _ensure_column(cursor, "usage_attempts", "rest_until", ...)
```

- `init_db()` 在 `_migrate_provider_billing_type(cursor)` 之后调用 `_migrate_p0_columns(cursor)`；新表由 `schema.sql` 的 `CREATE TABLE IF NOT EXISTS` 自动创建。
- `schema.sql` 顶部同步补齐新列（新库一次建全，迁移函数只服务旧库）。

---

## 7. `usage.py` 与服务接口改动

### 7.1 `usage.py`

- `start_request(conn, *, user_id, api_key_id, stream: bool = False) -> int`：INSERT 时写入 `stream`。
- `finish_request(conn, log_id, *, ..., stream: bool | None = None, first_token_ms: int = 0)`：更新 `first_token_ms`（`stream` 若传则一并更新，便于兼容 pending 记录）。
- `log_request(conn, *, ..., stream: bool = False, first_token_ms: int = 0)`：新增两个可选参数（`attempts` JSON 里已携带新 attempt 字段，无需改 JSON 结构）。
- `start_attempt` 不变；`finish_attempt` / `log_attempt_event` 增加可选 `first_token_ms=0, committed=False, rest_until: float | None = None`，SQL 写入对应列（`rest_until` 用 `db.epoch_to_db` 转 UTC naive datetime）。
- `_format_attempt_row` / `_normalize_attempt_item` 返回并保留：`first_token_ms`（int）、`committed`（bool，MySQL TINYINT → bool）、`rest_until`（epoch float 或 None）。`analyze_attempts` 的 `by_attempt` 统计不变（新字段不影响旧统计口径）。
- `get_stats` 的 `recent[].attempts` 自动带上新字段（来自 `usage_attempts`，旧数据回落 `attempts_json`）。
- 失败请求（`RequestRejectedError` / `AllModelsExhaustedError`）同样写入最后尝试的 `provider` / `provider_name` / `model`（`usage.last_attempt_target`），`recent` 读取时也会在旧日志字段为空时用逐次明细回填，便于看出切换经过的模型。
- `get_stats` 支持最近调用记录分页（`recent_page` / `recent_page_size`，默认每页 5 条），返回 `recent_total` / `recent_page` / `recent_page_size` / `recent_total_pages`；`/api/stats` 对应查询参数 `recent_page` / `recent_page_size`。
- `router_state` 增加 `image_preferred_key` 列（幂等迁移），`router_state.py` 增加 `load_image_preferred` / `save_image_preferred` / `clear_image_preferred`；`clear_preferred` 改为只清空 `preferred_key` 列，避免清除聊天缓存时误删生图缓存。

### 7.2 `server.py`

- `AppContext` 新增字段：`health: HealthStore | None`、`lanes: LanePool | None`、`catalog: ModelCatalog | None`、`stream_total_timeout: float = 600.0`；`build_app()` 里用 `DatabaseConfig`/环境变量初始化（默认值保证直接构造 `AppContext(db_config)` 的测试也能跑）。
- `get_router()`：构造/复用 router 后调用 `router.attach_runtime(user_id=user_id, health=..., lanes=..., catalog=...)`；`router_factory` 调用签名不变。重建 router（配置变化）时若 `health` 尚未加载过该用户则 `health.load(conn, user_id)`（失败静默）。
- `_post_chat`：
  1. 解析 `stream`、`stream_options`、`options`（现有 `max_tokens` 校验不变）。
  2. `log_id = _start_usage_log(..., stream=stream)`（`_start_usage_log` 加 `stream` 透传参数）。
  3. `log_call` 增加 `stream: bool = False, first_token_ms: int = 0` 参数并透传给 `_finish_usage_log` → `finish_request`。
  4. `stream` 为真且非图片请求：构造 `StreamRelay`（`send_headers` 首次调用时 `send_response(200)` + 上述头 + 确认 `self.wfile.flush()`；`write` 写 bytes 并 flush；`close` 无操作——HTTP/1.0 由 handler 结束），调用 `router.route_stream(...)`，按返回值 `log_call`。
  5. 捕获 `RequestRejectedError` → `log_call(failed, ...)` → `_send_openai_error(policy.client_http_status, policy.message, "invalid_request_error", policy.kind, attempts=...)`。
  6. `AllModelsExhaustedError`：若 `relay.headers_sent` 为真，说明流已由 `route_stream` 内部用 `relay.fail` 收尾，只需 `log_call(failed, ...)`，**不要**再写 JSON；否则走现有 503 JSON。
  7. 非流式 `router.route()` 返回值新增字段（`streamed=False, first_token_ms=0`）忽略即可。
- `_attempt_event_fields`：增加 `first_token_ms`、`committed`、`rest_until` 三个键（attempt dict 中对应同名字段）。
- `router.snapshot()` 的每个模型项增加 `context_window`、`rest_until`、`rest_reason`；`server._get_providers` 原样透传即可（确认该接口返回 `router.snapshot()` 的字段）。

### 7.3 前端（最小改动）

- `StatsPanel.vue` 现有"尝试明细"：
  - `attemptStatusLabel` 增加 `skipped` 的细分原因展示（读取 `attempt.error_kind`）：`cooldown` → "冷却中"、`free_expired` → "免费期已过"、`context_overflow` → "上下文超窗"、`busy` → "并发已满"。
  - 每条 attempt 尾部显示：`first_token_ms`（格式化为 `首 token 0.42s`，仅 >0 时）、`committed` 为真时显示"✓ 已提交"、`rest_until` 非空时显示"冷却至 HH:mm:ss"。
  - 失败请求展开时也能看到完整 attempt 序列（现在 failure 已有 attempts；确认渲染分支包含 skipped）。
- `ProvidersPanel.vue`：模型状态新增 `resting` → "冷却中（至 HH:mm，原因：…）"；`free_expired` 保留。
- `api.js` 无需新增接口（`/api/stats` 已返回 `attempts`；`/api/providers` 字段透传）。

---

## 8. 新增环境变量（全部有默认值，集中在对应模块读取）

| 变量 | 默认 | 说明 |
|---|---|---|
| `AI_STREAM_HOLD_HEARTBEAT_SECONDS` | `3` | 首尝试开始后多久仍无内容就发第一次 keep-alive（并提交 200 头） |
| `AI_STREAM_KEEPALIVE_SECONDS` | `5` | 之后 keep-alive 间隔 |
| `AI_STREAM_TOTAL_TIMEOUT_SECONDS` | `600` | 流式响应整体兜底超时（连接/空闲读超时仍用 `AI_CHAT_TIMEOUT_SECONDS`） |
| `AI_CANDIDATE_MAX_CONCURRENCY` | `3` | 每用户每候选最大并发 |
| `AI_CANDIDATE_QUEUE_SECONDS` | `5` | 并发满时的等待上限 |
| `AI_CONTEXT_SAFETY_FACTOR` | `1.15` | token 估算安全系数 |

冷却时长基准（30m/60s/15s）与上限做成 `error_policy.py` 里的常量并允许 `AI_REST_*` 覆盖，文档只列常用项。

---

## 9. 测试计划（沿用 `backend/tests/` + 独立测试库）

新增/修改测试文件：

1. `test_error_policy.py`：表驱动覆盖分类矩阵（402、429+`Retry-After` 秒/HTTP-date、403 quota 关键词 vs auth、400 invalid vs context overflow、5xx、超时、`URLError`、空流）；`sanitize_error_text` 脱敏 `sk-*`/Bearer；退避秒数（base→2x→…→cap）。
2. `test_candidate_health.py`：`record_failure` 设置 rest、`record_success` 清零并写库；重新实例化 `HealthStore.load()` 恢复冷却；DB 不可用时仅内存生效不抛异常；probe 只选一个且按 `rest_until` 最早。
3. `test_router_p0.py`（在现有 `test_router.py` 风格上扩展，用假 Provider）：
   - 冷却候选排最后且只探测最早恢复者；探测成功即解除冷却、失败则 streak+1；
   - `invalid_request` 不切下一个候选、不冷却、直接抛 `RequestRejectedError`；
   - `quota` 切下一个并冷却 30 分钟；`rate_limit` 冷却采用 `Retry-After`；
   - 上下文预检跳过已知超窗候选并尝试后续；全部超窗→400；未知窗口放行；
   - 并发通道满时跳过（`busy`，不冷却）并尝试下一家；`finally` 释放名额。
4. `test_streaming.py`（关键）：起一个 `http.server` 假上游（随机端口）按脚本吐 SSE，再通过 `create_server` 对真实 HTTP 入口做端到端：
   - 交付前失败（连接拒绝/HTTP 500/首字节前中断）→ 自动切下一个，客户端只看到一家完整流；`attempts` 里有失败与成功，`failover_count` 正确；
   - 仅 role 块后失败 → 不泄内容，切下一个（buffered 块被丢弃）；
   - 首内容后失败 → 不切换；客户端收到 `data: {"error":...}` 再 `[DONE]`；日志 `status=failed`、该候选 attempt `committed=1`、进入短冷却、`preferred` 被清；
   - 上游慢于心跳阈值 → 客户端先收到 `200 text/event-stream` 与 `: keep-alive` 注释，随后内容正常到达；心跳间隔可注入（小值）避免测试慢；
   - usage：上游发 usage-only 尾块；客户端 `include_usage=true` 才转发该块，否则丢弃但日志有 token；`stream_options` 被拒（400）时去掉后重试一次成功；
   - 客户端中途断开：服务端停止读上游、日志 `error_kind=client_disconnect`、不冷却；
   - chunk 重写：所有 chunk 同一 `id`、`object=chat.completion.chunk`、`model` 为候选模型，结尾恰好一个 `data: [DONE]`；
   - 非流式请求回归：响应结构不变，DB 新列默认值正确（`stream=0`）。
5. `test_context_window.py`：中英文/混合文本估算、`image_url` part 计数、`fit_window` 的 ok/unknown/overflow、`model_catalog` 覆盖内置值、`*` 通配。
6. `test_usage.py` 扩展：新字段写入/读取往返（`first_token_ms`、`committed`、`rest_until`）、`_normalize_attempt_item` 保留新字段、旧 `attempts_json` 行仍可读。

---

## 10. 实施顺序（建议拆 4 个提交）

| 步骤 | 内容 | 预估 |
|---|---|---|
| ① schema + 纯函数 | `schema.sql` / `db._migrate_p0_columns`；`error_policy.py`；`candidate_health.py` + 单测 | ~1–1.5d |
| ② 路由改造 | `lanes.py`；`model_router.py` 计划共享、冷却排序、分类/终止错误、`attach_runtime`；`usage.py` 新字段；`server.py` 非流式分支适配 + 迁移测试 | ~1.5d |
| ③ 流式 | `providers/base.py` + `openai_compat.stream_with_options`；`stream_relay.py`；`model_router.route_stream`；`server.py` 分流；`test_streaming.py` | ~2d |
| ④ 预检与展示 | `context_window.py` + `model_catalog` 读取；前端 `StatsPanel.vue` / `ProvidersPanel.vue`；Nginx 配置、README 更新 | ~1–1.5d |

合计约 4–5 人日。③ 完成前不要合并 ② 中 `route_stream` 的占位，按提交顺序逐个可独立回滚。

---

## 11. 已知限制与后续

- `HealthStore` / `LanePool` 以进程内为准 + MySQL 写穿；多 worker 部署下并发通道不是全局严格限流（冷却因为写穿 DB 且启动加载，基本可用）。需要严格全局并发时再引入共享租约。
- token 估算为启发式，非精确 tokenizer；窗口数值需人工维护（后续可接 models.dev 快照脚本）。
- 流式仅覆盖 OpenAI Chat Completions 入口；Anthropic `/v1/messages`、OpenAI Responses 入口与出站协议转换留待 P1（`StreamRelay` 的"有意义 chunk"判定与提交点状态机可复用）。
- 不做路由组/策略/会话亲和；`preferred_key`（聊天）与 `image_preferred_key`（生图）分别是每用户独立的全局成功缓存，两者分开。
- 客户端断开后的上游连接依赖垃圾回收关闭 `HTTPResponse`，实现时应在 `finally` 显式 `close()` 迭代器/响应，避免占用厂商并发名额。
