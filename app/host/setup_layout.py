"""Small terminal drawing helpers for setup pages."""

import math
from functools import lru_cache
from itertools import groupby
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
from app.host.playback import Actions, PICTURE, Playback, HEIGHT, WIDTH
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
GLINT = (255, 246, 190)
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
    extra = len(str(number)) - 1
    if active:
        for dy, length in enumerate((1, 2, 3, 2, 1), -1):
            for dx in range(length):
                pixels[35 + pad + dx, row * 2 + dy] = GOLD
    runs.extend(
        [
            (39 + pad, row, f"{number}.", GOLD if active else SECONDARY),
            (
                42 + pad + extra,
                row,
                tail(label, 37 - pad - extra),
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


def fill(pixels, x, y, columns, rows, shade):
    for row in range(y, y + rows):
        for column in range(x, x + columns):
            if shade is None:
                pixels.pop((column, row), None)
            else:
                pixels[column, row] = shade


def rounded(pixels, x, y, columns, rows, shade):
    fill(pixels, x + 1, y, columns - 2, rows, shade)
    fill(pixels, x, y + 1, columns, rows - 2, shade)


def phone_shell(pixels, x, y, columns, rows, *, bar_width=5):
    rounded(pixels, x, y, columns, rows, RULE)
    rounded(pixels, x + 1, y, columns - 2, rows - 1, SECONDARY)
    rounded(pixels, x + 1, y + 1, columns - 2, rows - 3, None)
    center = x + (columns - bar_width) // 2
    for bar in (y + 1, y + rows - 2):
        fill(pixels, center, bar, bar_width, 1, RULE)


def phone_field(text, x, row, columns, label, *, edge=RULE, ink=SECONDARY):
    line = "─" * (columns - 2)
    text(x, row - 1, "╭" + line + "╮", edge)
    text(x, row, "│", edge)
    text(x + columns - 1, row, "│", edge)
    text(x + (columns - width(label)) // 2, row, label, ink)
    text(x, row + 1, "╰" + line + "╯", edge)


def circle(pixels, x, y, columns, rows, shade):
    # These small badges have a flat middle and rounded ends.
    inset = 2 if columns >= 7 else 1
    fill(pixels, x + inset, y, columns - 2 * inset, rows, shade)
    fill(pixels, x, y + 1, columns, rows - 2, shade)


def phone_oval(pixels, x, y, columns, rows, shade):
    """Pixel silhouettes of the wide phone's avatar and contact ovals."""
    insets = {
        (5, 4): (1, 0, 0, 1),
        (5, 5): (1, 0, 0, 0, 1),
        (7, 7): (2, 1, 0, 0, 0, 1, 2),
    }
    for dy, inset in enumerate(insets[columns, rows]):
        fill(pixels, x + inset, y + dy, columns - 2 * inset, 1, shade)


def phone_button(pixels, runs, x, row, columns, label, tick):
    top = 2 * row - 2
    for y in (top, top + 5):
        fill(pixels, x + 1, y, columns - 2, 1, GOLD)
    for edge in (x, x + columns - 1):
        fill(pixels, edge, top + 1, 1, 4, GOLD)
    glint = tick % 16
    if glint < columns - 3:
        fill(pixels, x + 1 + glint, top, 2, 1, GLINT)
    runs.append((x + (columns - width(label)) // 2, row, label, GOLD))


def pixel_spans(pixels):
    """Keep each contiguous piece of a pixel row in its own terminal span."""
    lines = [[] for _ in range(ROWS)]
    for row in range(ROWS):
        top = row * 2
        columns = sorted({x for x, y in pixels if y in (top, top + 1)})
        for _, group in groupby(enumerate(columns), key=lambda pair: pair[1] - pair[0]):
            piece = [x for _, x in group]
            grid = [[pixels.get((x, y)) for x in piece] for y in (top, top + 1)]
            lines[row].append((piece[0] + 1, halves(grid)[0]))
    return lines


def compose(portrait, pixels, runs, *, spans=None):
    """Overlay text, using separate Live spans for art, pixels and text."""
    lines = [line.copy() for line in spans] if spans else [[] for _ in range(ROWS)]
    for x, row, text, shade in runs:
        if text:
            lines[row].append((x + 1, color(text, shade)))
    for row, line in enumerate(lines):
        # Draw the portrait as one fixed-width span so frame changes never
        # move any text. A border can cover the last column of the portrait.
        line.sort()
        if portrait and portrait[row]:
            end = line[0][0] - 1 if line else COLUMNS
            art = [strip[:end] for strip in portrait[row]]
            if art:
                line.insert(0, (1, halves(art)[0]))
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

    def __init__(self, actor, *, overlay=None):
        self.overlay = overlay or {}
        self.path = PEOPLE / f"{actor.character.id}.xz" if actor else None
        self.player = None
        self.finished = Event()
        self.leaving = False

    @lru_cache(maxsize=3)
    def picture(self, number, shift, end, row, height, half=0):
        grid = [[None] * end for _ in range(2 * ROWS)]
        if number is not None:
            actions = self.player.actions
            start = number * PICTURE
            pixels = actions.pixels[start : start + PICTURE]
            if len(pixels) != PICTURE:
                raise ValueError("Incomplete character picture")
            for y in range(height):
                offset = y * WIDTH + shift
                grid[2 * row + half + y] = [
                    actions.colors[value] for value in pixels[offset : offset + end]
                ]
        for (x, y), shade in self.overlay.items():
            grid[y][x] = shade
        pairs = zip(grid[::2], grid[1::2])
        return [
            (
                pair
                if row <= number < row + height // 2 or any(pair[0]) or any(pair[1])
                else None
            )
            for number, pair in enumerate(pairs)
        ]

    def draw(
        self,
        state,
        seconds,
        shift,
        end,
        pixels,
        runs,
        *,
        row=2,
        spans=None,
        now=None,
        height=HEIGHT,
        start_loop=False,
        variant=0,
        half=0,
        loop_start=None,
        once=False,
        pixel_overlay=None,
    ):
        art, until = None, math.inf
        if self.overlay:
            art = self.picture(None, shift, end, row, height)
        if self.path is not None and self.player is None:
            actions = people(self.path)
            self.path = None
            if actions is not None:
                self.player = Playback(actions)
        if self.player is not None:
            now = monotonic() if now is None else now
            try:
                frame = self.player.frame(
                    SimpleNamespace(state=state, share=None),
                    now,
                    leave=self.leaving,
                    start_loop=start_loop,
                    variant=variant,
                    loop_start=loop_start,
                    once=once,
                )
                if frame is not None:
                    art = self.picture(frame.picture, shift, end, row, height, half)
                    until = seconds + (frame.until - now)
                else:
                    self.finished.set()
            except (ArithmeticError, IndexError, KeyError, TypeError, ValueError):
                self.player = None
                self.finished.set()
        if pixel_overlay:
            # The phone can cover just one half of a cell on the actor's hand.
            combined = {
                (x, row * 2 + half): shade
                for row, pair in enumerate(art or ())
                if pair is not None
                for half, strip in enumerate(pair)
                for x, shade in enumerate(strip)
                if shade is not None
            }
            combined.update(pixel_overlay)
            art, spans = None, pixel_spans(combined)
        return Timed(compose(art, pixels, runs, spans=spans), until)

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
