"""Ask for the bot token in the host's terminal, once, and save it in .env.

The token must not reach a log, an error, or the terminal's history.
"""

import codecs
import io
import logging
import os
import re
import select
import signal
import sys
import time
from collections import Counter
from contextlib import contextmanager, suppress

from dotenv.parser import parse_stream

from app.host.host_screen import (
    DARK,
    GRAY,
    GREEN,
    LIGHT,
    NEEDED,
    RED,
    STEP,
    VIOLET,
    YELLOW,
    color,
    halves,
    fits,
    shared_actor,
)
from app.host.live import (
    Live,
    beside,
    can_draw,
    in_front,
    pad,
    say,
    terminal_size,
    width,
)
from app.storage.data_files import file_modes_unsupported
from app.storage.files import SetupError, keeps_settings, replace_env
from app.translations import DEFAULT_LANGUAGE, translate

BOTFATHER = "https://t.me/BotFather"
TOKEN = re.compile(r"[0-9]{5,20}:[A-Za-z0-9_-]{30,100}")
LONGEST = 128
TEXT = 30  # Columns of the words beside the character.
CALM_SECONDS = 3 * 60
STEP_SECONDS = 2.4
WIDE_COLUMNS = 113
PHONE_ROWS = 20
QR_MARGIN = 2
DONE_SECONDS = 1.6
MISSING = (
    "Set TELEGRAM_BOT_TOKEN in .env, or start the bot in a terminal to enter the token."
)
TOKEN_KEY = "TELEGRAM_BOT_TOKEN"
EMPTY_TOKEN_LINE = re.compile(
    r"\s*(?:export[^\S\r\n]+)?TELEGRAM_BOT_TOKEN[^\S\r\n]*=[^\S\r\n]*(?=[\r\n]|$)"
)
KEYS = re.compile(r"\033(?:\[[0-?]*[ -/]*[@-~]|O.|.)?|.", re.DOTALL)
ESC = "\x1b"
ESC_PREFIX = re.compile(r"\033(?:\[[0-?]*[ -/]*|O)?")
ESC_WAIT = 0.15

PHONE_STEPS = (
    (
        (
            "<    BotFather",
            "────────────────────",
            "",
            "",
            "╭──────────────────╮",
            "│ Create new bots  │",
            "│ and manage them. │",
            "╰──────────────────╯",
            "",
            "",
            "",
            "",
            "╭──────────────────╮",
            "│      START       │",
            "╰──────────────────╯",
        ),
        (12, 14, 0, 19),
    ),
    (
        (
            "<    BotFather",
            "────────────────────",
            "",
            " /newbot",
            " /mybots",
            " /token",
            "",
            "",
            "",
            "",
            "",
            "────────────────────",
            "╭──────╮ ╭─────────╮",
            "│ Open │ │ Message │",
            "╰──────╯ ╰─────────╯",
        ),
        (12, 14, 0, 7),
    ),
    (
        (
            "x",
            "────────────────────",
            "      ( o_o )",
            "     BotFather",
            "",
            "╭──────────────────╮",
            "│ Search           │",
            "╰──────────────────╯",
            "",
            " My bots",
            "",
            "╭──────────────────╮",
            "│ +Create a New Bot│",
            "╰──────────────────╯",
            "",
        ),
        (11, 13, 0, 19),
    ),
    (
        (
            "< Back",
            "────────────────────",
            "      New bot",
            "╭──────────────────╮",
            "│ My Bot           │",
            "╰──────────────────╯",
            "╭──────────────────╮",
            "│ About            │",
            "╰──────────────────╯",
            "╭──────────────────╮",
            "│ t.me/your_bot    │",
            "╰──────────────────╯",
            "╭──────────────────╮",
            "│    Create Bot    │",
            "╰──────────────────╯",
        ),
        (12, 14, 0, 19),
    ),
    (
        (
            "< Back",
            "────────────────────",
            "       ( My )",
            "       My Bot",
            "",
            "",
            "╭──────────────────╮",
            "│ key :.::.:.:.    │",
            "╰──────────────────╯",
            "",
            "╭───────╮ ╭────────╮",
            "│ Copy  │ │ Revoke │",
            "╰───────╯ ╰────────╯",
            "",
            "",
        ),
        (10, 12, 0, 8),
    ),
)


