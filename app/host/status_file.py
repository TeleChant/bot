"""Exchange the terminal status between the Bot and its read-only viewers."""

import json
import logging
import math
import os
import re
import stat
import threading
from contextlib import contextmanager
from dataclasses import asdict
from operator import itemgetter
from time import monotonic

from app.host.mascot import character_by_id
from app.host.status_screen import View
from app.setup.assets import BUILTIN_MODELS
from app.setup.install_progress import STAGES, InstallProgress
from app.status import STATES, Snapshot
from app.storage.files import write_file
from app.translations import CATALOGS

FILE = "status.local"
VERSION = 1
WARNING_LENGTH = 2000


def account(name):
    return isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}", name)


def record(view, names):
    snapshot = view.snapshot
    value = dict(
        version=VERSION,
        pid=os.getpid(),
        state=snapshot.state,
        started=snapshot.started,
        share=snapshot.share,
        finished=snapshot.finished,
        jobs=view.jobs,
        retained=view.retained,
        running=view.running,
        reason=snapshot.reason if snapshot.reason in CATALOGS["en"] else None,
        warning=view.warning and (view.warning[0], view.warning[1][:WARNING_LENGTH]),
        language=view.language,
        name=view.name if account(view.name) else None,
        character=view.character.id,
    )
    if snapshot.state == "download" and snapshot.item in names:
        value["download"] = names[snapshot.item]
    if snapshot.installation is not None:
        value["installation"] = asdict(snapshot.installation)
    return value


@contextmanager
def publish_status(path, screen):
    ending = threading.Event()

    def publish():
        previous, updated, warned = None, -math.inf, False
        while True:
            stopped, now = ending.is_set(), monotonic()
            try:
                value = record(screen.sample(), screen.download_names)
                if stopped or value != previous or now - updated >= 5:
                    write_file(
                        path,
                        lambda file: json.dump(
                            dict(value, updated=now, stopped=stopped), file
                        ),
                    )
                    previous, updated = value, now
            except Exception as error:
                if not warned:
                    warned = True
                    logging.warning(
                        "Could not write Bot status (%s)",
                        type(error).__name__,
                        extra={"notice": False},
                    )
            if stopped:
                return
            ending.wait(max(0, now + 1 - monotonic()))

    worker = threading.Thread(target=publish, name="bot-status", daemon=True)
    worker.start()
    try:
        yield
    finally:
        ending.set()
        worker.join(1.3)


def read_installation(data):
    if not isinstance(data, dict):
        return None
    try:
        progress = InstallProgress(**data)
        if (
            progress.order == STAGES.index(progress.step) + 1
            and 0
            <= progress.overall_started
            <= progress.started
            <= progress.activity
            < math.inf
            and all(
                number is None or (type(number) is int and number >= 0)
                for number in (progress.downloaded, progress.total)
            )
            and (
                progress.model is None
                if progress.step != "model"
                else progress.model in BUILTIN_MODELS
            )
        ):
            return progress
    except (TypeError, ValueError):
        pass
    return None


def read_status(path, fallback):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        version, _, language, state, choice = itemgetter(
            "version", "pid", "language", "state", "character"
        )(data)
        if (
            version != VERSION
            or language not in CATALOGS
            or state not in STATES
            or not (character := character_by_id(choice))
        ):
            raise ValueError
        now = monotonic()
        age, share = now - float(data["updated"]), data["share"]
        item, name, reason = data.get("download"), data["name"], data["reason"]
        expires, message = data["warning"] if data["warning"] is not None else (0, None)
        if any(
            text is not None and not text.isprintable()
            for text in (item, name, reason, message)
        ):
            raise ValueError
        snapshot = Snapshot(
            state,
            float(data["started"]),
            item,
            None if share is None else float(share),
            int(data["finished"]),
            reason,
            read_installation(data.get("installation")),
        )
        if not 0 <= snapshot.started < math.inf or not 0 <= (snapshot.share or 0) <= 1:
            raise ValueError
        warning = (
            (float(expires), message) if message and now < float(expires) else None
        )
        running, jobs = data["running"], int(data["jobs"])
        if not math.isfinite(age):
            raise ValueError
        if data["stopped"] or not 0 <= age <= 15:
            return View(language, message="stopped")
        return View(
            language,
            snapshot,
            character,
            running,
            jobs,
            warning,
            name,
            retained=int(data.get("retained", 0)),
        )
    except FileNotFoundError:
        return View(
            fallback, message="unreadable" if path.parent.is_dir() else "stopped"
        )
    except Exception:
        return View(fallback, message="unreadable")
