"""The status drawing and the few Bot details that can appear on it."""

import math
from functools import lru_cache
from time import monotonic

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
from app.host.live import Timed, pad, split_line, text_page, width
from app.host.playback import Actions, HEIGHT, PICTURE, Playback, WIDTH
from app.paths import ASSETS
from app.status import status
from app.translations import translate

ACTIONS = ASSETS / "host" / "actions"


def shorten(text, columns, *, words=False):
    if width(text) <= columns:
        return text
    line, _ = split_line(text, columns - width("…"), words=words)
    return line + "…"


def finished(language, count):
    return translate(language, "host_status_finished", count=count) if count else ""


def status_lines(language, snapshot, running, jobs, now, download_names, columns=None):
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
        note = tr("stop_wait" if jobs else "stop_exit")
    elif state in ("paint", "download"):
        share = round(100 * (snapshot.share or 0))
        item = download_names.get(snapshot.item) if state == "download" else None
        text = (
            tr("download_item", name=item, percent=share)
            if item
            else tr(state, percent=share)
        )
    else:
        text = tr(state)
    if jobs and state != "stop":
        text += " · " + tr("queue", count=jobs)
    if columns is not None and state in ("idle", "done"):
        note = finished(language, snapshot.finished)
    elif state in ("download", "fix"):
        note = tr("keep_open")
    return text, note, shade


class StatusScreen:
    def __init__(self, name, language, data, counts, download_names):
        self.language, self.data = language, data
        self.counts, self.download_names = counts, download_names
        self.running = translate(language, "host_status_running", name=f"@{name}")
        self.keys = translate(language, "host_status_keys")
        self.character = self.player = self.picture = None

    drawing = staticmethod(run_log.drawing)

    def watch(self):
        snapshot = status.now()
        self.inputs = (
            snapshot,
            current_actor(self.data).character,
            *self.counts(snapshot.state),
            run_log.recent_warning(),
        )
        return self.inputs

    def resume(self):
        if self.player is not None:
            self.player.last = None

    def select(self, character):
        self.character = character
        self.player = self.picture = None
        if (actions := Actions.load(ACTIONS / f"{character.id}.xz")) is None:
            return
        self.player = Playback(actions)
        pixels, palette = actions.pixels, actions.colors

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

        self.picture = picture

    def __call__(self, seconds, columns, rows):
        snapshot, character, running, jobs, warning = self.inputs
        now = monotonic()
        until = math.inf
        if snapshot.state == "offline":
            until = snapshot.started + int(now - snapshot.started) + 1
        if columns < WIDTH or rows < HEIGHT // 2 + 4:
            self.resume()  # Return to the current activity when there is room again.
            frame = None
        else:
            frame = self.animation(snapshot, character, now)
        if frame is None:
            text, note, _ = status_lines(
                self.language, snapshot, running, jobs, now, self.download_names
            )
            if warning:
                until = min(until, warning[0])
            lines = text_page(
                (
                    text,
                    note,
                    warning[1] if warning else "",
                    finished(self.language, snapshot.finished),
                    self.keys,
                    self.running,
                ),
                columns,
                rows,
                words=self.language == "en",
            )
            return Timed(lines, seconds + until - now)
        return self.draw(seconds, columns, now, min(until, frame.until), frame)

    def animation(self, snapshot, character, now):
        switching = character is not self.character
        frame = (
            self.player.frame(snapshot, now, leave=switching) if self.player else None
        )
        if frame is None and switching:
            self.select(character)
            if self.player is not None:
                frame = self.player.frame(snapshot, now)
        return frame

    def draw(self, seconds, columns, now, until, frame):
        snapshot, _, running, jobs, warning = self.inputs
        try:
            speech = translate(
                self.language, f"host_{self.character.kind}_status_{frame.state}"
            )
        except KeyError:
            speech = ""
        columns = min(columns - 1, 100)
        room = columns - 4
        text, note, ink = status_lines(
            self.language, snapshot, running, jobs, now, self.download_names, room
        )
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
            self.running,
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
        picture = self.picture(frame.picture)[columns >= WIDTH]
        return Timed([*picture, *box], seconds + until - now)
