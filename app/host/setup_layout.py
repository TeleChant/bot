"""Small terminal drawing helpers for setup pages."""

import math
from functools import lru_cache
from threading import Event
from time import monotonic
from types import SimpleNamespace

from app.host.host_screen import color, halves
from app.host.live import (
    Timed,
    clusters,
    fitting_groups,
    shorten,
    terminal_size,
    text_page,
    width,
)
from app.host.playback import Actions, PICTURE, Playback, WIDTH
from app.paths import ASSETS

COLUMNS, ROWS = 80, 24
SMALL_COLUMNS, SMALL_ROWS = 40, 10  # A smaller window only asks for more room.
FOREGROUND = (236, 238, 250)
SECONDARY = (174, 183, 215)
ACCENT = (140, 235, 245)
GOLD = (255, 214, 92)
ERROR = (255, 150, 150)
SUCCESS = (105, 235, 192)
RULE = (89, 96, 129)
PEOPLE = ASSETS / "host" / "people"


def tail(text, columns):
    if width(text) <= columns:
        return text
    if columns <= 1:
        return shorten(text, columns)
    groups = list(clusters(text))
    count = fitting_groups(reversed(groups), columns - 1)
    return "…" + "".join(groups[len(groups) - count :])


def meter(pixels, x, y, step):
    for index in range(5):
        for column in (x + 3 * index, x + 3 * index + 1):
            pixels[column, y] = ACCENT if index < step else RULE


def header(pixels, runs, x, row, step, title):
    meter(pixels, x, row * 2 + 1, step)
    runs.append((x + 17, row, title, SECONDARY))


def hints(runs, x, row, pairs):
    for key, description in pairs:
        runs.extend(
            [(x, row, key, ACCENT), (x + width(key) + 1, row, description, SECONDARY)]
        )
        x += width(key) + width(description) + 4


def option(pixels, runs, row, number, label, active, pad=0):
    if active:
        for dy, length in enumerate((1, 2, 3, 2, 1), -1):
            for dx in range(length):
                pixels[35 + pad + dx, row * 2 + dy] = GOLD
    runs.extend(
        [
            (39 + pad, row, f"{number}.", GOLD if active else SECONDARY),
            (
                42 + pad + max(0, len(str(number)) - 2),
                row,
                tail(label, 37 - pad - max(0, len(str(number)) - 2)),
                GOLD if active else FOREGROUND,
            ),
        ]
    )


def field(runs, x, row, columns, title, content, shade, *, cursor=True):
    content = tail(content, columns - 7)
    runs.extend(
        [
            (
                x,
                row,
                "╭─ " + title + " " + "─" * (columns - 5 - width(title)) + "╮",
                shade,
            ),
            (x, row + 1, "│", shade),
            (x + columns - 1, row + 1, "│", shade),
            (x, row + 2, "╰" + "─" * (columns - 2) + "╯", shade),
            (x + 2, row + 1, ">", shade),
            (x + 4, row + 1, content, FOREGROUND),
        ]
    )
    if cursor:
        runs.append((x + 4 + width(content), row + 1, "█", ACCENT))


def compose(portrait, pixels, runs):
    """Overlay text, using separate Live spans for art, pixels and text."""
    lines = [[] for _ in range(ROWS)]
    for x, row, text, shade in runs:
        if text:
            lines[row].append((x + 1, color(text, shade)))
    for row, spans in enumerate(lines):
        # Draw the portrait as one fixed-width span so frame changes never
        # move any text. A border can cover the last column of the portrait.
        spans.sort()
        if portrait and portrait[row]:
            end = spans[0][0] - 1 if spans else COLUMNS
            art = [line[:end] for line in portrait[row]]
            if art:
                spans.insert(0, (1, halves(art)[0]))
    for row in {y // 2 for _, y in pixels}:
        grid = [
            [pixels.get((x, row * 2 + dy)) for x in range(COLUMNS)] for dy in (0, 1)
        ]
        start = next(x for x in range(COLUMNS) if grid[0][x] or grid[1][x])
        end = max(x for x in range(COLUMNS) if grid[0][x] or grid[1][x]) + 1
        lines[row].append((start + 1, halves([line[start:end] for line in grid])[0]))
        lines[row].sort()
    return lines


def visible_options(count, selected, room):
    room = max(0, min(room, count))
    start = max(0, selected - room + 1)
    return range(start, start + room)


def can_choose(live):
    """Return whether the window still is as it was drawn, and large enough."""
    try:
        size = terminal_size(live.stream)
    except (AttributeError, OSError, ValueError):
        return True
    if live.drawing and size != live.size:
        return False
    return size[0] >= SMALL_COLUMNS and size[1] >= SMALL_ROWS


def compact_page(items, columns, rows):
    lines = text_page(items, columns, rows)
    return lines + [""] * (rows - len(lines))


@lru_cache(maxsize=4)
def people(path):
    return Actions.load(path)


class Portrait:
    """Use the status screen's playback clock for setup poses."""

    def __init__(self, actor):
        self.path = PEOPLE / f"{actor.character.id}.xz" if actor else None
        self.player = None
        self.finished = Event()
        self.leaving = False

    @lru_cache(maxsize=3)
    def picture(self, number, shift, end):
        actions = self.player.actions
        pixels = actions.pixels[number * PICTURE : (number + 1) * PICTURE]
        if len(pixels) != PICTURE:
            raise ValueError("Incomplete character picture")
        palette = actions.colors
        grid = [
            [palette[value] for value in pixels[row + shift : row + shift + end]]
            for row in range(0, PICTURE, WIDTH)
        ]
        return [None, None, *zip(grid[::2], grid[1::2]), None, None]

    def draw(self, state, seconds, shift, end, pixels, runs):
        art, until = None, math.inf
        if self.path is not None and self.player is None:
            actions = people(self.path)
            self.path = None
            if actions is not None:
                self.player = Playback(actions)
        if self.player is not None:
            now = monotonic()
            try:
                frame = self.player.frame(
                    SimpleNamespace(state=state, share=None), now, leave=self.leaving
                )
                if frame is not None:
                    art = self.picture(frame.picture, shift, end)
                    until = seconds + (frame.until - now)
                else:
                    self.finished.set()
            except (ArithmeticError, IndexError, KeyError, TypeError, ValueError):
                self.player = None
                self.finished.set()
        return Timed(compose(art, pixels, runs), until)

    def small(self):
        if self.player is not None:
            self.player.last = None
        if self.leaving:
            self.finished.set()

    def leave(self, live):
        if self.player is not None and self.player.last is not None:
            self.leaving = True
            live.wake.set()
            self.finished.wait(1.6)
