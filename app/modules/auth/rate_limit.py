import math
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from threading import Lock

RateLimitKey = tuple[str, ...]


class LoginRateLimiter:
    """Ограничитель частоты попыток в памяти одного процесса.

    Используется для входа, регистрации и создания приглашений. Словарь ключей
    ограничен по размеру, устаревшие отметки удаляются, время монотонное.
    """

    def __init__(
        self,
        *,
        max_attempts: int = 5,
        window_seconds: int = 900,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_attempts <= 0 or window_seconds <= 0 or max_entries <= 0:
            raise ValueError("Параметры ограничителя должны быть больше нуля")
        self._default_max_attempts = max_attempts
        self._default_window_seconds = window_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._attempts: OrderedDict[RateLimitKey, deque[float]] = OrderedDict()
        self._lock = Lock()
        self._last_cleanup = clock()

    def _prune_key(
        self,
        key: RateLimitKey,
        now: float,
        window_seconds: int,
    ) -> deque[float] | None:
        timestamps = self._attempts.get(key)
        if timestamps is None:
            return None
        threshold = now - window_seconds
        while timestamps and timestamps[0] <= threshold:
            timestamps.popleft()
        if not timestamps:
            del self._attempts[key]
            return None
        return timestamps

    def _cleanup_expired(self, now: float, window_seconds: int) -> None:
        for key in list(self._attempts):
            self._prune_key(key, now, window_seconds)

    def _cleanup_if_due(self, now: float, window_seconds: int) -> None:
        if now - self._last_cleanup >= window_seconds:
            self._cleanup_expired(now, window_seconds)
            self._last_cleanup = now

    def _resolve(
        self,
        max_attempts: int | None,
        window_seconds: int | None,
    ) -> tuple[int, int]:
        resolved_attempts = self._default_max_attempts if max_attempts is None else max_attempts
        resolved_window = self._default_window_seconds if window_seconds is None else window_seconds
        if resolved_attempts <= 0 or resolved_window <= 0:
            raise ValueError("Параметры ограничителя должны быть больше нуля")
        return resolved_attempts, resolved_window

    def is_allowed(
        self,
        key: RateLimitKey,
        *,
        max_attempts: int | None = None,
        window_seconds: int | None = None,
    ) -> bool:
        resolved_attempts, resolved_window = self._resolve(max_attempts, window_seconds)
        now = self._clock()
        with self._lock:
            self._cleanup_if_due(now, resolved_window)
            timestamps = self._prune_key(key, now, resolved_window)
            return timestamps is None or len(timestamps) < resolved_attempts

    def retry_after_seconds(
        self,
        key: RateLimitKey,
        *,
        max_attempts: int | None = None,
        window_seconds: int | None = None,
    ) -> int:
        resolved_attempts, resolved_window = self._resolve(max_attempts, window_seconds)
        now = self._clock()
        with self._lock:
            self._cleanup_if_due(now, resolved_window)
            timestamps = self._prune_key(key, now, resolved_window)
            if timestamps is None or len(timestamps) < resolved_attempts:
                return 0
            remaining = timestamps[0] + resolved_window - now
            return max(1, math.ceil(remaining))

    def record_attempt(
        self,
        key: RateLimitKey,
        *,
        window_seconds: int | None = None,
    ) -> None:
        _, resolved_window = self._resolve(None, window_seconds)
        now = self._clock()
        with self._lock:
            self._cleanup_if_due(now, resolved_window)
            self._prune_key(key, now, resolved_window)
            if key not in self._attempts and len(self._attempts) >= self._max_entries:
                self._cleanup_expired(now, resolved_window)
                while len(self._attempts) >= self._max_entries:
                    self._attempts.popitem(last=False)
            timestamps = self._attempts.get(key)
            if timestamps is None:
                timestamps = deque()
                self._attempts[key] = timestamps
            else:
                self._attempts.move_to_end(key)
            timestamps.append(now)

    def record_failure(self, key: RateLimitKey, *, window_seconds: int | None = None) -> None:
        self.record_attempt(key, window_seconds=window_seconds)

    def reset(self, key: RateLimitKey) -> None:
        with self._lock:
            self._attempts.pop(key, None)

    def reset_all(self) -> None:
        with self._lock:
            self._attempts.clear()
            self._last_cleanup = self._clock()