def interactive_terminal():
    try:
        return all(s.isatty() and in_front(s) for s in (sys.stdin, sys.stdout))
    except (AttributeError, OSError, ValueError):
        return False


class Entry:
    """What was typed or pasted. The terminal never shows or keeps it."""

    def __init__(self):
        self.text = ""

    def feed(self, keys, back, *, visible=False):
        """Add typed characters up to submission or a return to the previous page."""
        for key in keys:
            if key in "\r\n":
                if self.text:
                    return key  # What follows, such as a second line, is dropped.
            elif key == ESC and back:
                return ESC
            elif key in "\x7f\b":
                self.text = self.text[:-1]
            elif key == "\x15":
                self.text = ""
            elif len(key) == 1 and (
                key.isprintable()
                if visible
                else "!" <= key <= "~" and len(self.text) < LONGEST
            ):
                self.text += key

    def masked(self, room):
        number = self.text.partition(":")[0]
        prefix = number[:4]
        shown = prefix + "•" * (len(self.text) - len(prefix))
        return shown if len(shown) <= room else shown[: room - 1] + "…"


@contextmanager
def keyboard():
    """Yield a function that reads keys, and one that drops what nobody read.

    Afterwards, the terminal is as it was before.
    """
    if os.name == "nt":
        import msvcrt

        def key():
            typed = msvcrt.getwch()
            if typed in ("\0", "\xe0"):
                return {"H": "\033[A", "P": "\033[B"}.get(msvcrt.getwch(), "")
            return typed

        def read(timeout=None):
            if timeout is not None and not msvcrt.kbhit():
                time.sleep(timeout)
                if not msvcrt.kbhit():
                    return []
            keys = [key()]
            while msvcrt.kbhit():
                keys.append(key())
            return keys

        def drop():
            while msvcrt.kbhit():
                msvcrt.getwch()

        try:
            yield read, drop
        finally:
            drop()
        return
    import termios

    terminal = sys.stdin.fileno()
    before = termios.tcgetattr(terminal)
    silent = termios.tcgetattr(terminal)
    silent[0] &= ~termios.IXON  # Ctrl+S must not freeze the screen between pages.
    silent[3] &= ~(termios.ICANON | termios.ECHO | termios.ECHONL)

    disabled = bytes([os.fpathconf(terminal, "PC_VDISABLE")])
    for index in (termios.VSUSP, termios.VQUIT):
        silent[6][index] = disabled
    if sys.platform == "darwin":
        silent[6][11] = disabled  # VDSUSP (Ctrl+Y) is missing from some Python builds.

    def end(number, _):
        raise SystemExit(128 + number)

    decoder = codecs.getincrementaldecoder("utf-8")("ignore")

    def read_chunk():
        typed = os.read(terminal, 4096)
        if not typed:
            raise SystemExit("The terminal was closed.")
        return decoder.decode(typed)

    def read(timeout=None):
        if timeout is not None and not select.select([terminal], [], [], timeout)[0]:
            return []
        typed = read_chunk()
        # A bare Escape is only known after a short pause. CSI and SS3 keys can
        # arrive in several chunks, including a chunk ending right after Escape.
        while ESC_PREFIX.fullmatch(tail := typed[typed.rfind(ESC) :]):
            if not select.select([terminal], [], [], ESC_WAIT)[0]:
                if tail != ESC:
                    typed = typed[: -len(tail)]  # Drop an unfinished control sequence.
                break
            typed += read_chunk()
        return KEYS.findall(typed)

    def drop():
        decoder.reset()
        termios.tcflush(terminal, termios.TCIFLUSH)

    def restore():
        with suppress(OSError, termios.error):
            drop()
        with suppress(OSError, termios.error):
            termios.tcsetattr(terminal, termios.TCSANOW, before)
        # Switching to canonical mode sets a pending-input flag on macOS.
        # Flush input again to clear it without draining terminal output.
        if sys.platform == "darwin":
            with suppress(OSError, termios.error):
                drop()

    handlers = {
        signal.SIGTERM: end,
        signal.SIGHUP: end,
        signal.SIGTSTP: signal.SIG_IGN,
    }
    saved = {number: signal.signal(number, do) for number, do in handlers.items()}
    try:
        termios.tcsetattr(terminal, termios.TCSANOW, silent)
        yield read, drop
    finally:
        for number, handler in saved.items():
            signal.signal(number, handler)
        restore()


