"""模型路由器：严格按 免费模型 → 积分模型 → 付费模型 顺序尝试，失败/额度耗尽/免费期已过时自动切换并保持上下文。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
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
        exhausted_cooldown: float = 1800.0,
        rate_limit_cooldown: float = 60.0,
        error_cooldown: float = 15.0,
    ) -> None:
        # 严格遵守计费类型顺序：免费 → 积分 → 付费；同类型内保持传入顺序（由 registry 按优先级排序）
        self._candidates = sorted(candidates, key=lambda candidate: candidate.billing_rank)
        # 保存当前候选手册指纹，供上层在每次请求前校验数据库配置是否已变化
        self.signature = router_signature(self._candidates)
        self._factory = provider_factory or self._default_factory
        self._clock = clock
        self._monotonic = monotonic
        self.exhausted_cooldown = exhausted_cooldown
        self.rate_limit_cooldown = rate_limit_cooldown
        self.error_cooldown = error_cooldown
        self._lock = threading.Lock()
        self._state: dict[str, dict] = {}

    @staticmethod
    def _default_factory(candidate: ModelCandidate) -> Provider:
        return OpenAICompatibleProvider(
            base_url=candidate.base_url,
            api_key=candidate.api_key,
            model=candidate.model,
        )

    # ---------- 状态管理 ----------

    def _get_state(self, key: str) -> dict:
        with self._lock:
            return dict(self._state.get(key, {}))

    def _mark_failure(self, key: str, kind: str, message: str, now: float, cooldown: float) -> None:
        with self._lock:
            state = self._state.setdefault(key, {})
            state["cooldown_until"] = now + cooldown
            state["last_error"] = message[:500]
            state["last_error_kind"] = kind
            state["last_attempt_at"] = now
            state["fail_count"] = int(state.get("fail_count", 0)) + 1

    def _mark_success(self, key: str, now: float) -> None:
        with self._lock:
            state = self._state.setdefault(key, {})
            state["cooldown_until"] = 0.0
            state["last_error"] = ""
            state["last_error_kind"] = ""
            state["last_used_at"] = now
            state["last_success_at"] = now
            state["last_attempt_at"] = now
            state["fail_count"] = 0

    def _cooldown_for(self, error: ProviderError) -> float:
        kind = error.kind or "unknown"
        if kind == "rate_limit":
            if error.retry_after is not None and error.retry_after > 0:
                return float(error.retry_after)
            return self.rate_limit_cooldown
        if kind in {"quota", "auth"}:
            return self.exhausted_cooldown
        return self.error_cooldown

    @staticmethod
    def _attempt(
        candidate: ModelCandidate,
        status: str,
        error_kind: str,
        error: str,
        duration_ms: int,
    ) -> dict:
        return {
            "provider": candidate.provider,
            "provider_name": candidate.provider_name,
            "model": candidate.model,
            "status": status,
            "error_kind": error_kind,
            "error": error[:300],
            "duration_ms": duration_ms,
        }

    # ---------- 路由 ----------

    def route(self, messages: list[ChatMessage]) -> RouteResult:
        attempts: list[dict] = []
        now = self._clock()

        for candidate in self._candidates:
            state = self._get_state(candidate.key)

            if candidate.free_until is not None and now >= candidate.free_until:
                attempts.append(
                    self._attempt(candidate, "skipped", "free_expired", FREE_EXPIRED_MESSAGE, 0)
                )
                continue

            cooldown_until = float(state.get("cooldown_until") or 0.0)
            if cooldown_until > now:
                message = state.get("last_error") or "模型冷却中"
                kind = state.get("last_error_kind") or "cooldown"
                attempts.append(self._attempt(candidate, "skipped", "cooldown", message, 0))
                continue

            started = self._monotonic()
            try:
                provider = self._factory(candidate)
                result = provider.complete(messages)
            except ProviderError as exc:
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                kind = exc.kind or "unknown"
                cooldown = self._cooldown_for(exc)
                self._mark_failure(candidate.key, kind, str(exc), self._clock(), cooldown)
                attempts.append(self._attempt(candidate, "error", kind, str(exc), duration_ms))
                continue
            except Exception as exc:  # 防御性处理：单个渠道的意外异常不影响切换
                duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
                self._mark_failure(candidate.key, "unexpected", str(exc), self._clock(), self.error_cooldown)
                attempts.append(self._attempt(candidate, "error", "unexpected", str(exc), duration_ms))
                continue

            duration_ms = max(0, int(round((self._monotonic() - started) * 1000)))
            self._mark_success(candidate.key, self._clock())
            attempts.append(self._attempt(candidate, "success", "", "", duration_ms))
            return RouteResult(
                content=result.content,
                provider=candidate.provider,
                provider_name=candidate.provider_name,
                model=result.model or candidate.model,
                finish_reason=result.finish_reason or "stop",
                prompt_tokens=int(result.prompt_tokens or 0),
                completion_tokens=int(result.completion_tokens or 0),
                total_tokens=int(result.total_tokens or 0),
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

    # ---------- 查询 ----------

    def snapshot(self) -> dict:
        now = self._clock()
        items: list[dict] = []
        with self._lock:
            for candidate in self._candidates:
                state = dict(self._state.get(candidate.key, {}))
                cooldown_until = float(state.get("cooldown_until") or 0.0)
                if candidate.free_until is not None and now >= candidate.free_until:
                    status = "free_expired"
                elif cooldown_until > now:
                    status = "cooldown"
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
                        "cooldown_until": cooldown_until if cooldown_until > now else None,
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
        exhausted_cooldown=_env_float(source, "AI_EXHAUSTED_COOLDOWN_SECONDS", 1800.0),
        rate_limit_cooldown=_env_float(source, "AI_RATE_LIMIT_COOLDOWN_SECONDS", 60.0),
        error_cooldown=_env_float(source, "AI_ERROR_COOLDOWN_SECONDS", 15.0),
    )
