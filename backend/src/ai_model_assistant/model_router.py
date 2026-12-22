"""模型路由器：严格按 免费模型 → 积分模型 → 付费模型 顺序尝试，失败/额度耗尽/免费期已过时自动切换并保持上下文。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Mapping

from .providers.base import ChatMessage, Provider, ProviderError
from .providers.openai_compat import OpenAICompatibleProvider
from .providers.registry import ModelCandidate, billing_type_label

FREE_EXPIRED_MESSAGE = "免费期已过"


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
            candidate.capability,
        )
        for candidate in ordered
    )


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


class AllModelsExhaustedError(RuntimeError):
    def __init__(self, message: str, attempts: list[dict]) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.failover_count = count_failovers(attempts)


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


class ModelRouter:
    def __init__(
        self,
        candidates: list[ModelCandidate],
        *,
        provider_factory: Callable[[ModelCandidate], Provider] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.perf_counter,
        request_timeout: float = 60.0,
    ) -> None:
        # 严格遵守计费类型顺序：免费 → 积分 → 付费；同类型内保持传入顺序（由 registry 按优先级排序）
        self._image_candidates = [c for c in candidates if c.capability == "image"]
        self._candidates = sorted((c for c in candidates if c.capability == "chat"), key=lambda candidate: candidate.billing_rank)
        # 保存当前候选手册指纹，供上层在每次请求前校验数据库配置是否已变化
        self.signature = router_signature(candidates)
        self.request_timeout = request_timeout
        self._factory = provider_factory or self._default_factory
        self._clock = clock
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._state: dict[str, dict] = {}
        # 成功缓存：记录最近一次真正成功返回的厂商/模型，下次请求优先使用
        self._preferred_key: str | None = None

    def _default_factory(self, candidate: ModelCandidate) -> Provider:
        return OpenAICompatibleProvider(
            base_url=candidate.base_url,
            api_key=candidate.api_key,
            model=candidate.model,
            timeout=self.request_timeout,
        )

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

    def _ordered_candidates(self) -> list[ModelCandidate]:
        """优先返回缓存中历史成功的候选，其余保持原有「免费 → 积分 → 付费」顺序。"""
        with self._lock:
            preferred = self._preferred_key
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

    # ---------- 状态管理 ----------

    def _get_state(self, key: str) -> dict:
        with self._lock:
            return dict(self._state.get(key, {}))

    def _mark_failure(self, key: str, kind: str, message: str, now: float) -> None:
        """仅记录失败信息用于统计展示；不再设置冷却，失败模型下次仍可被尝试。"""
        with self._lock:
            state = self._state.setdefault(key, {})
            state["last_error"] = message[:500]
            state["last_error_kind"] = kind
            state["last_attempt_at"] = now
            state["fail_count"] = int(state.get("fail_count", 0)) + 1

    def _clear_preferred(self) -> None:
        """从成功缓存中移除当前命中的模型。"""
        with self._lock:
            self._preferred_key = None

    def _mark_success(self, key: str, now: float) -> None:
        with self._lock:
            state = self._state.setdefault(key, {})
            state["last_error"] = ""
            state["last_error_kind"] = ""
            state["last_used_at"] = now
            state["last_success_at"] = now
            state["last_attempt_at"] = now
            state["fail_count"] = 0

    @staticmethod
    def _attempt(
        candidate: ModelCandidate,
        status: str,
        error_kind: str,
        error: str,
        duration_ms: int,
        cache_hit: bool = False,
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

    # ---------- 路由 ----------

    def route(
        self,
        messages: list[ChatMessage],
        *,
        options: dict | None = None,
        on_attempt_start: Callable[[ModelCandidate, bool], object] | None = None,
        on_attempt_finish: Callable[[object, ModelCandidate, dict], None] | None = None,
        on_attempt_skip: Callable[[ModelCandidate, bool, dict], None] | None = None,
    ) -> RouteResult:
        attempts: list[dict] = []
        now = self._clock()
        preferred = self.preferred_key

        for candidate in self._ordered_candidates():
            cache_hit = preferred is not None and candidate.key == preferred

            if candidate.free_until is not None and now >= candidate.free_until:
                # 免费期已过的候选本身不可用；若它是缓存项则清缓存，避免一直命中已过期模型
                if cache_hit:
                    self._clear_preferred()
                attempt = self._attempt(
                    candidate, "skipped", "free_expired", FREE_EXPIRED_MESSAGE, 0, cache_hit
                )
                attempts.append(attempt)
                self._fire_hook(on_attempt_skip, candidate, cache_hit, attempt)
                continue

            # 缓存命中：只调用缓存里的这一个模型，不再逐个试其他候选。
            # 它若失败则清除缓存后继续兜底尝试其余候选（见下方失败分支）。
            handle = self._fire_hook(on_attempt_start, candidate, cache_hit)
            started = self._monotonic()
            try:
                provider = self._factory(candidate)
                result = provider.complete_with_options(messages, options or {})
            except ProviderError as exc:
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                kind = exc.kind or "unknown"
                self._mark_failure(candidate.key, kind, str(exc), self._clock())
                # 缓存的模型失败：立即从缓存移除，后续请求不再固定命中它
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
            with self._lock:
                # 实际成功的厂商/模型写入缓存，后续请求优先复用它
                self._preferred_key = candidate.key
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
            raise AllModelsExhaustedError(
                "尚未配置任何可用的模型渠道，请登录后在「厂商 API Key 配置」中填写你自己的厂商 API Key",
                attempts,
            )
        raise AllModelsExhaustedError(
            "所有已接入的模型（免费 / 积分 / 付费）当前均不可用、额度已耗尽或免费期已过，请稍后重试或检查你自己的模型渠道配置",
            attempts,
        )

    def route_image(self, messages, **hooks) -> RouteResult:
        from .providers.image import ImageProvider

        router = ModelRouter(
            [replace(c, capability="chat") for c in self._image_candidates],
            provider_factory=lambda c: ImageProvider(base_url=c.base_url, api_key=c.api_key, model=c.model, timeout=self.request_timeout),
            clock=self._clock,
            monotonic=self._monotonic,
            request_timeout=self.request_timeout,
        )
        if not self._image_candidates:
            raise AllModelsExhaustedError("尚未配置生图模型，请在模型列表中使用 image:模型名 标记", [])
        try:
            return router.route(messages, **hooks)
        except AllModelsExhaustedError as exc:
            raise AllModelsExhaustedError("所有已配置的生图模型均不可用，请检查渠道配置和调用记录", exc.attempts) from exc

    # ---------- 查询 ----------

    def snapshot(self) -> dict:
        now = self._clock()
        items: list[dict] = []
        with self._lock:
            for candidate in self._candidates:
                state = dict(self._state.get(candidate.key, {}))
                if candidate.free_until is not None and now >= candidate.free_until:
                    status = "free_expired"
                else:
                    status = "available"
                items.append(
                    {
                        "provider": candidate.provider,
                        "provider_name": candidate.provider_name,
                        "model": candidate.model,
                        "billing_type": candidate.billing_type,
                        "billing_type_label": billing_type_label(candidate.billing_type),
                        "status": status,
                        "free_until": candidate.free_until,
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
    return ModelRouter(
        candidates,
        request_timeout=_env_float(source, "AI_CHAT_TIMEOUT_SECONDS", 60.0),
    )