def readable(text, fallback):
    """Use a readable alternative on consoles with a limited encoding."""
    encoding = sys.stdout.encoding or "utf-8"
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return fallback.encode(encoding, "replace").decode(encoding)
    return text


def run_page(screen, keys, *, refresh=False):
    """Run a terminal page until its key handler returns a result."""
    try:
        read, drop = keys
        plain = screen.plain
        live = Live(sys.stdout, screen.frame, plain)
        try:
            drawn = can_draw(sys.stdout, NEEDED) and bool(
                screen.frame(0, *terminal_size(sys.stdout))
            )
            if drawn:
                live.start()
        except (OSError, RuntimeError, ValueError):
            drawn = False
        if not drawn and hasattr(screen, "active"):
            screen.active = False  # The page can have been laid out for drawing.
        status = getattr(screen, "plain_status", None) if not drawn else None
        previous = ""
        try:
            if not drawn:
                say(plain)
            while True:
                # Show changes before reading the keys that act on them.
                if refresh and (updated := screen.plain) != plain:
                    plain = updated
                    if drawn:
                        live.show(screen.frame, plain)
                    else:
                        say(("\n" if previous else "") + plain)
                        previous = ""
                if status:
                    try:
                        columns = terminal_size(sys.stdout)[0]
                    except OSError:
                        columns = 80
                    line = status(max(2, columns - 1))
                    if line != previous:
                        old_rows, rows = previous.split("\n"), line.split("\n")
                        complete = old_rows[:-1]
                        if (
                            len(rows) >= len(old_rows)
                            and rows[: len(complete)] == complete
                        ):
                            first, *rest = rows[len(complete) :]
                            say(
                                "\r"
                                + "\n".join([pad(first, width(old_rows[-1])), *rest])
                            )
                        else:
                            say("\n" + line)
                        previous = line
                keys = read(0.1) if refresh else read()
                if not keys:
                    continue
                if "\x03" in keys:
                    raise KeyboardInterrupt
                if "\x04" in keys:
                    raise SystemExit("The terminal was closed.")
                result = screen.handle(keys, live, drop)
                live.wake.set()
                if result is not None:
                    return result
        finally:
            if drawn:
                live.close()
            elif previous:
                say("\n")
    except KeyboardInterrupt:
        raise SystemExit(130) from None


class MenuSelection:
    def __init__(self, index=0):
        self.index, self.number = index, ""

    def choose(self, keys, options, *, back=True):
        for key in keys:
            if back and key == ESC:
                return ""
            if key in ("\r", "\n") and options:
                return options[self.index]
            if key in ("\033[A", "\033OA", "\033[B", "\033OB") and options:
                self.number = ""
                self.index = (self.index + (-1 if key.endswith("A") else 1)) % len(
                    options
                )
            elif key.isascii() and key.isdecimal():
                number = self.number + key
                self.number = number if 1 <= int(number) <= len(options) else key
                if 1 <= int(self.number) <= len(options):
                    self.index = int(self.number) - 1


def small_actor(grid):
    """Keep dark outlines when downsampling each square of four pixels."""
    reduced = []
    for upper, lower in zip(grid[::2], grid[1::2]):
        row = []
        for x in range(0, len(upper), 2):
            square = upper[x : x + 2] + lower[x : x + 2]
            opaque = [pixel for pixel in square if pixel is not None]
            dark = [pixel for pixel in opaque if sum(pixel) < 200]
            common, count = Counter(square).most_common(1)[0]
            row.append(
                dark[0]
                if len(dark) >= 2
                else common if count > 1 else next(iter(opaque), None)
            )
        reduced.append(row)
    return reduced


