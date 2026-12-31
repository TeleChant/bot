"""Installation measurements shared by the host and Telegram."""

import logging
from dataclasses import dataclass, replace
from threading import Event, Lock, Thread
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
    def __init__(self, log):
        self.started = monotonic()
        self.backend = None
        self.engine_events = False
        self.engine_done = False
        self.finished = None
        self.failures = {}
        self.current = None
        self.last_measurement = None
        self.log = log
        self.lock = Lock()
        self.ending = Event()
        self.warn = ProgressWarning()

    def update(self, step, downloaded=None, total=None, model=None):
        try:
            now = monotonic()
            with self.lock:
                old = self.current
                if old is None or (step, model) != (old.step, old.model):
                    self.last_measurement = downloaded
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
                elif downloaded is not None and downloaded != self.last_measurement:
                    self.last_measurement = downloaded
                    self.current = replace(
                        old,
                        downloaded=max(old.downloaded or 0, downloaded),
                        activity=now,
                    )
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

    def monitor(self):
        old_log = None
        while not self.ending.is_set():
            try:
                try:
                    size = self.log.stat().st_size
                except FileNotFoundError:
                    size = 0
                if old_log is not None and size != old_log:
                    self.engine_activity(monotonic())
                old_log = size
            except OSError:
                self.warn()
            self.ending.wait(2)

    def start(self):
        worker = Thread(target=self.monitor, name="install-progress", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self.warn()
            return None
        return worker
