import time
from collections import OrderedDict, deque
from collections.abc import Callable
from threading import Lock


class LoginRateLimiter:
    """Ограничитель попыток входа, работающий в памяти одного процесса."""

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
        self._attempts: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
        self._lock = Lock()
        self._last_cleanup = clock()

    def _prune_key(
        self,
        key: tuple[str, str],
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

    def is_allowed(
        self,
        key: tuple[str, str],
        *,
        max_attempts: int | None = None,
        window_seconds: int | None = None,
    ) -> bool:
        max_attempts = self._default_max_attempts if max_attempts is None else max_attempts
        window_seconds = self._default_window_seconds if window_seconds is None else window_seconds
        now = self._clock()
        with self._lock:
            self._cleanup_if_due(now, window_seconds)
            timestamps = self._prune_key(key, now, window_seconds)
            return timestamps is None or len(timestamps) < max_attempts

    def record_failure(self, key: tuple[str, str], *, window_seconds: int | None = None) -> None:
        window_seconds = self._default_window_seconds if window_seconds is None else window_seconds
        now = self._clock()
        with self._lock:
            self._cleanup_if_due(now, window_seconds)
            self._prune_key(key, now, window_seconds)
            if key not in self._attempts and len(self._attempts) >= self._max_entries:
                self._cleanup_expired(now, window_seconds)
                while len(self._attempts) >= self._max_entries:
                    self._attempts.popitem(last=False)
            timestamps = self._attempts.get(key)
            if timestamps is None:
                timestamps = deque()
                self._attempts[key] = timestamps
            else:
                self._attempts.move_to_end(key)
            timestamps.append(now)

    def reset(self, key: tuple[str, str]) -> None:
        with self._lock:
            self._attempts.pop(key, None)

    def reset_all(self) -> None:
        with self._lock:
            self._attempts.clear()
            self._last_cleanup = self._clock()