def botfather_code():
    import segno

    matrix = segno.make(BOTFATHER, error="l", micro=False).matrix
    edge = [LIGHT] * QR_MARGIN
    side = len(matrix) + 2 * QR_MARGIN
    blank = [LIGHT] * side
    grid = (
        [blank] * QR_MARGIN
        + [edge + [DARK if cell else LIGHT for cell in row] + edge for row in matrix]
        + [blank] * QR_MARGIN
    )
    if side % 2:
        grid.append([None] * side)
    return halves(grid), side


def phone_step(step):
    rows, (top, bottom, left, right) = PHONE_STEPS[step]
    lines = ["╭" + "─" * 20 + "╮", "│       ━━━━━━       │"]
    for number, row in enumerate(rows):
        row = pad(row, 20)
        if top <= number <= bottom:
            row = row[:left] + color(row[left : right + 1], YELLOW) + row[right + 1 :]
        lines.append("│" + row + "│")
    return [*lines, "╰───────━━━━━━───────╯"]


def dialogue_box(columns, shade, speech, keys, short_keys, typed=(), *, voice=None):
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
    return [
        top,
        *(
            [(1, side), (2, color(pad(line, inner), GREEN)), (columns, side)]
            for line in typed
        ),
        color("╰─" + keys + "─" * (inner - 1 - width(keys)) + "╯", shade),
    ]


