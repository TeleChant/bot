"""Installation measurements shared by the host and Telegram."""

import logging
from dataclasses import dataclass, replace
from threading import Event, Lock
from time import monotonic

install_stopping = Event()


def check_install_stop():
    if install_stopping.is_set():
        raise KeyboardInterrupt


STAGES = ("source", "python", "torch", "packages", "check", "model")
ENGINE_STAGES = STAGES[:4]
STALL_SECONDS = 300


def model_percent(downloaded, total, complete=False):
    return min(100 if complete else 99, int(100 * (downloaded or 0) // total))


@dataclass(frozen=True, slots=True)
class InstallProgress:
    step: str
    order: int
    started: float
    overall_started: float
    downloaded: int | None
    total: int | None
    model: str | None
    activity: float
    complete: bool = False

    def stalled(self, now):
        return self.step != "check" and now - self.activity > STALL_SECONDS


class ProgressWarning:
    def __init__(self):
        self.warned = False
        self.lock = Lock()

    def __call__(self):
        with self.lock:
            if self.warned:
                return
            self.warned = True
        logging.warning(
            "Could not report installation progress", extra={"notice": False}
        )


class Installation:
    def __init__(self):
        self.started = monotonic()
        self.backend = None
        self.engine_events = False
        self.engine_done = False
        self.finished = None
        self.failures = {}
        self.current = None
        self.lock = Lock()
        self.warn = ProgressWarning()

    def update(self, step, downloaded=None, total=None, model=None):
        try:
            now = monotonic()
            with self.lock:
                old = self.current
                if old is None or (step, model) != (old.step, old.model):
                    self.current = InstallProgress(
                        step,
                        STAGES.index(step) + 1,
                        now,
                        self.started,
                        downloaded,
                        total,
                        model,
                        now,
                    )
                elif downloaded is not None and downloaded > (old.downloaded or 0):
                    self.current = replace(
                        old,
                        downloaded=downloaded,
                        activity=now,
                    )
                elif old.downloaded is None and downloaded == 0:
                    self.current = replace(old, downloaded=0)
        except Exception:
            self.warn()

    def complete_model(self):
        with self.lock:
            self.current = replace(self.current, complete=True, activity=monotonic())

    def engine_activity(self, now):
        with self.lock:
            if self.current is not None and self.current.step in ENGINE_STAGES:
                self.current = replace(
                    self.current, activity=max(now, self.current.activity)
                )
