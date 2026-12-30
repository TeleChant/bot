"""In-memory status shared by the Bot and its workers."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from threading import get_ident
from time import monotonic

_PRIORITY = {
    "send": 0,
    "start": 1,
    "paint": 2,
    "detail": 2,
    "notes": 2,
    "fix": 3,
    "download": 3,
}

STATES = {*_PRIORITY, "idle", "done", "failed", "offline", "stop"}


@dataclass(frozen=True, slots=True)
class Snapshot:
    state: str
    started: float
    item: str | None = None
    share: float | None = None
    finished: int = 0
    reason: str | None = None


class Status:
    def __init__(self):
        self._idle = Snapshot("idle", monotonic())
        self._active = {}
        self._images = 0
        # A new scope changes this marker even when two monotonic readings are equal.
        self._last_start = None
        self._outcome = None
        self._offline = None
        self._stop = None

    @contextmanager
    def doing(self, state, item=None):
        """Report work in this thread. For item, pass only a built-in Asset name."""
        thread = get_ident()
        previous = self._active.get(thread)
        work = Snapshot(state, monotonic(), item)
        self._last_start = object()
        self._active[thread] = work
        try:
            yield
        finally:
            if previous is None:
                del self._active[thread]
            else:
                self._active[thread] = previous

    def detail(self):
        thread = get_ident()
        work = self._active.get(thread)
        if work is not None and work.state == "paint":
            self._active[thread] = Snapshot("detail", monotonic(), work.item)

    def progress(self, done, total):
        thread = get_ident()
        work = self._active.get(thread)
        if work is not None and total > 0:
            share = min(max(done / total, 0), 1)
            self._active[thread] = replace(work, share=share)

    def delivered(self):
        """Count one photo sent by the Bot's delivery worker."""
        self._images += 1

    def finished(self):
        self._outcome = Snapshot("done", monotonic()), self._last_start

    def failed(self, reason=None):
        """Pass a translation key only. Use a generic key if the error has values."""
        self._outcome = Snapshot("failed", monotonic(), reason=reason), self._last_start

    def offline(self, disconnected):
        if not disconnected:
            self._offline = None
        elif self._offline is None:
            self._offline = Snapshot("offline", monotonic())

    def stopping(self):
        if self._stop is None:
            self._stop = Snapshot("stop", monotonic())

    def now(self):
        now = monotonic()
        current, offline, outcome = self._stop, self._offline, self._outcome
        if current is None and offline is not None and now - offline.started >= 10:
            current = offline
        active = max(
            self._active.copy().values(),
            key=lambda work: (_PRIORITY[work.state], work.started),
            default=self._idle,
        )
        if current is None and outcome is not None and active is self._idle:
            result, last_start = outcome
            lifetime = 8 if result.state == "failed" else 3
            if self._last_start is not last_start:
                lifetime = 1.5
            if now - result.started < lifetime:
                current = result
        if current is None:
            current = active
        return replace(current, finished=self._images)


status = Status()
