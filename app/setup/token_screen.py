"""Ask for the bot token in the host's terminal, once, and save it in .env.

The token must not reach a log, an error, or the terminal's history.
"""

import codecs
import io
import logging
import math
import os
import re
import select
import shutil
import signal
import sys
import time
from contextlib import contextmanager, suppress
from typing import NamedTuple
from unicodedata import category

from dotenv.parser import parse_stream

from app.host import live as host_live
from app.host import setup_layout as layout
from app.host import token_art
from app.host.enter_key import drop_windows_keys
from app.host.host_screen import NEEDED, shared_actor
from app.host.live import (
    Live,
    Timed,
    can_draw,
    clusters,
    display_name,
    in_front,
    pad,
    say,
    shorten,
    terminal_size,
    width,
)
from app.storage.data_files import file_modes_unsupported
from app.storage.files import SetupError, keeps_settings, replace_env
from app.translations import DEFAULT_LANGUAGE, translate

BOTFATHER = "https://t.me/BotFather"
TOKEN = re.compile(r"[0-9]{5,20}:[A-Za-z0-9_-]{30,100}")
LONGEST = 128
CALM_SECONDS = 3 * 60
STEP_SECONDS = 2.4
STEP_HOLD = 2 * STEP_SECONDS
PHONE_FRAME = 0.14
ARROWS = {"\033[D": -1, "\033OD": -1, "\033[C": 1, "\033OC": 1}
POSES = {
    "wait": "guide",
    "watch": "watch",
    "typing": "privacy",
    "check": "inspect",
    "bad": "oops",
    "offline": "signal",
    "ok": "linked",
}
DONE_SECONDS = 2.5
MISSING = (
    "Set TELEGRAM_BOT_TOKEN in .env, or start the bot in a terminal to enter the token."
)
TOKEN_KEY = "TELEGRAM_BOT_TOKEN"
EMPTY_TOKEN_LINE = re.compile(
    r"\s*(?:export[^\S\r\n]+)?TELEGRAM_BOT_TOKEN[^\S\r\n]*=[^\S\r\n]*(?=[\r\n]|$)"
)
REPLACEABLE_TOKEN_LINE = re.compile(
    r"\s*(?:export[^\S\r\n]+)?(?:TELEGRAM_BOT_TOKEN|'TELEGRAM_BOT_TOKEN')"
    r"[^\S\r\n]*=[^\S\r\n]*(?P<quote>['\"]?)(?P<value>[!-~]+?)"
    r"(?P=quote)[^\S\r\n]*(?:#[^\r\n]*)?(?:\r\n|\n|\r)?"
)
KEYS = re.compile(r"\033(?:\[[0-?]*[ -/]*[@-~]|O.|.)?|.", re.DOTALL)
ESC = "\x1b"
ESC_PREFIX = re.compile(r"\033(?:\[[0-?]*[ -/]*|O)?")
ESC_WAIT = 0.15


class BotIdentity(NamedTuple):
    username: str
    name: str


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
                remove = (
                    len(list(clusters(self.text))[-1]) if visible and self.text else 1
                )
                self.text = self.text[:-remove]
            elif key == "\x15":
                self.text = ""
            elif len(key) == 1 and (
                category(key) not in ("Cc", "Cs")
                if visible
                else "!" <= key <= "~" and len(self.text) < LONGEST
            ):
                self.text += key

    def masked(self, room):
        number = self.text.partition(":")[0]
        prefix = re.match(r"[0-9]{0,4}", number).group()
        shown = prefix + "•" * (len(self.text) - len(prefix))
        return shown if len(shown) <= room else shown[: room - 1] + "…"


@contextmanager
def keyboard():
    """Yield a function that reads keys, and one that drops what nobody read.

    Afterwards, the terminal is as it was before.
    """
    if host_live.WINDOWS:
        import msvcrt

        restore = None
        try:
            restore = host_live.change_console_mode(
                sys.stdin, disable=host_live.VT_INPUT
            )
        except Exception as error:
            host_live.windows_fallback(error)

        extended, high = False, ""
        arrows = {"H": "\033[A", "P": "\033[B", "K": "\033[D", "M": "\033[C"}

        def read(timeout=None):
            nonlocal extended, high
            deadline = None if timeout is None else time.monotonic() + timeout
            keys = []
            while True:
                if msvcrt.kbhit():
                    typed = msvcrt.getwch()
                    if typed == "\x03":
                        raise KeyboardInterrupt
                    if extended:
                        extended = False
                        if typed in arrows:
                            keys.append(arrows[typed])
                    elif typed in ("\0", "\xe0"):
                        extended = True
                    elif "\ud800" <= typed <= "\udbff":
                        high = typed
                    else:
                        if high and "\udc00" <= typed <= "\udfff":
                            typed = chr(
                                0x10000
                                + ((ord(high) - 0xD800) << 10)
                                + ord(typed)
                                - 0xDC00
                            )
                        high = ""
                        keys.append(typed)
                    continue
                if keys:
                    return keys
                remaining = 0.025 if deadline is None else deadline - time.monotonic()
                if remaining <= 0:
                    return keys
                time.sleep(min(0.025, remaining))

        def drop():
            nonlocal extended, high
            extended, high = False, ""
            drop_windows_keys()

        try:
            yield read, drop
        finally:
            with suppress(Exception):
                drop()
            if restore is not None:
                with suppress(Exception):
                    restore()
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


