"""The status drawing and the few Bot details that can appear on it."""

import math
from dataclasses import dataclass, replace
from functools import lru_cache
from time import monotonic, time

from app.host import run_log
from app.host.host_screen import (
    GRAY,
    GREEN,
    RED,
    VIOLET,
    YELLOW,
    color,
    current_actor,
    dialogue_box,
    halves,
)
from app.host.mascot import Character
from app.host.live import Timed, pad, shorten, split_line, text_page, width
from app.host.playback import Actions, Changes, Frame, HEIGHT, PICTURE, Playback, WIDTH
from app.paths import ASSETS, command
from app.setup.install_progress import model_percent
from app.status import Snapshot, status
from app.translations import DEFAULT_LANGUAGE, translate

ACTIONS = ASSETS / "host" / "actions"
CHANGE = ASSETS / "host" / "change.xz"


def picture_renderer(pixels, palette):
    @lru_cache(maxsize=96)
    def picture(number):
        start = number * PICTURE
        grid = [
            [palette[value] for value in pixels[offset : offset + WIDTH]]
            for offset in range(start, start + PICTURE, WIDTH)
        ]
        left = halves([row[:-1] for row in grid])
        right = halves([row[-1:] for row in grid])
        return left, [[(1, line), (WIDTH, edge)] for line, edge in zip(left, right)]

    return picture


class Changing:
    def __init__(self, sheet, old, new):
        self.clips = sheet.between(old, new)
        self.goal = new.id
        self.pixels, self.interval = sheet.pixels, sheet.interval
        self.end = -math.inf

    def frame(self, character, now):
        if character.id != self.goal:
            self.clips = iter(())
        if now >= self.end:
            clip = next(self.clips, None)
            if clip is None:
                return None
            self.pictures, palette = clip
            self.picture = picture_renderer(self.pixels, palette)
            duration = len(self.pictures) * self.interval
            self.began, self.end, self.wall_end = now, now + duration, time() + duration
        index = min(
            int((now - self.began) / self.interval + 1e-9), len(self.pictures) - 1
        )
        until = self.began + (index + 1) * self.interval
        return Frame("", "change", index, self.pictures[index], until)

    def expired(self):
        return monotonic() >= self.end or time() >= self.wall_end


def finished(language, count):
    return translate(language, "host_status_finished", count=count) if count else ""


