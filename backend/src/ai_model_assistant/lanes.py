"""每 (用户, 候选) 并发通道：限制同时进行的上游调用数，避免瞬时并发打爆免费层 RPM 限额。

名额在等待上限内不可得时，调用方应跳过该候选（attempt 记 ``busy``）而不视为厂商失败。
只在本进程生效；多进程/多实例部署时同一候选的并发上限为各进程之和。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator


class LanePool:
    def __init__(self, max_concurrency: int = 3, wait_seconds: float = 5.0) -> None:
        self.max_concurrency = max(1, int(max_concurrency))
        self.wait_seconds = max(0.0, float(wait_seconds))
        self._lock = threading.Lock()
        self._semaphores: dict[tuple[int, str], threading.BoundedSemaphore] = {}

    def _semaphore(self, user_id: int, key: str) -> threading.BoundedSemaphore:
        pair = (int(user_id), key)
        with self._lock:
            semaphore = self._semaphores.get(pair)
            if semaphore is None:
                semaphore = threading.BoundedSemaphore(self.max_concurrency)
                self._semaphores[pair] = semaphore
            return semaphore

    @contextmanager
    def acquire(self, user_id: int, key: str) -> Iterator[bool]:
        """尝试获取名额：yield True 表示成功（退出上下文时自动释放），False 表示等待超时。"""
        semaphore = self._semaphore(user_id, key)
        if self.wait_seconds <= 0:
            acquired = semaphore.acquire(blocking=False)
        else:
            acquired = semaphore.acquire(timeout=self.wait_seconds)
        if not acquired:
            yield False
            return
        try:
            yield True
        finally:
            semaphore.release()

    def snapshot(self) -> dict[str, int]:
        """供调试/测试：当前已创建的通道数量。"""
        with self._lock:
            return {"lanes": len(self._semaphores)}