class TokenScreen:
    """Ask for the token. `check` returns the bot's name, or None for a wrong token."""

    def __init__(
        self, check, save, actor=None, language=DEFAULT_LANGUAGE, *, back=False
    ):
        self.check, self.save, self.actor = check, save, actor
        self.language = language
        self.back = back
        self.entry, self.state, self.name = Entry(), "wait", None
        self.idle_since = 0
        try:
            self.code = botfather_code()
        except ImportError:
            self.code = None

    def words(self, state, language, seconds):
        """Return the color, what the character says, and the lines beside it."""

        def tr(key):
            return translate(language, f"host_token_{key}")

        if state == "bad":
            return RED, "bad", [tr("bad"), tr("bad_copy"), tr("again")]
        if state == "offline":
            return RED, "offline", [tr("offline"), tr("offline_again")]
        if state == "ok":
            name = f"@{self.name}"
            name = name if len(name) <= TEXT else name[: TEXT - 1] + "…"
            return GREEN, "ok", [tr("found"), name, tr("saved"), tr("next")]
        if state == "check":
            return VIOLET, "typing", [tr("checking")]
        steps = [
            f"{n}/5 {tr(f'step_{n}')} — {tr(f'step_{n}_detail')}"
            for n in range(1, len(PHONE_STEPS) + 1)
        ]
        if self.entry.text:
            return VIOLET, "typing", steps
        if seconds < CALM_SECONDS:
            return VIOLET, "calm", steps
        return VIOLET, "hurry" if (seconds - CALM_SECONDS) // 2 % 2 else "hey", steps

    def frame(self, seconds, columns, rows):
        state, idle_since = self.state, self.idle_since
        if columns < 10:
            return None
        if idle_since is None:
            self.idle_since = idle_since = seconds
        elapsed = seconds - idle_since
        shade, mood, words = self.words(state, self.language, elapsed)
        text = [color(words[0], YELLOW), *words[1:]]
        link = ["", color(BOTFATHER, GRAY)] if state not in ("check", "ok") else []
        full = text + link
        text_layouts = [full]
        if state == "wait":
            compact = [line.split(" — ", 1)[0] for line in text]
            text_layouts.extend((compact + link, compact))

        box_width = min(columns - 1, 100)
        plain_box = self.box(state, self.language, shade, seconds, box_width)
        layouts = [(text_layouts, plain_box)]
        if self.actor:
            speech = self.actor.says(self.language, mood)
            box = self.box(state, self.language, shade, seconds, box_width, speech)
            pictures = self.actor_layouts(
                state, seconds, elapsed, mood, columns, rows - len(box), [full]
            )
            layouts.insert(0, (pictures, box))
        for bodies, box in layouts:
            for body in bodies:
                drawn = body + box
                if fits(drawn, columns, rows):
                    return drawn
        return None

    def actor_layouts(self, state, seconds, elapsed, mood, columns, rows, options):
        looks = {"bad": "bad", "offline": "bad", "ok": "ok"}.get(
            state, "wait" if mood in ("hey", "hurry") else "scan"
        )
        wide = columns >= WIDE_COLUMNS
        sizes = (True, False) if state in ("bad", "offline", "ok") else (wide,)
        for short in sizes:
            if short:
                picture = self.actor.block(looks, seconds, short=True)
            else:
                grid = small_actor(self.actor.grid(looks, int(seconds / STEP)))
                picture = halves(grid), len(grid[0])
            if rows >= PHONE_ROWS:
                if state == "wait":
                    yield from self.phone_layouts(picture, elapsed, wide)
                elif state == "check":
                    art, side = picture
                    picture = [""] * (PHONE_ROWS - len(art)) + art, side
            for lines in options:
                yield beside(picture, (lines, max(map(width, lines))), gap=1)

    def phone_layouts(self, picture, elapsed, wide):
        step = (
            len(PHONE_STEPS) - 1
            if self.entry.text
            else int(elapsed / STEP_SECONDS) % len(PHONE_STEPS)
        )
        key = f"host_token_step_{step + 1}"
        heading = [
            color(f"{step + 1}/5", YELLOW) + " " + translate(self.language, key),
            "    " + color(translate(self.language, key + "_detail"), GRAY),
        ]
        heading = [pad(line, TEXT) for line in heading]
        phone = phone_step(step)
        art, actor_width = picture
        bottom = [""] * (PHONE_ROWS - len(art)) + art
        if self.code:
            qr, side = self.code
            if wide:
                scan = translate(self.language, "host_token_qr")
                middle = ([scan, "", "", *qr, "", ""], side + 1)
                guide = (heading + ["   " + line for line in phone], TEXT)
                yield beside((bottom, actor_width + 1), middle, guide, gap=0)
            else:
                middle = (["", "", "", *qr, "", ""], side + 2)
                right = beside(middle, (["", "", *phone], 22), gap=0)
                right[:2] = heading
                yield beside((bottom, actor_width), (right, side + 24), gap=0)
        yield beside((bottom, actor_width), (heading + phone, TEXT), gap=1)

    def box(self, state, language, shade, seconds, columns, speech=""):
        typed = f" > {self.entry.masked(columns - 8)}"
        if state in ("wait", "bad", "offline") and int(seconds * 2) % 2 == 0:
            typed += "█"
        return dialogue_box(
            columns,
            shade,
            speech,
            self.instructions,
            self.keys(language).split("   ", 1)[0],
            [typed],
        )

    @property
    def instructions(self):
        return self.keys(self.language)

    def keys(self, language):
        keys = translate(language, "host_token_keys")
        if self.back:
            keys += "   " + translate(language, "host_token_back")
        return keys

    @property
    def plain(self):
        def message(language):
            return f"{translate(language, 'host_token_plain')}\n{self.keys(language)}\n"

        return readable(message(self.language), message(DEFAULT_LANGUAGE))

    def attempt(self, wake):
        """Check what was entered. Return whether the token works and is saved."""
        token = self.entry.text
        self.state = "check"
        wake.set()
        try:
            self.name = self.check(token) if TOKEN.fullmatch(token) else None
        except OSError:
            self.state = "offline"  # The token stays, so that Enter tries it again.
            return False
        if self.name is None:
            self.entry.text = ""
            self.state = "bad"
            return False
        self.save(token)
        self.state = "ok"
        return True

    def tell(self):
        """Print the result as plain text, for a terminal without a drawing."""
        keys = {"ok": ("found", "saved"), "bad": ("bad", "bad_copy")}
        keys = keys.get(self.state, ("offline", "offline_again"))
        name = f" @{self.name}" if self.state == "ok" else ""

        def message(language):
            first, second = (translate(language, f"host_token_{key}") for key in keys)
            return f"{first}{name}. {second}.\n"

        say(readable(message(self.language), message(DEFAULT_LANGUAGE)))

    def handle(self, keys, live, drop):
        if self.state == "offline" and any(key.strip() for key in keys):
            self.entry.text = ""  # Only Enter tries the same token again.
        previous = self.entry.text
        action = self.entry.feed(keys, self.back)
        if previous or self.entry.text or self.state != "wait":
            self.idle_since = None
        if action == ESC:
            return ""
        if action is None:
            self.state = "wait"
            return None
        done = self.attempt(live.wake)
        drop()
        live.wake.set()
        if not live.drawing:
            self.tell()
        elif done:
            time.sleep(DONE_SECONDS)
        if done:
            return self.entry.text


