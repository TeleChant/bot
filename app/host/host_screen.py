"""What the host's terminal shows during the first setup.

Without a suitable terminal, only plain text is shown. Nothing here goes to a log.
"""

import functools
import json
import logging
import math
import os
import random
import stat
import sys
import threading

from app.host import live
from app.host import mascot
from app.host import still_screen
from app.host.live import (
    RESET,
    Live,
    Timed,
    beside,
    can_draw,
    extent,
    pad,
    say,
    terminal_size,
    text_page,
    width,
)
from app.storage.data_files import DATA
from app.storage.files import write_json
from app.translations import DEFAULT_LANGUAGE, translate

CHARACTER_FILE = "character.local.json"
QUIET_ZONE = 4  # Light cells around the code, which a camera needs.
NEEDED = "▀▄─│╭╮╰╯━┏┓┗┛┃•█繁简日本語"  # A drawing needs all of these characters.
# Fixed colors, so that the code looks the same on a dark and a light background.
LIGHT, DARK = (255, 255, 255), (0, 0, 0)
VIOLET, RED, GREEN, YELLOW = (
    (150, 110, 215),
    (225, 80, 80),
    (40, 160, 110),
    (200, 145, 20),
)
GRAY, DIM = (125, 125, 135), (110, 95, 150)
STEP = 0.17  # Seconds for each picture of a character.
# In a window of 80 by 24, the character is shown to the waist, without its margin.
SHORT, MARGIN = 20, 4
CHANT_SECONDS = 2.2
# Strokes of the runes, because fonts often lack them.
RUNES = (
    ((-1, -2, -1, 2), (-1, -2, 1, -1), (-1, 0, 1, 1)),
    ((-1, -2, -1, 2), (-1, -2, 1, 0), (1, 0, 1, 2)),
    ((0, -2, 0, 2), (0, -1, 1, 0), (1, 0, 0, 1)),
    ((-1, -2, 1, 2), (1, -2, -1, 2)),
    ((1, -2, -1, 0), (-1, 0, 1, 2)),
    ((0, -2, 0, 2), (0, -2, -1, -1), (0, -2, 1, -1)),
)


def many_colors():
    """Return whether the terminal shows any color, and not only 256."""
    return (
        os.environ.get("COLORTERM") in ("truecolor", "24bit")
        or bool(os.environ.get("WT_SESSION"))
        or os.name == "nt"
    )


def nearest(rgb):
    """Return the closest of the 256 colors that every terminal shows alike."""
    steps = (0, 95, 135, 175, 215, 255)
    cube = [min(range(6), key=lambda i: abs(steps[i] - part)) for part in rgb]
    return 16 + 36 * cube[0] + 6 * cube[1] + cube[2]


def code(rgb):
    return "2;{};{};{}".format(*rgb) if many_colors() else f"5;{nearest(rgb)}"


def color(text, rgb):
    return f"\033[38;{code(rgb)}m{text}{RESET}" if text else ""


@functools.lru_cache(maxsize=512)
def half_cell(top, bottom, truecolor):
    def rgb_code(rgb):
        return "2;{};{};{}".format(*rgb) if truecolor else f"5;{nearest(rgb)}"

    if top is None and bottom is None:
        return RESET, " "
    if bottom is None:
        return f"{RESET}\033[38;{rgb_code(top)}m", "▀"
    if top is None:
        return f"{RESET}\033[38;{rgb_code(bottom)}m", "▄"
    return (
        f"\033[38;{rgb_code(top)}m\033[48;{rgb_code(bottom)}m",
        " " if top == bottom else "▀",
    )


def halves(grid):
    """Draw two rows of colors in each line. None is the terminal's own background.

    The lower color is the background, which also fills the space between lines.
    """
    lines, truecolor = [], many_colors()
    for upper, lower in zip(grid[::2], grid[1::2]):
        line, last = "", None
        for top, bottom in zip(upper, lower):
            style, mark = half_cell(top, bottom, truecolor)
            line += (style if style != last else "") + mark
            last = style
        lines.append(line + RESET)
    return lines


def draw_code(link):
    """Return a QR code as lines and its width. Each line holds two of its rows."""
    import segno  # Only here, so that the Bot starts without it.

    made = segno.make(link, error="l", micro=False)
    cells = [[DARK if cell else LIGHT for cell in row] for row in made.matrix]
    side = len(cells) + 2 * QUIET_ZONE
    empty, edge = [LIGHT] * side, [LIGHT] * QUIET_ZONE
    grid = [empty] * QUIET_ZONE + [edge + row + edge for row in cells]
    grid += [empty] * (QUIET_ZONE + side % 2)
    return halves(grid), side


