"""Track idle time and stop ComfyUI after its work finishes."""

import logging
import time

from app.comfy import state
from app.comfy.api import ComfyError
from app.comfy.comfy_launch import DEFAULT_PORT
from app.comfy.process import (
    active_process_record,
    comfy_queue,
    own_comfy,
    stop_owned_comfy,
)


class IdleTimer:
    """Stop the Bot's own ComfyUI after it has been idle long enough."""

    def __init__(self, minutes):
        self.seconds = minutes * 60
        self.jobs = []
        self.rendering = {}
        self.checked_record = None
        self.extend()

    def extend(self):
        self.deadline = time.monotonic() + self.seconds

    def track(self, job, render):
        self.jobs.append(job)
        self.rendering[job] = render

    def rendered(self, job):
        """Return whether a job only waits until its result is sent."""
        render = self.rendering.get(job)
        return render is not None and render.done()

    def pending_render(self):
        self.pending()
        return sum(not self.rendering.get(job, job).done() for job in self.jobs)

    def pending(self):
        self.jobs = [job for job in self.jobs if not job.done()]
        self.rendering = {
            job: render for job, render in self.rendering.items() if not job.done()
        }
        return len(self.jobs)

    def shows_stop_time(self):
        if self.deadline is None or (saved := active_process_record()) is None:
            return False
        return str(saved.get("port", DEFAULT_PORT)) == state.COMFY_PORT

    def check(self):
        if self.deadline is None:
            if self.checked_record == self.process_record():
                return
            self.extend()
        # 只有確定佇列是空的才算閒置；有工作（含網頁送出的）、沒開或沒回應都重新計時
        if self.pending_render() or comfy_queue() is not False:
            self.extend()
        elif time.monotonic() >= self.deadline:
            self.deadline = None
            self.checked_record = self.process_record()
            try:
                if (saved := own_comfy()) is None:
                    return
                if comfy_queue() is not False:
                    self.extend()
                elif stop_owned_comfy(saved):
                    logging.info("Stopped idle ComfyUI")
            except ComfyError:
                pass  # The stop failure has already been logged.

    @staticmethod
    def process_record():
        if (
            state.COMFY_PROCESS is not None
            and state.COMFY_PROCESS[0] == state.COMFY_STARTED
        ):
            return state.COMFY_PROCESS[:2]
        try:
            record = state.COMFY_STARTED.stat()
        except OSError:
            return None
        return record.st_ino, record.st_mtime_ns, record.st_size