def page_can_draw():
    return interactive_terminal() and can_draw(sys.stdout, NEEDED)


def run_page(screen, keys, *, refresh=False, finish=None, key_timeout=None):
    """Run a terminal page until its key handler returns a result."""
    try:
        read, drop = keys
        update = getattr(screen, "refresh_options", None)
        if update:
            update()
        plain = screen.plain
        live = Live(sys.stdout, screen if callable(screen) else screen.frame, plain)
        try:
            drawn = page_can_draw()
            if drawn:
                result = live.start()
                if host_live.WINDOWS:
                    drawn = result is not None
        except (OSError, RuntimeError, ValueError):
            drawn = False
        started = drawn
        status = getattr(screen, "plain_status", None) if not drawn else None
        previous = ""
        leaving = False
        try:
            if not drawn:
                say(plain)
            while True:
                if drawn and host_live.WINDOWS and (live.text_only or live.ended):
                    drawn = False
                    status = getattr(screen, "plain_status", None)
                # Show changes before reading the keys that act on them.
                if update:
                    update()
                if refresh and not drawn and (updated := screen.plain) != plain:
                    plain = updated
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
                if key_timeout is not None:
                    keys = read(key_timeout(live))
                else:
                    keys = (
                        read(0.1)
                        if (refresh and (update or not drawn))
                        or (host_live.WINDOWS and drawn)
                        else read()
                    )
                if not keys and key_timeout is None:
                    continue
                if "\x03" in keys:
                    raise KeyboardInterrupt
                if "\x04" in keys:
                    raise SystemExit("The terminal was closed.")
                result = screen.handle(keys, live, drop)
                live.wake.set()
                if result is not None:
                    if drawn and (portrait := getattr(screen, "portrait", None)):
                        leaving = True
                        if finish is not None and result:
                            finish(read, live)
                        else:
                            portrait.leave(live)
                    return result
        finally:
            if drawn or (host_live.WINDOWS and started):
                live.close()
                if leaving:
                    drop()  # Those keys were not for a page that nobody saw.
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