class Actor:
    """Draw a character and translate its dialogue."""

    def __init__(self, choice=None):
        self.character = (
            choice if isinstance(choice, mascot.Character) else mascot.choose(choice)
        )

    def grid(self, state, step, *, short=False):
        grid = self.character.picture(state, step)
        return [row[MARGIN:] for row in grid[2 : 2 + 2 * SHORT]] if short else grid

    def block(self, state, seconds, *, short=False):
        step = int(seconds / STEP)
        grid = self.grid(state, step, short=short)
        return halves(grid), len(grid[0])

    def narrow(self, seconds):
        grid = self.grid("scan", int(seconds / STEP))
        return halves([row[10:51] for row in grid[2:40]]), 41

    def says(self, language, key):
        return translate(language, f"host_{self.character.kind}_{key}")


def read_selection(data=DATA):
    """Return the saved character, or None for random selection."""
    path = data / CHARACTER_FILE
    try:
        if stat.S_ISREG(path.lstat().st_mode):
            record = json.loads(path.read_bytes())
            if (
                isinstance(record, dict)
                and record.keys() == {"character"}
                and isinstance(record["character"], str)
            ):
                return mascot.character_by_id(record["character"])
    except (OSError, ValueError, RecursionError):
        pass
    return None


_actor_lock = threading.Lock()


@functools.cache
def _current_actor(data):
    return Actor(read_selection(data))


def current_actor(data=DATA):
    """Return the actor shared by the terminal screens in this run."""
    with _actor_lock:
        return _current_actor(data)


def change_character(choice, data=DATA):
    """Save a character choice before changing the shared actor."""
    actor = current_actor(data)
    path = data / CHARACTER_FILE
    if choice is None:
        path.unlink(missing_ok=True)
        return
    character = mascot.character_by_id(choice)
    if character is None:
        raise ValueError("Unknown terminal character")
    write_json(path, {"character": character.id})
    actor.character = character


@functools.cache
def shared_actor(data=DATA):
    """Return this start's character, or None without enough colors for it."""
    colors = many_colors() or "256color" in os.environ.get("TERM", "")
    return current_actor(data) if colors else None


def fits(lines, columns, rows):
    """The last column stays free, because terminals differ in when they wrap."""
    return len(lines) <= rows and max(map(extent, lines)) < columns


def dialogue_box(
    columns,
    shade,
    speech,
    keys,
    short_keys,
    typed=(),
    *,
    voice=None,
    ink=GREEN,
    note=None,
):
    """Draw the dialogue borders and, when present, the input between them."""
    inner = columns - 2
    label = f" {speech} " if speech and inner >= 5 else ""
    if label and width(label) > inner - 2:
        while width(label) > inner - 4:
            label = label[:-1]
        label = label.rstrip() + "… "
    keys = next(
        (f" {line} " for line in (keys, short_keys) if width(line) + 2 <= inner - 1),
        "",
    )
    top = color("╭─", shade) + color(label, voice or shade)
    top += color("─" * (inner - 1 - width(label)) + "╮", shade)
    side = color("│", shade)
    body = [(2, color(pad(line, inner), ink)) for line in typed]
    if note is not None:
        body.append((2, pad(note, inner)))
    return [
        top,
        *([(1, side), line, (columns, side)] for line in body),
        color("╰─" + keys + "─" * (inner - 1 - width(keys)) + "╯", shade),
    ]


