"""推送接口限流：同 IP 每分钟 ≤ 60 次（内存滑动窗口）。"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable


class RateLimiter:
    """线程安全的滑动窗口限流器。

    allow(key) 返回 (是否放行, 建议重试等待秒数)。被拒绝的请求也计入窗口，
    防止客户端在限流期间持续高频重试。
    """

    def __init__(self, limit: int = 60, window: float = 60.0, clock: Callable[[], float] = time.monotonic):
        if limit < 1 or window <= 0:
            raise ValueError("limit 必须 ≥1 且 window 必须 >0")
        self.limit = limit
        self.window = window
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = self._clock()

    def _sweep(self, now: float) -> None:
        if now - self._last_sweep < self.window:
            return
        cutoff = now - self.window
        stale = [key for key, hits in self._hits.items() if not hits or hits[-1] <= cutoff]
        for key in stale:
            del self._hits[key]
        self._last_sweep = now

    def allow(self, key: str) -> tuple[bool, int]:
        now = self._clock()
        cutoff = now - self.window
        with self._lock:
            self._sweep(now)
            hits = self._hits.get(key)
            if hits is None:
                hits = deque()
                self._hits[key] = hits
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                retry_after = max(1, int(hits[0] + self.window - now + 0.999))
                hits.append(now)
                return False, retry_after
            hits.append(now)
            return True, 0
