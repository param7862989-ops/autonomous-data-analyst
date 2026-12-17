from __future__ import annotations

import contextlib
import threading
from typing import Any

import pytest

from app.auth.rate_limit import RateLimiter
from app.errors import RateLimitedError


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_allows_up_to_limit_then_blocks_with_retry_after() -> None:
    limiter = RateLimiter(FakeClock())
    for _ in range(3):
        limiter.hit("b", "k", limit=3, window_seconds=60)
    with pytest.raises(RateLimitedError) as excinfo:
        limiter.hit("b", "k", limit=3, window_seconds=60)
    assert excinfo.value.details == {"retry_after": 60}


def test_window_slides() -> None:
    clock = FakeClock()
    limiter = RateLimiter(clock)
    limiter.hit("b", "k", limit=1, window_seconds=60)
    clock.now += 61
    limiter.hit("b", "k", limit=1, window_seconds=60)  # does not raise


def test_keys_and_buckets_are_independent() -> None:
    limiter = RateLimiter(FakeClock())
    limiter.hit("b", "k1", limit=1, window_seconds=60)
    limiter.hit("b", "k2", limit=1, window_seconds=60)
    limiter.hit("other", "k1", limit=1, window_seconds=60)


def test_check_does_not_record() -> None:
    limiter = RateLimiter(FakeClock())
    for _ in range(5):
        limiter.check("b", "k", limit=1, window_seconds=60)


def test_parallel_attempts_cannot_pass_the_limit_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The check and the count must be one step: otherwise attempts made together all pass.
    limiter = RateLimiter(FakeClock())
    record = limiter.record
    passed: list[str] = []

    def attempt(name: str) -> None:
        with contextlib.suppress(RateLimitedError):
            limiter.hit("b", "k", limit=1, window_seconds=60)
            passed.append(name)

    second = threading.Thread(target=attempt, args=("second",))

    def record_while_another_attempt_arrives(*args: Any, **kwargs: Any) -> None:
        if not second.ident:
            second.start()
            second.join(0.3)  # time enough to get through, unless it has to wait for us
        record(*args, **kwargs)

    monkeypatch.setattr(limiter, "record", record_while_another_attempt_arrives)
    attempt("first")
    second.join()
    assert passed == ["first"]


def test_undo_takes_back_one_attempt() -> None:
    limiter = RateLimiter(FakeClock())
    limiter.hit("b", "k", limit=1, window_seconds=60)
    limiter.undo("b", "k")
    limiter.hit("b", "k", limit=1, window_seconds=60)  # does not raise
    limiter.undo("b", "never seen")  # harmless


def test_pruning_keeps_attempts_that_still_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.rate_limit._MAX_KEYS", 2)
    clock = FakeClock()
    limiter = RateLimiter(clock)
    limiter.hit("daily", "all", limit=1, window_seconds=86_400)
    clock.now += 7_200
    for key in range(5):
        limiter.hit("login", str(key), limit=1, window_seconds=60)
    with pytest.raises(RateLimitedError):
        limiter.hit("daily", "all", limit=1, window_seconds=86_400)