class TokenScreen:
    """Ask for the token. `check` returns its bot identity or None for a wrong token."""

    def __init__(
        self,
        check,
        save,
        actor=None,
        language=DEFAULT_LANGUAGE,
        *,
        back=False,
        rejected="",
    ):
        self.check, self.save = check, save
        self.language, self.back = language, back
        self.portrait = layout.Portrait(actor)
        self.entry, self.state, self.name = Entry(), "wait", None
        self.identity = None
        self.idle_since = 0
        self.shown_step, self.manual = 1, None
        self.rejected = ""
        if rejected:
            self.entry.text = rejected
            self.rejected = self.entry.masked(71)
            self.entry.text = ""
            self.state = "bad"
        self.initial_rejection = self.rejected
        try:
            self.qr = token_art.qr_spans(BOTFATHER)
        except ImportError:
            self.qr = [[] for _ in range(layout.ROWS)]

    def tr(self, key):
        return translate(self.language, f"host_token_{key}")

    def watch(self):
        return self.state, self.entry.masked(71), self.manual, self.portrait.leaving

    def guide(self, seconds, state, idle_since):
        if (manual := self.manual) is not None:
            step, start = manual
            if start is None:
                start = seconds
                self.manual = step, start
            end = start + STEP_HOLD
            if seconds < end:
                return step, end
            if state not in ("wait", "watch"):
                return 5, math.inf
            count = math.floor((seconds - end) / STEP_SECONDS)
            return (step + count) % 5 + 1, end + (count + 1) * STEP_SECONDS
        if state not in ("wait", "watch"):
            return 5, math.inf
        count = math.floor((seconds - idle_since) / STEP_SECONDS)
        return count % 5 + 1, idle_since + (count + 1) * STEP_SECONDS

    def key_pairs(self, state):
        pairs = [] if state == "ok" else [("← →", self.tr("steps"))]
        if state != "check":
            label = {"offline": "retry", "ok": "continue"}.get(state, "check")
            pairs.append(("Enter", self.tr(label)))
        if self.back and state != "ok":
            pairs.append(("Esc", translate(self.language, "host_setup_back")))
        pairs.append(("Ctrl+C", self.tr("quit")))
        return pairs

    def __call__(self, seconds, columns, rows):
        if columns < layout.SMALL_COLUMNS or rows < layout.SMALL_ROWS:
            self.portrait.small()
            enlarge = translate(self.language, "host_setup_enlarge")
            return Timed(layout.compact_page((enlarge,), columns, rows), math.inf)

        state = self.state
        shown = self.rejected if state == "bad" else self.entry.masked(71)
        if state == "wait" and shown:
            state = "typing"
        idle_since = self.idle_since
        if idle_since is None:
            self.idle_since = idle_since = seconds
        step, until = self.guide(seconds, state, idle_since)
        self.shown_step = step
        if state == "wait":
            watch_at = idle_since + CALM_SECONDS
            if seconds >= watch_at:
                state = "watch"
            else:
                until = min(until, watch_at)

        tick = int(seconds / PHONE_FRAME)
        title = self.tr(
            {
                "wait": "paste",
                "watch": "paste",
                "typing": "paste",
                "check": "checking",
                "ok": "success",
            }.get(state, state)
        )
        if state == "check":
            title += "." * (1 + tick // 3 % 3)
        action = self.tr(f"step_{step}")
        number = f"{step}/5"
        found = self.tr("found") + "  @" + display_name(self.name or "")
        pairs = self.key_pairs(state)
        if columns < layout.COLUMNS or rows < layout.ROWS:
            self.portrait.small()
            footer = "   ".join(f"{key} {label}" for key, label in pairs)
            items = [
                shorten(found, columns) if state == "ok" else f"{number} {action}",
                BOTFATHER,
                title,
                "> " + shorten(shown, columns - 2),
                footer,
            ]
            if state == "check":
                until = min(until, (tick // 3 + 1) * 3 * PHONE_FRAME)
            return Timed(layout.compact_page(items, columns, rows), until)

        pixels, runs = token_art.phone_step(step, tick, self.tr("start"))
        layout.meter(pixels, 62, 5, 3)
        runs.append((27, 2, BOTFATHER, layout.SECONDARY))
        if state == "ok":
            runs.append((27, 1, shorten(found, 52), layout.SUCCESS))
        else:
            runs.extend(((27, 1, number, layout.GOLD), (32, 1, action, layout.ACCENT)))
        shade = {"bad": layout.ERROR, "offline": layout.ERROR, "ok": layout.SUCCESS}
        layout.field(
            runs,
            1,
            20,
            78,
            title,
            shown,
            shade.get(state, layout.ACCENT),
            cursor=state not in ("ok", "check", "offline"),
        )
        layout.hints(runs, 2, 23, pairs)
        phone = layout.pixel_spans(pixels)
        spans = [qr + line for qr, line in zip(self.qr, phone)]
        portrait = self.portrait.draw(
            POSES[state],
            seconds,
            9,
            26,
            {},
            runs,
            row=0,
            spans=spans,
            now=seconds,
            start_loop=state == "ok",
            variant=step - 1 if state == "wait" else 0,
        )
        return Timed(
            portrait.lines, min(portrait.until, until, (tick + 1) * PHONE_FRAME)
        )

    @property
    def plain(self):
        try:
            columns, rows = terminal_size(sys.stdout)
        except OSError:
            columns, rows = layout.COLUMNS, layout.ROWS

        def message(language):
            if columns < layout.SMALL_COLUMNS or rows < layout.SMALL_ROWS:
                enlarge = translate(language, "host_setup_enlarge")
                return (
                    "\n".join(layout.compact_page((enlarge,), columns, rows)).rstrip()
                    + "\n"
                )
            tr = lambda key: translate(language, f"host_token_{key}")
            steps = [f"{step}/5 {tr(f'step_{step}')}" for step in range(1, 6)]
            keys = f"Enter {tr('check')}   Ctrl+C {tr('quit')}"
            if self.back:
                keys += "   Esc " + translate(language, "host_setup_back")
            rejected = (
                [tr("bad"), "> " + self.initial_rejection]
                if self.initial_rejection
                else []
            )
            return "\n".join([*steps, BOTFATHER, tr("paste"), keys, *rejected, ""])

        return readable(message(self.language), message(DEFAULT_LANGUAGE))

    def attempt(self, wake):
        """Check what was entered. Return whether the token works and is saved."""
        token = self.entry.text
        self.state = "check"
        wake.set()
        try:
            found = self.check(token) if TOKEN.fullmatch(token) else None
        except OSError:
            self.state = "offline"  # The token stays, so that Enter tries it again.
            return False
        if found is None:
            self.rejected = self.entry.masked(71)
            self.entry.text = ""
            self.state = "bad"
            return False
        self.identity = (
            found if isinstance(found, BotIdentity) else BotIdentity(found, found)
        )
        self.name = self.identity.username
        self.save(token)
        self.state = "ok"
        return True

    def tell(self):
        """Print the result as plain text, for a terminal without a drawing."""

        def message(language):
            if self.state == "ok":
                found = translate(language, "host_token_found")
                name = shorten("@" + display_name(self.name), 52 - width(found) - 2)
                saved = translate(language, "host_token_saved")
                return f"{found}  {name}. {saved}\n"
            return translate(language, f"host_token_{self.state}") + "\n"

        say(readable(message(self.language), message(DEFAULT_LANGUAGE)))

    def finish(self, read, live):
        if not live.drawing:
            return
        until = time.monotonic() + DONE_SECONDS
        while (remaining := until - time.monotonic()) > 0:
            keys = read(remaining)
            if "\x03" in keys:
                raise KeyboardInterrupt
            if "\x04" in keys:
                raise SystemExit("The terminal was closed.")
            if any(key in ("\r", "\n") for key in keys) and layout.can_choose(live):
                break

    def handle(self, keys, live, drop):
        allowed = layout.can_choose(live)
        edits = []
        for key in keys:
            if key in ARROWS:
                if allowed and live.drawing and not edits:
                    manual = self.manual
                    step = (
                        manual[0] if manual and manual[1] is None else self.shown_step
                    )
                    self.manual = (step - 1 + ARROWS[key]) % 5 + 1, None
            elif allowed or key not in ("\r", "\n"):
                edits.append(key)
        if not edits:
            return None
        if self.state == "offline" and any(key.strip() for key in edits):
            self.entry.text = ""  # Only Enter tries the same token again.
        previous = self.entry.text
        action = self.entry.feed(edits, self.back)
        if previous or self.entry.text or self.state != "wait":
            self.idle_since = self.manual = None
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
        if done:
            return self.entry.text


def with_token(data, token, *, rejected=""):
    """Update the token setting while preserving the rest of the file."""
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise SetupError(".env must be UTF-8 before the token can be saved.") from None
    offset = int(text.startswith("\ufeff"))
    bindings = []
    empty_count = 0
    position = None
    token_count = 0
    replacement = None
    for binding in parse_stream(io.StringIO(text)):
        original = binding.original.string
        if binding.key is not None:
            bindings.append((binding.key, binding.value))
        if binding.key == TOKEN_KEY:
            token_count += 1
            if rejected and binding.value == rejected:
                line = REPLACEABLE_TOKEN_LINE.fullmatch(original)
                if line and line["value"] == rejected and "${" not in rejected:
                    start, end = line.span("value")
                    replacement = offset + start, offset + end
            match = EMPTY_TOKEN_LINE.match(original)
            position = offset + match.end() if match else None
            empty_count += match is not None
        offset += len(original)

    if rejected:
        if token_count == 1 and replacement is not None:
            start, end = replacement
            updated = text[:start] + token + text[end:]
            if keeps_settings(bindings, updated, {TOKEN_KEY: token}):
                return updated.encode("utf-8")
    else:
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
    with_identity=False,
    rejected="",
):
    """Return the saved token (or an empty string), optionally with the bot identity."""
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
            updated = with_token(data, token, rejected=rejected)
            if rejected:
                replace_env(
                    path, original, updated, lambda temp: shutil.copymode(path, temp)
                )
            else:
                replace_env(path, original, updated)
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

    screen = TokenScreen(
        check, save, actor or shared_actor(), language, back=back, rejected=rejected
    )
    if keys is not None:
        token = run_page(screen, keys, refresh=True, finish=screen.finish)
    else:
        with keyboard() as keyboard_keys:
            token = run_page(screen, keyboard_keys, refresh=True, finish=screen.finish)
    return (token, screen.identity) if with_identity else token