def with_token(data, token):
    """Fill a simple empty token setting or append one, preserving existing text."""
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise SetupError(".env must be UTF-8 before the token can be saved.") from None
    offset = int(text.startswith("\ufeff"))
    bindings = []
    empty_count = 0
    position = None
    for binding in parse_stream(io.StringIO(text)):
        original = binding.original.string
        if binding.key is not None:
            bindings.append((binding.key, binding.value))
        if binding.key == TOKEN_KEY:
            match = EMPTY_TOKEN_LINE.match(original)
            position = offset + match.end() if match else None
            empty_count += match is not None
        offset += len(original)

    newline = re.search(r"\r\n|\n|\r", text)
    end = newline.group() if newline else "\n"
    separator = end if text and not text.endswith(("\r", "\n")) else ""
    appended = text + separator + f"{TOKEN_KEY}={token}" + end
    if empty_count == 1 and position is not None:
        filled = text[:position] + token + text[position:]
        if keeps_settings(bindings, filled, {TOKEN_KEY: token}):
            return filled.encode("utf-8")
    if keeps_settings(bindings, appended, {TOKEN_KEY: token}):
        return appended.encode("utf-8")
    raise SetupError(
        "Could not read the token back without changing other .env settings."
    )


def read_env(path, *, writable=True):
    """Return the content of .env, or None. Stop if it could not be written later."""
    if path.is_symlink() and not writable:
        return None
    if path.is_symlink() or path.exists() and not path.is_file():
        raise SystemExit(
            f"{path} is not a regular file. Set TELEGRAM_BOT_TOKEN yourself."
        )
    try:
        original = path.read_bytes() if path.exists() else None
        if writable and (
            not os.access(path if original is not None else path.parent, os.W_OK)
            or not os.access(path.parent, os.W_OK)
        ):
            raise PermissionError
    except OSError as error:
        reason = f" ({error.strerror})" if error.strerror else ""
        raise SystemExit(
            f"{path} cannot be read or written{reason}. Check its access."
        ) from None
    return original


def check_token_permissions(folder, language, interactive):
    if not file_modes_unsupported(folder):
        return
    key = "host_token_permissions"
    if not interactive:
        logging.warning("%s", translate(DEFAULT_LANGUAGE, key))
        return
    say(readable(translate(language, key), translate(DEFAULT_LANGUAGE, key)) + "\n")


_READ_ENV = object()


def ask_token(
    root,
    check,
    *,
    actor=None,
    language=DEFAULT_LANGUAGE,
    back=False,
    keys=None,
    original=_READ_ENV,
):
    """Save and return a token, or return an empty string to go back."""
    if not interactive_terminal():
        raise SystemExit(MISSING)
    path = root / ".env"
    if original is _READ_ENV:
        original = read_env(path)
    if (data := original) is None:
        try:
            data = (root / ".env.example").read_bytes()
        except OSError:
            data = b""

    def save(token):
        try:
            replace_env(path, original, with_token(data, token))
        except (OSError, SetupError) as error:
            reason = (
                str(error)
                if isinstance(error, SetupError)
                else error.strerror or type(error).__name__
            )
            raise SystemExit(
                f"The token works, but it was not saved in {path}. "
                f"{reason} Check the file, then start again."
            ) from None

    screen = TokenScreen(check, save, actor or shared_actor(), language, back=back)
    if keys is not None:
        return run_page(screen, keys)
    with keyboard() as keys:
        return run_page(screen, keys)
