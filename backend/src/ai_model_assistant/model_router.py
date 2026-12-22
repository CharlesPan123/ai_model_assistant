"""模型路由器：严格按 免费模型 → 积分模型 → 付费模型 顺序尝试，失败/额度耗尽/免费期已过时自动切换并保持上下文。

未调用 ``attach_runtime()``（或未注入任何运行时组件）时保持旧行为：只记录失败元数据、不冷却、
不做并发限制与上下文预检，确保旧测试与直接构造 ``ModelRouter`` 的调用方行为一致。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator, Mapping

from .candidate_health import HealthStore
from .context_window import (
    DEFAULT_SAFETY_FACTOR,
    ModelCatalog,
    estimate_messages_tokens,
    estimate_required_tokens,
)
from .error_policy import (
    ErrorPolicy,
    classify_exception,
    policy_for_kind,
    sanitize_error_text,
)
from .lanes import LanePool
from .providers.base import ChatMessage, Provider, ProviderError
from .providers.openai_compat import OpenAICompatibleProvider
from .providers.registry import BILLING_ORDER, ModelCandidate, billing_type_label
from .stream_relay import (
    ClientDisconnected,
    StreamRelay,
    extract_finish_reason,
    extract_usage,
    meaningful_chunk,
    usage_only_chunk,
)

FREE_EXPIRED_MESSAGE = "免费期已过"
MISSING_CANDIDATES_MESSAGE = (
    "尚未配置任何可用的模型渠道，请登录后在「厂商 API Key 配置」中填写你自己的厂商 API Key"
)
ALL_EXHAUSTED_MESSAGE = (
    "所有已接入的模型（免费 / 积分 / 付费）当前均不可用、额度已耗尽或免费期已过，请稍后重试或检查你自己的模型渠道配置"
)
STREAM_ALL_EXHAUSTED_MESSAGE = "所有已接入的模型当前均不可用，请稍后重试"
IMAGE_ALL_EXHAUSTED_MESSAGE = (
    "所有已配置的模型均无法生成图片（模型是否支持生图由厂商决定，已自动逐个尝试），"
    "请检查厂商配置或稍后重试"
)
_UNSET = object()


def image_health_key(candidate: ModelCandidate) -> str:
    """生图能力/冷却使用独立的健康键：模型不能生图不影响它继续用于聊天。"""
    return f"{candidate.key}|image"


def router_signature(candidates: list[ModelCandidate]) -> tuple:
    """候选渠道配置指纹：任一渠道被启用 / 停用或配置变化时指纹都会改变。"""
    ordered = sorted(candidates, key=lambda candidate: candidate.billing_rank)
    return tuple(
        (
            candidate.provider,
            candidate.provider_name,
            candidate.model,
            candidate.base_url,
            candidate.api_key,
            candidate.free_until,
            candidate.priority,
            candidate.billing_type,
        )
        for candidate in ordered
    )


def apply_routing_strategy(
    candidates: list[ModelCandidate], strategy: str | None
) -> list[ModelCandidate]:
    """按档位内策略给候选排序；计费档位永远是被排序的第一关键字，策略不越档。

    - ``order``（默认 / 未知值）：原样返回，保持 registry 的 billing → priority → 内置顺序，
      保证现有行为逐字节不变；
    - ``pace``：同一计费档位内，免费截止时间更早的候选优先（避免免费额度过期浪费），
      无截止时间的排在该档位最后；档位间不交叉。

    采用稳定排序，free_until 相同的候选保持传入顺序（即原 priority 顺序）。
    """
    ordered = list(candidates)
    if str(strategy or "order").strip().lower() != "pace":
        return ordered
    # 第一关键字始终是 billing_rank（免费→积分→付费），pace 只在档位内调整。
    # 档位内：有 free_until 的按时间升序在前，无期限的排后；其余保持原顺序。
    return sorted(
        ordered,
        key=lambda c: (
            c.billing_rank,
            c.free_until is None,
            c.free_until if c.free_until is not None else 0.0,
        ),
    )


def apply_long_context_limit(
    candidates: list[ModelCandidate],
    required_tokens: int,
    threshold: int,
    max_tier: str,
) -> list[ModelCandidate]:
    """长对话档位上限：required_tokens 达到阈值时，只保留计费档位不高于 max_tier 的候选。

    - threshold <= 0：功能关闭，原样返回（默认，行为不变）；
    - max_tier 非法：原样返回；
    - 若上限档位内没有任何候选：保留原列表，避免请求必然 503（容错优先）。

    用于"长对话只用免费/便宜模型，不用付费大模型"的可选场景；默认关闭。
    """
    if threshold <= 0 or required_tokens < threshold:
        return list(candidates)
    cap = BILLING_ORDER.get(str(max_tier or "").strip().lower())
    if cap is None:
        return list(candidates)
    limited = [c for c in candidates if c.billing_rank <= cap]
    return limited or list(candidates)


def count_failovers(attempts: list[dict]) -> int:
    """统计真正的「切换」次数：只有实际发起过请求且失败、随后又尝试下一家才算一次。

    - status == "error"：真实调用失败；
    - status == "skipped"（冷却 / 免费期过期）：未发起请求，不算切换；
    - 最后一次失败后若没有下一个候选可切，也不算一次切换。
    这样可避免「2 次成功请求却累计 N 次跳过」被误记为切换次数。
    """
    return sum(
        1
        for index, item in enumerate(attempts)
        if item.get("status") == "error" and index < len(attempts) - 1
    )


@dataclass
class RouteResult:
    content: str
    provider: str
    provider_name: str
    model: str
    finish_reason: str = "stop"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    attempts: list[dict] = field(default_factory=list)
    failover_count: int = 0
    streamed: bool = False
    first_token_ms: int = 0
    failed: bool = False
    error_kind: str = ""
    error: str = ""
    committed: bool = False
    committed_key: str = ""


class AllModelsExhaustedError(RuntimeError):
    def __init__(
        self,
        message: str,
        attempts: list[dict],
        *,
        headers_sent: bool = False,
    ) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.failover_count = count_failovers(attempts)
        self.headers_sent = headers_sent


class RequestRejectedError(RuntimeError):
    """不可自动切换的请求级错误（参数无效 / 内容审核 / 全部候选上下文超窗）：直接返回 4xx。"""

    def __init__(self, policy: ErrorPolicy, attempts: list[dict]) -> None:
        super().__init__(policy.message)
        self.policy = policy
        self.attempts = attempts
        self.failover_count = count_failovers(attempts)
        self.headers_sent = False


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _format_rest_time(epoch: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(epoch)))
    except (OverflowError, OSError, ValueError):
        return str(epoch)


def _close_iterator(iterator: object) -> None:
    if iterator is None:
        return
    close = getattr(iterator, "close", None)
    if close is not None:
        try:
            close()
        except Exception:
            pass


class ModelRouter:
    def __init__(
        self,
        candidates: list[ModelCandidate],
        *,
        provider_factory: Callable[[ModelCandidate], Provider] | None = None,
        image_provider_factory: Callable[[ModelCandidate], Provider] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.perf_counter,
        request_timeout: float = 60.0,
        stream_total_timeout: float = 600.0,
        context_safety_factor: float = DEFAULT_SAFETY_FACTOR,
        strategy: str | None = None,
        session_sticky: bool = True,
        long_context_tokens: int = 0,
        long_context_max_tier: str = "paid",
    ) -> None:
        # 严格遵守计费类型顺序：免费 → 积分 → 付费；同类型内保持传入顺序（由 registry 按优先级排序）。
        # 生图能力由厂商在调用时决定，所有已配置模型都是候选，不再区分 chat / image 两类。
        # strategy 仅在档位内调整顺序（默认 order 不变；pace 让快到期的免费额度优先用掉）。
        self.strategy = str(strategy or "order").strip().lower()
        # 会话保持：默认复用上次成功缓存（等价 magpie 的 session）；关闭后每次从头路由（off）。
        self.session_sticky = bool(session_sticky)
        # 长对话档位上限：默认关闭（long_context_tokens=0）；开启后长对话只用 <= max_tier 的候选。
        try:
            self.long_context_tokens = max(0, int(long_context_tokens))
        except (TypeError, ValueError):
            self.long_context_tokens = 0
        self.long_context_max_tier = str(long_context_max_tier or "paid").strip().lower()
        self._candidates = apply_routing_strategy(
            sorted(candidates, key=lambda candidate: candidate.billing_rank),
            self.strategy,
        )
        # 保存当前候选手册指纹，供上层在每次请求前校验数据库配置是否已变化
        self.signature = router_signature(candidates)
        self.request_timeout = request_timeout
        self.stream_total_timeout = max(0.0, float(stream_total_timeout))
        self.context_safety_factor = max(1.0, float(context_safety_factor))
        self._factory = provider_factory or self._default_factory
        self._image_factory = image_provider_factory or self._default_image_factory
        self._clock = clock
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._state: dict[str, dict] = {}
        # 成功缓存：记录最近一次真正成功返回的厂商/模型，下次请求优先使用
        self._preferred_key: str | None = None
        # 生图成功缓存：与聊天成功缓存分开，避免互相干扰
        self._image_preferred_key: str | None = None
        # 运行时组件：默认全部为空 → 旧行为
        self._user_id: int | None = None
        self._health: HealthStore | None = None
        self._lanes: LanePool | None = None
        self._catalog: ModelCatalog | None = None

    def _default_factory(self, candidate: ModelCandidate) -> Provider:
        return OpenAICompatibleProvider(
            base_url=candidate.base_url,
            api_key=candidate.api_key,
            model=candidate.model,
            timeout=self.request_timeout,
        )

    def _default_image_factory(self, candidate: ModelCandidate) -> Provider:
        from .providers.image import ImageProvider

        return ImageProvider(
            base_url=candidate.base_url,
            api_key=candidate.api_key,
            model=candidate.model,
            timeout=self.request_timeout,
        )

    # ---------- 运行时挂载 ----------

    def attach_runtime(
        self,
        *,
        user_id: int,
        health: HealthStore | None = None,
        lanes: LanePool | None = None,
        catalog: ModelCatalog | None = None,
        stream_total_timeout: float | None = None,
        context_safety_factor: float | None = None,
    ) -> None:
        """挂载 P0 运行时组件（用户级冷却 / 并发通道 / 模型窗口目录）。

        直接构造且未挂载任何组件的路由器保持旧路由行为。
        """
        self._user_id = int(user_id)
        self._health = health
        self._lanes = lanes
        self._catalog = catalog
        if stream_total_timeout is not None:
            self.stream_total_timeout = max(0.0, float(stream_total_timeout))
        if context_safety_factor is not None:
            self.context_safety_factor = max(1.0, float(context_safety_factor))

    @property
    def runtime_enabled(self) -> bool:
        return any(component is not None for component in (self._health, self._lanes, self._catalog))

    def _uid(self) -> int:
        return self._user_id if self._user_id is not None else 0

    # ---------- 成功缓存 ----------

    @property
    def preferred_key(self) -> str | None:
        """当前缓存的「历史成功」候选 key（provider:model）。"""
        with self._lock:
            return self._preferred_key

    def set_preferred_key(self, key: str | None) -> None:
        """设置成功缓存；key 不在可用候选（如厂商被停用/删除）时自动清空。"""
        with self._lock:
            if key and any(candidate.key == key for candidate in self._candidates):
                self._preferred_key = key
            else:
                self._preferred_key = None

    def _set_preferred(self, key: str) -> None:
        with self._lock:
            self._preferred_key = key

    def _ordered_with_preferred(self, preferred: str | None) -> list[ModelCandidate]:
        """优先返回缓存中历史成功的候选，其余保持原有「免费 → 积分 → 付费」顺序。

        会话保持关闭（session_sticky=False）时忽略缓存，每次都按档位策略从头路由。
        """
        if not self.session_sticky:
            return list(self._candidates)
        if not preferred:
            return list(self._candidates)
        preferred_candidates: list[ModelCandidate] = []
        others: list[ModelCandidate] = []
        for candidate in self._candidates:
            if candidate.key == preferred:
                preferred_candidates.append(candidate)
            else:
                others.append(candidate)
        return preferred_candidates + others

    def _ordered_candidates(self) -> list[ModelCandidate]:
        return self._ordered_with_preferred(self.preferred_key)

    # ---------- 状态管理 ----------

    def _get_state(self, key: str) -> dict:
        with self._lock:
            return dict(self._state.get(key, {}))

    def _mark_failure(self, key: str, kind: str, message: str, now: float) -> None:
        """仅记录失败信息用于统计展示；冷却状态由 HealthStore 单独维护。"""
        with self._lock:
            state = self._state.setdefault(key, {})
            state["last_error"] = sanitize_error_text(message, 500)
            state["last_error_kind"] = kind
            state["last_attempt_at"] = now
            state["fail_count"] = int(state.get("fail_count", 0)) + 1

    def _clear_preferred(self) -> None:
        """从成功缓存中移除当前命中的模型。"""
        with self._lock:
            self._preferred_key = None

    @property
    def image_preferred_key(self) -> str | None:
        """当前缓存的「历史生图成功」候选 key（provider:model）。"""
        with self._lock:
            return self._image_preferred_key

    def set_image_preferred_key(self, key: str | None) -> None:
        """设置生图成功缓存；key 不在可用候选（如厂商被停用/模型删除）时自动清空。"""
        with self._lock:
            if key and any(candidate.key == key for candidate in self._candidates):
                self._image_preferred_key = key
            else:
                self._image_preferred_key = None

    def _set_image_preferred(self, key: str) -> None:
        with self._lock:
            self._image_preferred_key = key

    def _clear_image_preferred(self) -> None:
        with self._lock:
            self._image_preferred_key = None

    def _mark_success(self, key: str, now: float) -> None:
        with self._lock:
            state = self._state.setdefault(key, {})
            state["last_error"] = ""
            state["last_error_kind"] = ""
            state["last_used_at"] = now
            state["last_success_at"] = now
            state["last_attempt_at"] = now
            state["fail_count"] = 0

    def _record_candidate_failure(
        self, candidate: ModelCandidate, policy: ErrorPolicy, error: str, now: float
    ) -> float | None:
        rest_until: float | None = None
        if self._health is not None:
            rest_until = self._health.record_failure(
                None,
                user_id=self._uid(),
                key=candidate.key,
                policy=policy,
                error=error,
                now=now,
            )
        self._mark_failure(candidate.key, policy.kind, error, now)
        return rest_until

    def _record_candidate_success(self, candidate: ModelCandidate, now: float) -> None:
        if self._health is not None:
            self._health.record_success(None, user_id=self._uid(), key=candidate.key, now=now)
        self._mark_success(candidate.key, now)

    def _record_image_failure(
        self, candidate: ModelCandidate, policy: ErrorPolicy, error: str, now: float
    ) -> float | None:
        """生图失败只写入生图独立健康键，不影响该模型的聊天冷却与统计。"""
        if self._health is None:
            return None
        return self._health.record_failure(
            None,
            user_id=self._uid(),
            key=image_health_key(candidate),
            policy=policy,
            error=error,
            now=now,
        )

    def _record_image_success(self, candidate: ModelCandidate, now: float) -> None:
        if self._health is not None:
            self._health.record_success(
                None, user_id=self._uid(), key=image_health_key(candidate), now=now
            )

    @staticmethod
    def _attempt(
        candidate: ModelCandidate,
        status: str,
        error_kind: str,
        error: str,
        duration_ms: int,
        cache_hit: bool = False,
        *,
        first_token_ms: int = 0,
        committed: bool = False,
        rest_until: float | None = None,
    ) -> dict:
        return {
            "provider": candidate.provider,
            "provider_name": candidate.provider_name,
            "model": candidate.model,
            "status": status,
            "error_kind": error_kind,
            "error": error[:300],
            "duration_ms": duration_ms,
            "cache_hit": cache_hit,
            "first_token_ms": max(0, int(first_token_ms)),
            "committed": bool(committed),
            "rest_until": rest_until,
        }

    @staticmethod
    def _fire_hook(hook, *args) -> object:
        """上报钩子异常绝不影响模型调用本身。"""
        if hook is None:
            return None
        try:
            return hook(*args)
        except Exception:
            return None

    # ---------- 候选计划 ----------

    def _meta_for(self, candidate: ModelCandidate):
        if self._catalog is None:
            return None
        return self._catalog.meta(candidate.provider, candidate.model)

    def _context_fit(
        self, messages: list[ChatMessage], options: dict, candidate: ModelCandidate
    ) -> tuple[str, int | None, int | None]:
        meta = self._meta_for(candidate)
        if meta is None or not meta.context_window:
            return "unknown", None, None
        needed = estimate_required_tokens(
            messages,
            options,
            meta.context_window,
            safety_factor=self.context_safety_factor,
        )
        if needed > meta.context_window:
            return "overflow", needed, meta.context_window
        return "ok", needed, meta.context_window

    def _plan_steps(
        self,
        messages: list[ChatMessage],
        options: dict,
        now: float,
        *,
        ordered: list[ModelCandidate] | None = None,
        preferred: object = _UNSET,
        check_context: bool = True,
        health_key: Callable[[ModelCandidate], str] | None = None,
        clear_preferred: Callable[[], None] | None = None,
        skip_probe_reasons: tuple[str, ...] = (),
    ) -> list[dict]:
        """构造本轮候选计划（免费期 → 冷却 → 上下文预检；ready → 至多一个 probe → 其余冷却跳过）。

        ``preferred`` / ``health_key`` / ``clear_preferred`` 允许生图路由复用同一套计划逻辑，
        但使用独立的成功缓存与健康键，不影响聊天的冷却与成功缓存。
        """
        preferred_key = self.preferred_key if preferred is _UNSET else preferred
        if not self.session_sticky:
            # 会话保持关闭：既不复用缓存，也不把它标记为 cache_hit
            preferred_key = None
        key_for = health_key or (lambda candidate: candidate.key)
        clear = clear_preferred or self._clear_preferred
        if ordered is None:
            ordered = self._ordered_with_preferred(preferred_key)
        # 长对话档位上限：仅聊天路由（check_context=True）且启用时生效。
        # 请求 token 达到阈值后，只保留 <= max_tier 的候选，避免长对话落到付费大模型。
        if check_context and self.long_context_tokens > 0:
            required = estimate_messages_tokens(messages) + int(
                options.get("max_tokens") or options.get("max_completion_tokens") or 0
            )
            ordered = apply_long_context_limit(
                ordered, required, self.long_context_tokens, self.long_context_max_tier
            )
        steps: list[dict] = []
        resting: list[tuple[int, ModelCandidate, bool, float]] = []

        for index, candidate in enumerate(ordered):
            cache_hit = preferred_key is not None and candidate.key == preferred_key
            if candidate.free_until is not None and now >= candidate.free_until:
                if cache_hit:
                    clear()
                steps.append(
                    {
                        "candidate": candidate,
                        "cache_hit": cache_hit,
                        "probe": False,
                        "skip": self._attempt(
                            candidate,
                            "skipped",
                            "free_expired",
                            FREE_EXPIRED_MESSAGE,
                            0,
                            cache_hit,
                        ),
                    }
                )
                continue
            rest_until = None
            if self._health is not None:
                rest_until = self._health.rest_until(self._uid(), key_for(candidate), now=now)
            if rest_until is not None:
                resting.append((index, candidate, cache_hit, float(rest_until)))
                continue
            steps.append(
                {
                    "candidate": candidate,
                    "cache_hit": cache_hit,
                    "probe": False,
                    "skip": None,
                }
            )

        if resting:
            probe_index: int | None = None
            if skip_probe_reasons and self._health is not None:
                candidates_for_probe = []
                for position, (_index, candidate, _cache_hit, rest_until) in enumerate(resting):
                    state = self._health.describe(self._uid(), key_for(candidate))
                    if state.rest_reason in skip_probe_reasons:
                        continue
                    candidates_for_probe.append((rest_until, _index, position))
                if candidates_for_probe:
                    probe_index = min(candidates_for_probe)[2]
            else:
                probe_index = min(
                    range(len(resting)), key=lambda i: (resting[i][3], resting[i][0])
                )
            if probe_index is not None:
                _probe_index, probe_candidate, probe_cache_hit, _probe_until = resting[probe_index]
                steps.append(
                    {
                        "candidate": probe_candidate,
                        "cache_hit": probe_cache_hit,
                        "probe": True,
                        "skip": None,
                    }
                )
            for position, (_index, candidate, cache_hit, rest_until) in enumerate(resting):
                if position == probe_index:
                    continue
                state = (
                    self._health.describe(self._uid(), key_for(candidate))
                    if self._health is not None
                    else None
                )
                reason = state.rest_reason if state is not None else ""
                message = (
                    f"冷却中，至 {_format_rest_time(rest_until)} 恢复"
                    + (f"（原因：{reason}）" if reason else "")
                )
                steps.append(
                    {
                        "candidate": candidate,
                        "cache_hit": cache_hit,
                        "probe": False,
                        "skip": self._attempt(
                            candidate,
                            "skipped",
                            "cooldown",
                            message,
                            0,
                            cache_hit,
                            rest_until=rest_until,
                        ),
                    }
                )

        if check_context:
            # 上下文预检：只检查真正准备调用的候选（ready / probe）
            for step in steps:
                if step["skip"] is not None:
                    continue
                candidate = step["candidate"]
                fit, needed, window = self._context_fit(messages, options, candidate)
                if fit == "overflow":
                    step["skip"] = self._attempt(
                        candidate,
                        "skipped",
                        "context_overflow",
                        f"请求估算约 {needed} tokens，超过该模型窗口 {window}",
                        0,
                        step["cache_hit"],
                    )
        return steps

    def _acquire_lane(self, candidate: ModelCandidate):
        if self._lanes is None:
            return None, True
        cm = self._lanes.acquire(self._uid(), candidate.key)
        acquired = cm.__enter__()
        if not acquired:
            cm.__exit__(None, None, None)
            return None, False
        return cm, True

    @staticmethod
    def _release_lane(cm: object | None) -> None:
        if cm is not None:
            cm.__exit__(None, None, None)  # type: ignore[attr-defined]

    @staticmethod
    def _substantive_failure(attempts: list[dict]) -> bool:
        for attempt in attempts:
            status = attempt.get("status")
            kind = attempt.get("error_kind")
            if status == "error" and kind != "context_overflow":
                return True
            if status == "skipped" and kind == "cooldown":
                return True
        return False

    # ---------- 路由（非流式） ----------

    def route(
        self,
        messages: list[ChatMessage],
        *,
        options: dict | None = None,
        on_attempt_start: Callable[[ModelCandidate, bool], object] | None = None,
        on_attempt_finish: Callable[[object, ModelCandidate, dict], None] | None = None,
        on_attempt_skip: Callable[[ModelCandidate, bool, dict], None] | None = None,
    ) -> RouteResult:
        if not self.runtime_enabled:
            return self._route_legacy(
                messages,
                options=options,
                on_attempt_start=on_attempt_start,
                on_attempt_finish=on_attempt_finish,
                on_attempt_skip=on_attempt_skip,
            )
        return self._route_runtime(
            messages,
            options=options,
            on_attempt_start=on_attempt_start,
            on_attempt_finish=on_attempt_finish,
            on_attempt_skip=on_attempt_skip,
        )

    def _route_legacy(
        self,
        messages: list[ChatMessage],
        *,
        options: dict | None = None,
        on_attempt_start=None,
        on_attempt_finish=None,
        on_attempt_skip=None,
    ) -> RouteResult:
        attempts: list[dict] = []
        now = self._clock()
        preferred = self.preferred_key

        for candidate in self._ordered_candidates():
            cache_hit = preferred is not None and candidate.key == preferred

            if candidate.free_until is not None and now >= candidate.free_until:
                if cache_hit:
                    self._clear_preferred()
                attempt = self._attempt(
                    candidate, "skipped", "free_expired", FREE_EXPIRED_MESSAGE, 0, cache_hit
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_skip, candidate, cache_hit, attempt)
                continue

            handle = self._fire_hook(on_attempt_start, candidate, cache_hit)
            started = self._monotonic()
            try:
                provider = self._factory(candidate)
                result = provider.complete_with_options(messages, options or {})
            except ProviderError as exc:
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                kind = exc.kind or "unknown"
                self._mark_failure(candidate.key, kind, str(exc), self._clock())
                if cache_hit:
                    self._clear_preferred()
                attempt = self._attempt(
                    candidate, "error", kind, str(exc), duration_ms, cache_hit
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                continue
            except Exception as exc:  # 防御性处理：单个渠道的意外异常不影响切换
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                self._mark_failure(candidate.key, "unexpected", str(exc), self._clock())
                if cache_hit:
                    self._clear_preferred()
                attempt = self._attempt(
                    candidate, "error", "unexpected", str(exc), duration_ms, cache_hit
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                continue

            duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
            self._mark_success(candidate.key, self._clock())
            self._set_preferred(candidate.key)
            prompt_tokens = int(result.prompt_tokens or 0)
            completion_tokens = int(result.completion_tokens or 0)
            total_tokens = int(result.total_tokens or 0)
            attempt = self._attempt(candidate, "success", "", "", duration_ms, cache_hit)
            attempt["prompt_tokens"] = prompt_tokens
            attempt["completion_tokens"] = completion_tokens
            attempt["total_tokens"] = total_tokens
            attempts.append(attempt)
            self._fire_hook(on_attempt_finish, handle, candidate, attempt)
            return RouteResult(
                content=result.content,
                provider=candidate.provider,
                provider_name=candidate.provider_name,
                model=result.model or candidate.model,
                finish_reason=result.finish_reason or "stop",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                attempts=attempts,
                failover_count=count_failovers(attempts),
            )

        if not self._candidates:
            raise AllModelsExhaustedError(MISSING_CANDIDATES_MESSAGE, attempts)
        raise AllModelsExhaustedError(ALL_EXHAUSTED_MESSAGE, attempts)

    def _route_runtime(
        self,
        messages: list[ChatMessage],
        *,
        options: dict | None = None,
        on_attempt_start=None,
        on_attempt_finish=None,
        on_attempt_skip=None,
    ) -> RouteResult:
        attempts: list[dict] = []
        now = self._clock()
        opts = options or {}
        steps = self._plan_steps(messages, opts, now)
        overflow_window: int | None = None
        saw_overflow = False

        for step in steps:
            candidate: ModelCandidate = step["candidate"]
            cache_hit: bool = step["cache_hit"]
            skip: dict | None = step["skip"]
            if skip is not None:
                kind = skip.get("error_kind")
                if kind == "free_expired" and cache_hit:
                    self._clear_preferred()
                elif kind == "cooldown" and cache_hit:
                    self._clear_preferred()
                if kind == "context_overflow":
                    saw_overflow = True
                attempts.append(skip)
                self._fire_hook(on_attempt_skip, candidate, cache_hit, skip)
                continue

            # 上游已明确报上下文超长：只再尝试「已知窗口更大或未知」的候选
            if overflow_window is not None:
                meta = self._meta_for(candidate)
                if meta is not None and meta.context_window and meta.context_window <= overflow_window:
                    saw_overflow = True
                    attempt = self._attempt(
                        candidate,
                        "skipped",
                        "context_overflow",
                        f"前序模型返回上下文超长，跳过窗口（{meta.context_window}）不大于已失败窗口（{overflow_window}）的模型",
                        0,
                        cache_hit,
                    )
                    attempts.append(attempt)
                    self._fire_hook(on_attempt_skip, candidate, cache_hit, attempt)
                    continue

            lane_cm, acquired = self._acquire_lane(candidate)
            if not acquired:
                waited = self._lanes.wait_seconds if self._lanes is not None else 0
                limit = self._lanes.max_concurrency if self._lanes is not None else 0
                attempt = self._attempt(
                    candidate,
                    "skipped",
                    "busy",
                    f"该模型并发已满（上限 {limit}，等待 {waited:g}s 超时）",
                    0,
                    cache_hit,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_skip, candidate, cache_hit, attempt)
                continue

            handle = None
            started = self._monotonic()
            try:
                handle = self._fire_hook(on_attempt_start, candidate, cache_hit)
                provider = self._factory(candidate)
                result = provider.complete_with_options(messages, opts)
            except ProviderError as exc:
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                policy = classify_exception(exc)
                error_text = policy.message or sanitize_error_text(str(exc))
                rest_until = self._record_candidate_failure(
                    candidate, policy, error_text, self._clock()
                )
                if cache_hit:
                    self._clear_preferred()
                attempt = self._attempt(
                    candidate,
                    "error",
                    policy.kind,
                    error_text,
                    duration_ms,
                    cache_hit,
                    rest_until=rest_until,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                if policy.kind == "context_overflow":
                    saw_overflow = True
                    meta = self._meta_for(candidate)
                    if meta is not None and meta.context_window:
                        overflow_window = max(overflow_window or 0, int(meta.context_window))
                    continue
                if not policy.failover:
                    raise RequestRejectedError(policy, attempts)
                continue
            except Exception as exc:
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                policy = policy_for_kind("unknown", message=str(exc))
                rest_until = self._record_candidate_failure(
                    candidate, policy, policy.message, self._clock()
                )
                if cache_hit:
                    self._clear_preferred()
                attempt = self._attempt(
                    candidate,
                    "error",
                    policy.kind,
                    policy.message,
                    duration_ms,
                    cache_hit,
                    rest_until=rest_until,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                continue
            finally:
                self._release_lane(lane_cm)

            duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
            self._record_candidate_success(candidate, self._clock())
            self._set_preferred(candidate.key)
            prompt_tokens = int(result.prompt_tokens or 0)
            completion_tokens = int(result.completion_tokens or 0)
            total_tokens = int(result.total_tokens or 0)
            attempt = self._attempt(candidate, "success", "", "", duration_ms, cache_hit)
            attempt["prompt_tokens"] = prompt_tokens
            attempt["completion_tokens"] = completion_tokens
            attempt["total_tokens"] = total_tokens
            attempts.append(attempt)
            self._fire_hook(on_attempt_finish, handle, candidate, attempt)
            return RouteResult(
                content=result.content,
                provider=candidate.provider,
                provider_name=candidate.provider_name,
                model=result.model or candidate.model,
                finish_reason=result.finish_reason or "stop",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                attempts=attempts,
                failover_count=count_failovers(attempts),
            )

        if not self._candidates:
            raise AllModelsExhaustedError(MISSING_CANDIDATES_MESSAGE, attempts)
        if saw_overflow and not self._substantive_failure(attempts):
            policy = policy_for_kind(
                "context_overflow", message="请求内容超出所有可用模型的上下文窗口"
            )
            raise RequestRejectedError(policy, attempts)
        raise AllModelsExhaustedError(ALL_EXHAUSTED_MESSAGE, attempts)

    # ---------- 路由（流式） ----------

    @staticmethod
    def _stream_failed_result(
        kind: str,
        message: str,
        candidate: ModelCandidate | None,
        attempts: list[dict],
        *,
        first_token_ms: int = 0,
        committed: bool = False,
    ) -> RouteResult:
        return RouteResult(
            content="",
            provider=candidate.provider if candidate is not None else "",
            provider_name=candidate.provider_name if candidate is not None else "",
            model=candidate.model if candidate is not None else "",
            finish_reason="error",
            attempts=attempts,
            failover_count=count_failovers(attempts),
            streamed=True,
            first_token_ms=max(0, int(first_token_ms)),
            failed=True,
            error_kind=kind,
            error=message,
            committed=committed,
            committed_key=candidate.key if candidate is not None and committed else "",
        )

    @staticmethod
    def _stream_success_result(
        candidate: ModelCandidate,
        usage: dict | None,
        finish_reason: str,
        first_token_ms: int,
        attempts: list[dict],
    ) -> RouteResult:
        prompt_tokens = int((usage or {}).get("prompt_tokens") or 0)
        completion_tokens = int((usage or {}).get("completion_tokens") or 0)
        total_tokens = int((usage or {}).get("total_tokens") or 0)
        return RouteResult(
            content="",
            provider=candidate.provider,
            provider_name=candidate.provider_name,
            model=candidate.model,
            finish_reason=finish_reason or "stop",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            attempts=attempts,
            failover_count=count_failovers(attempts),
            streamed=True,
            first_token_ms=max(0, int(first_token_ms)),
            committed=True,
            committed_key=candidate.key,
        )

    def route_stream(
        self,
        messages: list[ChatMessage],
        *,
        relay: StreamRelay,
        options: dict | None = None,
        on_attempt_start: Callable[[ModelCandidate, bool], object] | None = None,
        on_attempt_finish: Callable[[object, ModelCandidate, dict], None] | None = None,
        on_attempt_skip: Callable[[ModelCandidate, bool, dict], None] | None = None,
    ) -> RouteResult:
        """流式路由：提交前失败可自动切换；提交后失败写 SSE error + [DONE] 不再切换。"""
        attempts: list[dict] = []
        now = self._clock()
        opts = options or {}
        deadline = self._monotonic() + self.stream_total_timeout
        steps = self._plan_steps(messages, opts, now)
        overflow_window: int | None = None
        saw_overflow = False
        relay.start_clock()

        for step in steps:
            candidate: ModelCandidate = step["candidate"]
            cache_hit: bool = step["cache_hit"]
            skip: dict | None = step["skip"]
            if skip is not None:
                kind = skip.get("error_kind")
                if kind == "free_expired" and cache_hit:
                    self._clear_preferred()
                elif kind == "cooldown" and cache_hit:
                    self._clear_preferred()
                if kind == "context_overflow":
                    saw_overflow = True
                attempts.append(skip)
                self._fire_hook(on_attempt_skip, candidate, cache_hit, skip)
                continue

            if overflow_window is not None:
                meta = self._meta_for(candidate)
                if meta is not None and meta.context_window and meta.context_window <= overflow_window:
                    saw_overflow = True
                    attempt = self._attempt(
                        candidate,
                        "skipped",
                        "context_overflow",
                        f"前序模型返回上下文超长，跳过窗口（{meta.context_window}）不大于已失败窗口（{overflow_window}）的模型",
                        0,
                        cache_hit,
                    )
                    attempts.append(attempt)
                    self._fire_hook(on_attempt_skip, candidate, cache_hit, attempt)
                    continue

            lane_cm, acquired = self._acquire_lane(candidate)
            if not acquired:
                waited = self._lanes.wait_seconds if self._lanes is not None else 0
                limit = self._lanes.max_concurrency if self._lanes is not None else 0
                attempt = self._attempt(
                    candidate,
                    "skipped",
                    "busy",
                    f"该模型并发已满（上限 {limit}，等待 {waited:g}s 超时）",
                    0,
                    cache_hit,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_skip, candidate, cache_hit, attempt)
                continue

            handle = None
            started = self._monotonic()
            chunks_iter: Iterator[dict] | None = None
            committed_here = False
            first_token_ms = 0
            usage: dict | None = None
            finish_reason = ""
            try:
                handle = self._fire_hook(on_attempt_start, candidate, cache_hit)
                provider = self._factory(candidate)
                chunks_iter = provider.stream_with_options(messages, opts)
                relay.discard_held()
                for raw in chunks_iter:
                    if self._monotonic() > deadline:
                        raise ProviderError("流式响应超过总超时", kind="timeout")
                    if not committed_here:
                        if not meaningful_chunk(raw):
                            relay.send(raw)  # 提交前缓存（如首个 role/空 delta 块）
                            continue
                        first_token_ms = max(
                            0, int(round((self._monotonic() - started) * 1000))
                        )
                        relay.commit(candidate)
                        committed_here = True
                    chunk_usage = extract_usage(raw)
                    if chunk_usage:
                        usage = chunk_usage
                    reason = extract_finish_reason(raw)
                    if reason:
                        finish_reason = reason
                    if usage_only_chunk(raw):
                        relay.send_usage(raw)
                    else:
                        relay.send(raw)
                if not committed_here:
                    raise ProviderError("上游流在产生任何内容前结束", kind="bad_response")
            except ClientDisconnected:
                _close_iterator(chunks_iter)
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                was_committed = committed_here or relay.committed
                attempt = self._attempt(
                    candidate,
                    "error",
                    "client_disconnect",
                    "客户端断开连接",
                    duration_ms,
                    cache_hit,
                    first_token_ms=first_token_ms,
                    committed=was_committed,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                relay.abort()
                return self._stream_failed_result(
                    "client_disconnect",
                    "客户端断开连接",
                    candidate,
                    attempts,
                    first_token_ms=first_token_ms,
                    committed=was_committed,
                )
            except ProviderError as exc:
                _close_iterator(chunks_iter)
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                policy = classify_exception(exc)
                error_text = policy.message or sanitize_error_text(str(exc))
                if committed_here:
                    rest_until = self._record_candidate_failure(
                        candidate, policy, error_text, self._clock()
                    )
                    self._clear_preferred()
                    attempt = self._attempt(
                        candidate,
                        "error",
                        policy.kind,
                        error_text,
                        duration_ms,
                        cache_hit,
                        first_token_ms=first_token_ms,
                        committed=True,
                        rest_until=rest_until,
                    )
                    attempts.append(attempt)
                    self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                    if relay.client_alive():
                        try:
                            relay.fail(
                                policy.client_http_status,
                                policy.message,
                                policy.kind,
                            )
                        except ClientDisconnected:
                            pass
                    try:
                        relay.finish()
                    except ClientDisconnected:
                        pass
                    return self._stream_failed_result(
                        policy.kind,
                        policy.message,
                        candidate,
                        attempts,
                        first_token_ms=first_token_ms,
                        committed=True,
                    )
                rest_until = self._record_candidate_failure(
                    candidate, policy, error_text, self._clock()
                )
                if cache_hit:
                    self._clear_preferred()
                attempt = self._attempt(
                    candidate,
                    "error",
                    policy.kind,
                    error_text,
                    duration_ms,
                    cache_hit,
                    rest_until=rest_until,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                if not policy.failover and policy.kind != "stream_interrupted":
                    relay.discard_held()
                    if relay.headers_sent:
                        if relay.client_alive():
                            try:
                                relay.fail(
                                    policy.client_http_status, policy.message, policy.code or policy.kind
                                )
                            except ClientDisconnected:
                                pass
                        try:
                            relay.finish()
                        except ClientDisconnected:
                            pass
                        return self._stream_failed_result(
                            policy.kind, policy.message, candidate, attempts
                        )
                    relay.abort()
                    raise RequestRejectedError(policy, attempts)
                if policy.kind == "context_overflow":
                    saw_overflow = True
                    meta = self._meta_for(candidate)
                    if meta is not None and meta.context_window:
                        overflow_window = max(overflow_window or 0, int(meta.context_window))
                relay.discard_held()
                continue
            except Exception as exc:
                _close_iterator(chunks_iter)
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                policy = policy_for_kind("unknown", message=str(exc))
                if committed_here:
                    rest_until = self._record_candidate_failure(
                        candidate, policy, policy.message, self._clock()
                    )
                    self._clear_preferred()
                    attempt = self._attempt(
                        candidate,
                        "error",
                        policy.kind,
                        policy.message,
                        duration_ms,
                        cache_hit,
                        first_token_ms=first_token_ms,
                        committed=True,
                        rest_until=rest_until,
                    )
                    attempts.append(attempt)
                    self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                    if relay.client_alive():
                        try:
                            relay.fail(502, policy.message, policy.kind)
                        except ClientDisconnected:
                            pass
                    try:
                        relay.finish()
                    except ClientDisconnected:
                        pass
                    return self._stream_failed_result(
                        policy.kind,
                        policy.message,
                        candidate,
                        attempts,
                        first_token_ms=first_token_ms,
                        committed=True,
                    )
                rest_until = self._record_candidate_failure(
                    candidate, policy, policy.message, self._clock()
                )
                if cache_hit:
                    self._clear_preferred()
                attempt = self._attempt(
                    candidate,
                    "error",
                    policy.kind,
                    policy.message,
                    duration_ms,
                    cache_hit,
                    rest_until=rest_until,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                relay.discard_held()
                continue
            finally:
                self._release_lane(lane_cm)

            # 上游正常结束：本候选已提交
            duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
            self._record_candidate_success(candidate, self._clock())
            self._set_preferred(candidate.key)
            attempt = self._attempt(
                candidate,
                "success",
                "",
                "",
                duration_ms,
                cache_hit,
                first_token_ms=first_token_ms,
                committed=True,
            )
            attempt["prompt_tokens"] = int((usage or {}).get("prompt_tokens") or 0)
            attempt["completion_tokens"] = int((usage or {}).get("completion_tokens") or 0)
            attempt["total_tokens"] = int((usage or {}).get("total_tokens") or 0)
            attempts.append(attempt)
            self._fire_hook(on_attempt_finish, handle, candidate, attempt)
            try:
                relay.finish()
            except ClientDisconnected:
                return self._stream_failed_result(
                    "client_disconnect",
                    "客户端断开连接",
                    candidate,
                    attempts,
                    first_token_ms=first_token_ms,
                    committed=True,
                )
            return self._stream_success_result(
                candidate, usage, finish_reason, first_token_ms, attempts
            )

        if not self._candidates:
            relay.abort()
            raise AllModelsExhaustedError(MISSING_CANDIDATES_MESSAGE, attempts)
        if saw_overflow and not self._substantive_failure(attempts):
            policy = policy_for_kind(
                "context_overflow", message="请求内容超出所有可用模型的上下文窗口"
            )
            if relay.headers_sent:
                if relay.client_alive():
                    try:
                        relay.fail(policy.client_http_status, policy.message, policy.code)
                    except ClientDisconnected:
                        pass
                try:
                    relay.finish()
                except ClientDisconnected:
                    pass
                return self._stream_failed_result(
                    policy.kind, policy.message, None, attempts
                )
            relay.abort()
            raise RequestRejectedError(policy, attempts)
        relay.discard_held()
        if relay.headers_sent:
            if relay.client_alive():
                try:
                    relay.fail(503, STREAM_ALL_EXHAUSTED_MESSAGE, "all_models_exhausted")
                except ClientDisconnected:
                    pass
            try:
                relay.finish()
            except ClientDisconnected:
                pass
            raise AllModelsExhaustedError(
                ALL_EXHAUSTED_MESSAGE, attempts, headers_sent=True
            )
        relay.abort()
        raise AllModelsExhaustedError(ALL_EXHAUSTED_MESSAGE, attempts)

    def route_image(
        self,
        messages,
        *,
        options: dict | None = None,
        on_attempt_start: Callable[[ModelCandidate, bool], object] | None = None,
        on_attempt_finish: Callable[[object, ModelCandidate, dict], None] | None = None,
        on_attempt_skip: Callable[[ModelCandidate, bool, dict], None] | None = None,
    ) -> RouteResult:
        """生图路由：模型是否具备生图能力完全由厂商在调用时决定。

        - 按路由顺序对所有已配置模型调用 ``/images/generations``；
        - 某模型生成失败（不支持生图 / 内容被拒 / 网络或额度异常等）一律切换到下一个模型；
        - 不支持的模型记一条「生图冷却」（独立健康键，不影响该模型继续用于聊天）；
        - 成功模型记入生图成功缓存，后续生图优先复用它。
        """
        attempts: list[dict] = []
        now = self._clock()
        if not self._candidates:
            raise AllModelsExhaustedError(MISSING_CANDIDATES_MESSAGE, attempts)
        opts = options or {}
        preferred = self._image_preferred_key
        steps = self._plan_steps(
            messages,
            opts,
            now,
            ordered=self._ordered_with_preferred(preferred),
            preferred=preferred,
            check_context=False,
            health_key=image_health_key,
            clear_preferred=self._clear_image_preferred,
            skip_probe_reasons=("image_unsupported",),
        )

        for step in steps:
            candidate: ModelCandidate = step["candidate"]
            cache_hit: bool = step["cache_hit"]
            skip: dict | None = step["skip"]
            if skip is not None:
                if cache_hit:
                    self._clear_image_preferred()
                attempts.append(skip)
                self._fire_hook(on_attempt_skip, candidate, cache_hit, skip)
                continue

            lane_cm, acquired = self._acquire_lane(candidate)
            if not acquired:
                waited = self._lanes.wait_seconds if self._lanes is not None else 0
                limit = self._lanes.max_concurrency if self._lanes is not None else 0
                attempt = self._attempt(
                    candidate,
                    "skipped",
                    "busy",
                    f"该模型并发已满（上限 {limit}，等待 {waited:g}s 超时）",
                    0,
                    cache_hit,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_skip, candidate, cache_hit, attempt)
                continue

            handle = None
            started = self._monotonic()
            try:
                handle = self._fire_hook(on_attempt_start, candidate, cache_hit)
                provider = self._image_factory(candidate)
                result = provider.complete_with_options(messages, opts)
            except ProviderError as exc:
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                policy = classify_exception(exc)
                if policy.kind == "unsupported":
                    policy = policy_for_kind("image_unsupported", message=policy.message)
                error_text = policy.message or sanitize_error_text(str(exc))
                rest_until = self._record_image_failure(
                    candidate, policy, error_text, self._clock()
                )
                if cache_hit:
                    self._clear_image_preferred()
                attempt = self._attempt(
                    candidate,
                    "error",
                    policy.kind,
                    error_text,
                    duration_ms,
                    cache_hit,
                    rest_until=rest_until,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                continue
            except Exception as exc:
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                policy = policy_for_kind("unknown", message=str(exc))
                rest_until = self._record_image_failure(
                    candidate, policy, policy.message, self._clock()
                )
                if cache_hit:
                    self._clear_image_preferred()
                attempt = self._attempt(
                    candidate,
                    "error",
                    policy.kind,
                    policy.message,
                    duration_ms,
                    cache_hit,
                    rest_until=rest_until,
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_finish, handle, candidate, attempt)
                continue
            finally:
                self._release_lane(lane_cm)

            duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
            self._record_image_success(candidate, self._clock())
            self._set_image_preferred(candidate.key)
            prompt_tokens = int(result.prompt_tokens or 0)
            completion_tokens = int(result.completion_tokens or 0)
            total_tokens = int(result.total_tokens or 0)
            attempt = self._attempt(candidate, "success", "", "", duration_ms, cache_hit)
            attempt["prompt_tokens"] = prompt_tokens
            attempt["completion_tokens"] = completion_tokens
            attempt["total_tokens"] = total_tokens
            attempts.append(attempt)
            self._fire_hook(on_attempt_finish, handle, candidate, attempt)
            return RouteResult(
                content=result.content,
                provider=candidate.provider,
                provider_name=candidate.provider_name,
                model=result.model or candidate.model,
                finish_reason=result.finish_reason or "stop",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                attempts=attempts,
                failover_count=count_failovers(attempts),
            )

        raise AllModelsExhaustedError(IMAGE_ALL_EXHAUSTED_MESSAGE, attempts)

    # ---------- 查询 ----------

    def snapshot(self) -> dict:
        now = self._clock()
        items: list[dict] = []
        with self._lock:
            states = {key: dict(value) for key, value in self._state.items()}
        for candidate in self._candidates:
            state = states.get(candidate.key, {})
            rest_until = None
            rest_reason = ""
            if self._health is not None:
                rest_until = self._health.rest_until(self._uid(), candidate.key, now=now)
                if rest_until is not None:
                    rest_reason = self._health.describe(self._uid(), candidate.key).rest_reason
            if candidate.free_until is not None and now >= candidate.free_until:
                status = "free_expired"
            elif rest_until is not None:
                status = "resting"
            else:
                status = "available"
            meta = self._meta_for(candidate)
            items.append(
                {
                    "provider": candidate.provider,
                    "provider_name": candidate.provider_name,
                    "model": candidate.model,
                    "billing_type": candidate.billing_type,
                    "billing_type_label": billing_type_label(candidate.billing_type),
                    "status": status,
                    "free_until": candidate.free_until,
                    "context_window": meta.context_window if meta is not None else None,
                    "rest_until": rest_until,
                    "rest_reason": rest_reason,
                    "last_error": state.get("last_error", ""),
                    "last_error_kind": state.get("last_error_kind", ""),
                    "last_used_at": state.get("last_used_at"),
                    "last_success_at": state.get("last_success_at"),
                    "fail_count": int(state.get("fail_count", 0)),
                }
            )
        return {
            "models": items,
            "total": len(items),
            "available": sum(1 for item in items if item["status"] == "available"),
        }

    def list_models(self) -> list[dict]:
        return [
            {
                "id": candidate.model,
                "object": "model",
                "owned_by": candidate.provider,
                "provider_name": candidate.provider_name,
                "billing_type": candidate.billing_type,
                "billing_type_label": billing_type_label(candidate.billing_type),
            }
            for candidate in self._candidates
        ]


def build_router(candidates: list[ModelCandidate], env: Mapping[str, str] | None = None) -> ModelRouter:
    source = env if env is not None else __import__("os").environ
    safety = _env_float(source, "AI_CONTEXT_SAFETY_FACTOR", DEFAULT_SAFETY_FACTOR)
    if safety < 1.0:
        safety = DEFAULT_SAFETY_FACTOR
    return ModelRouter(
        candidates,
        request_timeout=_env_float(source, "AI_CHAT_TIMEOUT_SECONDS", 60.0),
        stream_total_timeout=_env_float(source, "AI_STREAM_TOTAL_TIMEOUT_SECONDS", 600.0),
        context_safety_factor=safety,
        # 档位内路由策略：默认 order（行为不变）；设为 pace 时优先用掉快到期的免费额度。
        strategy=source.get("AI_ROUTING_STRATEGY", "order"),
        # 会话保持：默认 on（复用上次成功缓存）；设为 off/0/false 时每次从头路由。
        session_sticky=str(source.get("AI_SESSION_STICKY", "on")).strip().lower()
        not in ("off", "0", "false", "no"),
        # 长对话档位上限：默认关闭。设置阈值（如 50000）后，超过它的请求只用指定档位以内模型。
        long_context_tokens=source.get("AI_LONG_CONTEXT_TOKENS", "0"),
        long_context_max_tier=source.get("AI_LONG_CONTEXT_MAX_TIER", "paid"),
    )
