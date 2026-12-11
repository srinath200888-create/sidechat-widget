"""Thread-safe bounded LRU/TTL caches and rate limiter for high-concurrency SideChat serving."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Callable, Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")


class MemoryCache(Generic[K, V]):
    """Thread-safe bounded LRU cache with optional per-entry TTL."""

    def __init__(self, max_items: int = 256, ttl_seconds: float | None = None) -> None:
        self.max_items = max(1, int(max_items))
        self.ttl_seconds = ttl_seconds
        self._lock = threading.RLock()
        self._store: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: K) -> V | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self.misses += 1
                return None
            expires_at, val = entry
            if self.ttl_seconds is not None and now >= expires_at:
                self._store.pop(key, None)
                self.misses += 1
                return None
            self._store.move_to_end(key)
            self.hits += 1
            return val

    def set(self, key: K, value: V) -> V:
        expires_at = (time.monotonic() + self.ttl_seconds) if self.ttl_seconds is not None else 0.0
        with self._lock:
            self._store[key] = (expires_at, value)
            self._store.move_to_end(key)
            while len(self._store) > self.max_items:
                self._store.popitem(last=False)
        return value

    def invalidate(self, predicate: Callable[[K], bool] | None = None) -> int:
        with self._lock:
            if predicate is None:
                count = len(self._store)
                self._store.clear()
                return count
            keys = [k for k in self._store if predicate(k)]
            for k in keys:
                self._store.pop(k, None)
            return len(keys)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"items": len(self._store), "max_items": self.max_items, "hits": self.hits, "misses": self.misses}


class RateLimiter:
    """Memory-bounded per-client token-bucket rate limiter (requests per minute)."""

    def __init__(self, rpm: int = 120, burst: int | None = None, max_clients: int = 10000) -> None:
        self.rpm = max(0, int(rpm))
        self.capacity = float(burst if burst is not None else max(5, self.rpm // 4 or 1))
        self.refill_per_sec = self.rpm / 60.0 if self.rpm > 0 else 0.0
        self.max_clients = max(100, int(max_clients))
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def allow(self, key: str) -> tuple[bool, int]:
        if self.rpm <= 0:
            return True, 0
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + max(0.0, now - last) * self.refill_per_sec)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                self._buckets.move_to_end(key)
                while len(self._buckets) > self.max_clients:
                    self._buckets.popitem(last=False)
                return True, 0
            retry_after = max(1, int((1.0 - tokens) / self.refill_per_sec) + 1)
            self._buckets[key] = (tokens, now)
            return False, retry_after