def status_lines(
    language, snapshot, running, jobs, now, download_names, columns=None, *, retained=0
):
    state = snapshot.state

    def tr(key, **values):
        return translate(language, "host_status_" + key, **values)

    shade, note = None, ""
    if state == "idle":
        text = tr("setup" if running is None else "on" if running else "off")
    elif state == "done":
        shade, text = GREEN, tr("done")
    elif state == "failed":
        shade, text = RED, tr("failed")
        if snapshot.reason is not None:
            try:
                note = " ".join(translate(language, snapshot.reason).split())
            except (KeyError, IndexError, ValueError, AttributeError):
                pass
        if not note:
            note = tr("failed_help")
        elif columns is None:
            note += " " + tr("failed_help")
        if columns is not None and width(note) > columns:
            prefix = text + " · "
            words = language == "en"
            first, rest = split_line(note, columns - width(prefix), words=words)
            text = prefix + first if first else text
            return text, shorten(rest, columns, words=words), shade
    elif state == "offline":
        shade, note = RED, tr("offline_help")
        seconds = max(0, int(now - snapshot.started))
        text = tr("offline", time=f"{seconds // 60}:{seconds % 60:02}")
    elif state == "stop":
        shade, text = YELLOW, tr("stop", count=jobs)
        if retained:
            text += " · " + tr("stop_retained", count=retained)
        note = tr(
            "stop_telegram"
            if snapshot.reason == "host_status_stop_telegram"
            else "stop_wait" if jobs else "stop_exit"
        )
    elif state in ("paint", "download"):
        share = round(100 * (snapshot.share or 0))
        item = None
        if state == "download":
            progress = snapshot.installation
            share = (
                model_percent(progress.downloaded, progress.total, progress.complete)
                if progress and progress.step == "model" and progress.total
                else model_percent(snapshot.share, 1)
            )
            item = (
                snapshot.item
                if download_names is None
                else download_names.get(snapshot.item)
            )
        text = (
            tr("download_item", name=item, percent=share)
            if item
            else tr(state, percent=share)
        )
    elif (
        state == "fix"
        and snapshot.installation
        and snapshot.installation.step != "model"
    ):
        progress = snapshot.installation
        seconds = max(0, int(now - progress.started))
        elapsed = (
            tr("install_minutes", count=seconds // 60)
            if seconds >= 60
            else tr("install_seconds", count=seconds)
        )
        text = tr("install_" + progress.step) + " · " + elapsed
    else:
        text = tr(state)
    if jobs and state != "stop":
        text += " · " + tr("queue", count=jobs)
    if columns is not None and state in ("idle", "done"):
        note = finished(language, snapshot.finished)
    elif state in ("download", "fix"):
        note = tr("keep_open")
    return text, note, shade


@dataclass(frozen=True)
class View:
    language: str
    snapshot: Snapshot | None = None
    character: Character | None = None
    running: bool | None = None
    jobs: int = 0
    warning: tuple[float, str] | None = None
    name: str | None = None
    message: str = ""
    retained: int = 0


class StatusScreen:
    def __init__(
        self,
        name=None,
        language=DEFAULT_LANGUAGE,
        data=None,
        counts=None,
        download_names=None,
        *,
        source=None,
    ):
        self.data, self.counts = data, counts
        self.download_names = download_names or {}
        self.identity = lambda: (name, language)
        self.source = source
        self.stop_reason = lambda: None
        self.retained = lambda: 0
        self.character = self.player = self.picture = self.change = None

    def drawing(self, shown):
        if not shown:
            self.select(None)
        if self.source is None:
            run_log.drawing(shown)

    def sample(self):
        snapshot = status.now()
        if snapshot.state == "stop":
            snapshot = replace(snapshot, reason=self.stop_reason())
        name, language = self.identity()
        return View(
            language,
            snapshot,
            current_actor(self.data).character,
            *self.counts(snapshot.state),
            run_log.recent_warning(),
            name,
            retained=self.retained() if snapshot.state == "stop" else 0,
        )

    def watch(self):
        self.view = self.source() if self.source else self.sample()
        self.language = self.view.language
        self.running = (
            translate(self.language, "host_status_running", name=f"@{self.view.name}")
            if self.view.name
            else ""
        )
        key = "host_watch_keys" if self.source else "host_status_keys"
        if (
            not self.source
            and self.view.snapshot
            and self.view.snapshot.state == "stop"
        ):
            key = "host_status_stop_keys"
        self.keys = translate(self.language, key)
        return self.view

    def text(self, now):
        snapshot, warning = self.view.snapshot, self.view.warning
        if snapshot is None:
            return (
                translate(self.language, "host_watch_" + self.view.message),
                translate(self.language, "host_watch_start", command=command()),
            )
        text, note, _ = self.details(now)
        return (
            text,
            note,
            warning[1] if warning else "",
            finished(self.language, snapshot.finished),
        )

    def resume(self):
        if self.player is not None:
            self.player.last = None
        if self.change is not None and self.change.expired():
            self.select(None)

    def select(self, character):
        self.character = character
        self.player = self.picture = self.change = None
        if character and (actions := Actions.load(ACTIONS / f"{character.id}.xz")):
            self.player = Playback(actions)
            self.picture = picture_renderer(actions.pixels, actions.colors)

    def __call__(self, seconds, columns, rows):
        try:
            return self.frame(seconds, columns, rows)
        except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError):
            if self.source is None:
                raise
            self.view = View(self.language, message="unreadable")
            return self.frame(seconds, columns, rows)

    def frame(self, seconds, columns, rows):
        snapshot, character, warning = (
            self.view.snapshot,
            self.view.character,
            self.view.warning,
        )
        if snapshot is None:
            self.select(None)
            return Timed(text_page((*self.text(0), self.keys), columns, rows), math.inf)
        now = monotonic()
        until = math.inf
        if snapshot.state == "offline":
            until = snapshot.started + int(now - snapshot.started) + 1
        elif snapshot.state == "fix" and snapshot.installation:
            started = snapshot.installation.started
            elapsed = max(0, now - started)
            unit = 60 if elapsed >= 60 else 1
            until = started + (int(elapsed // unit) + 1) * unit
        if columns < WIDTH or rows < HEIGHT // 2 + 4:
            if self.change is not None or character is not self.character:
                self.select(None)
            self.resume()  # Return to the current activity when there is room again.
            frame = None
        else:
            frame = self.animation(snapshot, character, now) if character else None
        if frame is None:
            if warning:
                until = min(until, warning[0])
            lines = text_page((*self.text(now), self.keys, self.running), columns, rows)
            return Timed(lines, seconds + until - now)
        return self.draw(seconds, columns, now, min(until, frame.until), frame)

    def animation(self, snapshot, character, now):
        if snapshot.state == "send":  # The picture stays done while it is sent.
            snapshot = replace(snapshot, state="paint", share=1)
        stopping = snapshot.state == "stop"
        if self.change is None:
            old = self.character
            if old is not None and old.id == character.id:
                return self.player.frame(snapshot, now) if self.player else None
            if (
                not stopping
                and self.player is not None
                and not self.player.interrupted(now)
            ):
                if (frame := self.player.frame(snapshot, now, leave=True)) is not None:
                    return frame
                if old.kind != character.kind or old.kind == "girl":
                    if (sheet := Changes.load(CHANGE)) is not None:
                        self.change = Changing(sheet, old, character)
        if self.change is not None and not stopping:
            try:
                if (frame := self.change.frame(character, now)) is not None:
                    return frame
            except (ArithmeticError, LookupError, TypeError, ValueError):
                pass  # An unusable change clip should not hide the status screen.
        self.select(character)
        return self.player.frame(snapshot, now) if self.player else None

    def details(self, now, columns=None):
        view = self.view
        return status_lines(
            view.language,
            view.snapshot,
            view.running,
            view.jobs,
            now,
            None if self.source else self.download_names,
            columns,
            retained=view.retained,
        )

    def draw(self, seconds, columns, now, until, frame):
        view = self.view
        warning = view.warning
        speech = ""
        if self.change is None:
            try:
                speech = translate(
                    self.language, f"host_{self.character.kind}_status_{frame.state}"
                )
            except KeyError:
                pass
        columns = min(columns - 1, 100)
        room = columns - 4
        text, note, ink = self.details(now, room)
        hint = None if ink in (RED, YELLOW) else GRAY
        if warning is not None and hint is not None:  # 24 lines leave no room above.
            expires, note = warning
            hint, until = YELLOW, min(until, expires)
        shade = ink or VIOLET
        top, bottom = dialogue_box(
            columns,
            shade,
            speech,
            f"{self.running}   {self.keys}",
            self.keys if self.source else self.running,
            voice=RED if ink == RED else YELLOW,
        )
        side = color("│", shade)

        def row(text, tint):
            middle = pad(" " + shorten(text, room), columns - 2)
            return [
                (1, side),
                (2, color(middle, tint) if tint else middle),
                (columns, side),
            ]

        box = [
            top,
            row(text, ink),
            row(note, hint),
            bottom,
        ]
        render = self.change.picture if self.change is not None else self.picture
        picture = render(frame.picture)[columns >= WIDTH]
        return Timed([*picture, *box], seconds + until - now)
