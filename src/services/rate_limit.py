"""Bounded sliding-window quotas shared by ingress and AI requests."""
from collections import OrderedDict, deque
from threading import Lock
import time


class WindowLimiter:
    def __init__(self, limit: int, seconds: float, *, max_keys: int = 4096, clock=time.monotonic):
        self.limit = limit
        self.seconds = seconds
        self.max_keys = max_keys
        self.clock = clock
        self.buckets = OrderedDict()
        self.lock = Lock()

    def allow(self, key="global") -> bool:
        with self.lock:
            now = self.clock()
            # Reject unseen keys at capacity; never evict an active user's quota.
            while self.buckets:
                oldest, times = next(iter(self.buckets.items()))
                if times[-1] > now - self.seconds:
                    break
                self.buckets.pop(oldest)
            times = self.buckets.get(key)
            if times is None:
                if len(self.buckets) >= self.max_keys:
                    return False
                times = self.buckets[key] = deque()
            while times and times[0] <= now - self.seconds:
                times.popleft()
            if len(times) >= self.limit:
                return False
            times.append(now)
            self.buckets.move_to_end(key)
            return True