def framed(picture, side, seconds):
    """Put moving corners around a code. They stay outside its light border."""
    shade = (YELLOW, GRAY)[int(seconds / STEP) // 2 % 2]
    length = 5
    space = " " * (side + 2 - 2 * length)

    def edge(left, right):
        bar = "━" * (length - 1)
        return [(1, color(left + bar + space + bar + right, shade))]

    body = []
    for number, line in enumerate(picture):
        near = number < 2 or number >= len(picture) - 2
        side_mark = color("┃" if near else " ", shade)
        body.append([(1, side_mark), (2, line), (side + 2, side_mark)])
    return [edge("┏", "┓"), *body, edge("┗", "┛")], side + 2


class OwnerScreen:
    """Show how to link the bot, until somebody has done it."""

    def __init__(self, actor=None, language=DEFAULT_LANGUAGE, *, data=DATA):
        self.live, self.actor, self.language = None, actor, language
        self.data = data
        self.shows_code = False

    def show(self, frame, text, *, live_text=None):
        """Draw frames, or show the text while that is impossible."""
        fallback = text if live_text is None else live_text
        if self.live is not None and not self.live.ended:
            self.live.show(frame, fallback)
            return
        if self.live is not None:  # The terminal took nothing more.
            say(fallback)
            return
        try:
            if can_draw(sys.stdout, NEEDED):
                text = fallback
                self.live = Live(sys.stdout, frame, fallback).start()
        except Exception as error:
            # The error can contain the link, and with it the code.
            logging.info("Could not draw on the screen (%s)", type(error).__name__)
        if self.live is None:
            say(text)

    def waiting(self, username, secret, seconds_left, valid, text, link, words=()):
        """Show a new code. `text` is for a terminal without a drawing.

        `words` stand beside a code that does not change.
        """
        if not live.DRAWS:
            still_screen.show(text, words, link)
            return
        replaced, self.shows_code = self.shows_code, True
        try:
            picture, side = draw_code(link)
            self.actor = self.actor or shared_actor(self.data)
        except Exception as error:
            # The error can contain the link, and with it the code.
            logging.info("Could not draw the QR code (%s)", type(error).__name__)
            picture, side = [], 0

        def frame(seconds, columns, rows):
            language, left = self.language, max(0, seconds_left())

            def tr(key):
                return translate(language, f"host_{key}")

            clock = f"{left // 60}:{left % 60:02}"

            def compact():
                # Both values are ASCII. Show a link only when all of its rows fit.
                code_rows = math.ceil(len(secret) / max(1, columns))
                url = link if len(link) <= (rows - code_rows) * columns else ""
                return Timed(
                    text_page(
                        (
                            secret,
                            url,
                            f"@{username}",
                            clock if left else tr("expired"),
                            tr("owner"),
                            tr("press"),
                            f"{tr('or_send')} @{username}",
                        ),
                        columns,
                        rows,
                    ),
                    seconds + 1,
                )

            if not picture or side >= columns or len(picture) + 1 > rows:
                return compact()
            bar = "█" * round(24 * left / valid)
            state = (
                color(f"{clock} {bar}", GREEN) if left else color(tr("expired"), RED)
            )
            words = [
                color(tr("owner"), YELLOW),
                "",
                f"1. {tr('scan')}",
                f"2. {tr('press')}",
                "",
                color(tr("or_send"), GRAY),
                f"@{username}",
                color(secret, GREEN),
                "",
                state,
                color(tr("replaced"), GRAY) if replaced else "",
            ]
            size = max(map(width, words))
            if self.actor:
                words = [color(self.actor.says(language, "scan"), VIOLET), "", *words]
                code_block = framed(picture, side, seconds)
                for short in (False, True):
                    actor = self.actor.block("scan", seconds, short=short)
                    drawn = [*beside(actor, code_block, (words, size)), "", link]
                    if fits(drawn, columns, rows):
                        return drawn
                below = [
                    [(1, color(tr("owner"), YELLOW)), (30, state)],
                    (
                        color(tr("replaced"), GRAY)
                        if replaced
                        else f"1. {tr('scan')}   2. {tr('press')}"
                    ),
                    f"{color(tr('or_send'), GRAY)} @{username}: {color(secret, GREEN)}",
                    link,
                ]
                for short in (False, True):
                    actor = self.actor.block("scan", seconds, short=short)
                    drawn = [*beside(actor, code_block), *below]
                    if fits(drawn, columns, rows):
                        return drawn
                # At 80 by 24, a code of 37 columns leaves 41 for the character.
                drawn = [*beside(self.actor.narrow(seconds), (picture, side), gap=1)]
                if fits([*drawn, *below], columns, rows):
                    return [*drawn, *below]
                words = words[2:]
            drawn = [*beside((picture, side), (words, size)), link]
            return drawn if fits(drawn, columns, rows) else compact()

        self.show(frame, text, live_text="")

    def linked(self, username, language, steps, *, following=None):
        """Replace the code with a short animation, then with what to do next."""
        self.shows_code = False
        done = translate(language, "host_done")
        ready = translate(language, "host_ready", name=f"@{username}")
        words = [done, "", ready, "", *steps]
        plain = "\n".join(words) + "\n"
        actor = self.actor
        if self.live is None:
            if following is not None:
                say(plain)
                self.show(*following)
            return
        transition = {"then": following} if following is not None else {}
        if actor is None:
            self.live.show(lambda *_: None, plain, seconds=0, **transition)
            return
        words[0] = color(done, YELLOW)
        try:
            frame, final = self.celebrate(actor, language, words)
        except Exception as error:
            logging.info("Could not draw on the screen (%s)", type(error).__name__)
            frame, final = (lambda *_: None), plain
        self.live.show(
            frame,
            plain if following is not None else final,
            seconds=CHANT_SECONDS,
            **transition,
        )

    @staticmethod
    def celebrate(actor, language, words):
        """Return the frames of the animation, and what they leave."""
        final = "\n".join(words) + "\n"
        columns, rows = terminal_size(sys.stdout)
        short = rows <= mascot.HEIGHT // 2 + 2
        size = max(map(width, words))
        if fits(beside(([""] * SHORT, mascot.WIDTH), (words, size)), columns, rows):
            last = beside(actor.block("ok", 1, short=short), (words, size))
            final = "".join(
                "".join(f"\033[{column}G{text}" for column, text in line) + "\n"
                for line in last
            )

        def frame(seconds, columns, rows):
            shown = chant(actor, seconds, columns - 1, rows - 2)
            if not shown:
                return None
            cheer = actor.says(language, "ok")
            middle = max(1, (extent(shown[0]) - width(cheer)) // 2)
            shown.append([(middle, color(cheer, YELLOW))])
            return shown if fits(shown, columns, rows) else None

        return frame, final

    def give_up(self):
        """Remove a code that nobody can use any more."""
        if self.shows_code and self.live is not None:
            self.live.show(lambda *_: None, "", seconds=0)
        self.shows_code = False

    def close(self):
        if self.live is not None:
            self.live.close()
            self.live = None


def stroke(grid, x0, y0, x1, y1, shade):
    steps = max(1, round(max(abs(x1 - x0), abs(y1 - y0))))
    for i in range(steps + 1):
        x, y = round(x0 + (x1 - x0) * i / steps), round(y0 + (y1 - y0) * i / steps)
        if 0 <= y < len(grid) and 0 <= x < len(grid[0]):
            grid[y][x] = shade


def chant(actor, seconds, columns, rows):
    """Return a frame of the magic circle that opens around the character."""
    wide, high = min(columns, 110), 2 * min(rows, 34)
    if wide < mascot.WIDTH or rows < SHORT:
        return []
    grid = [[None] * wide for _ in range(high)]
    x, y = wide // 2, high // 2
    largest = min(wide, high) / 2 - 1
    radius = largest * min(1, 0.3 + seconds)
    turn = seconds * 0.8

    def on(share, angle):
        away = radius * share
        return x + away * math.cos(angle), y + away * math.sin(angle)

    for share in (1, 0.76):
        points = [on(share, i * math.pi / 48) for i in range(97)]
        for start, end in zip(points, points[1:]):
            stroke(grid, *start, *end, VIOLET)
    corners = [on(0.76, turn + i * math.pi / 3) for i in range(6)]
    for i, corner in enumerate(corners):
        stroke(grid, *corner, *corners[(i + 2) % 6], DIM)
    for i in range(12):
        left, top = on(0.88, i * math.pi / 6 - turn)
        shade = YELLOW if seconds * 8 > i else DIM
        for x0, y0, x1, y1 in RUNES[i % 6]:
            stroke(grid, left + x0, top + y0, left + x1, top + y1, shade)
    picture = actor.grid("ok", int(seconds / STEP), short=high < mascot.HEIGHT)
    left, top = (wide - mascot.WIDTH) // 2, (high - len(picture)) // 2
    for number, row in enumerate(picture):
        for column, shade in enumerate(row, MARGIN if high < mascot.HEIGHT else 0):
            if shade is not None:
                grid[top + number][left + column] = shade
    confetti = random.Random(int(seconds / STEP))
    for _ in range(12):
        row, column = confetti.randrange(high), confetti.randrange(wide)
        if grid[row][column] is None:
            grid[row][column] = confetti.choice((YELLOW, VIOLET, GREEN, RED))
    return halves(grid)
