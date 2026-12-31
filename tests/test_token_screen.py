"""Entering the token in a real terminal, with a made-up Telegram and token."""

import io
import logging
import os
import re
import stat
import sys
import time
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPException
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import segno

from tests.terminal import TerminalCase, folder
from app import main as bot
from app.host import setup_layout, token_art
from app.host.host_screen import Actor, fits
from app.host.live import CONTROL, parts, redraw, width
from app.setup.token_screen import BOTFATHER, STEP_HOLD, TokenScreen
from app.translations import LANGUAGES, translate

SECRET = "MADE_up-secret_0123456789_abcdefghi"
TOKEN = f"8123456789:{SECRET}"
OTHER = f"9123456789:{SECRET}"
PROGRAM = """
import logging, os, pathlib, sys, time
import tests
logging.basicConfig(level=logging.DEBUG)
from app.setup import token_screen
if os.environ.get("LONG_SUCCESS"):
    token_screen.DONE_SECONDS = 10
def fail(*_, **__):
    raise OSError("made up")
# FAILURE
calls = []
def check(token):
    calls.append(token)
    if int(sys.argv[2]):
        print("awaiting token check", flush=True)
        while not (pathlib.Path(sys.argv[1]) / "continue").exists():
            time.sleep(0.02)
    if len(calls) <= int(sys.argv[3]):
        raise OSError("no answer")
    return "test_bot" if token.startswith("8") else None
print("begin")
token = token_screen.ask_token(pathlib.Path(sys.argv[1]), check)
print("CHECKED", len(calls), "GOT", len(token), flush=True)
"""
EXAMPLE = b"# Get a token.\nTELEGRAM_BOT_TOKEN=\n\n# COMFY_IDLE_MINUTES=15\n"


class TokenTerminalTest(TerminalCase):
    def ask(
        self, *, wait=0, failures=0, environment=None, before=(), failure="", **size
    ):
        self.root = folder(self)
        (self.root / ".env.example").write_bytes(EXAMPLE)
        environment = {"COLORTERM": "truecolor"} if environment is None else environment
        change = (
            f"import live, signal, threading\n{failure} = fail\n" if failure else ""
        )
        command = [sys.executable, "-c", PROGRAM.replace("# FAILURE", change)]
        command += [str(self.root), str(wait), str(failures)]
        self.start(*before, *command, environment=environment, **size)
        self.read("begin")

    def files(self):
        return sorted(item.name for item in self.root.iterdir())

    def check_secret(self):
        self.assertFalse(SECRET[:12] in self.output)
        self.assertFalse(TOKEN[4:14] in self.output)

    def saved(self):
        path = self.root / ".env"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.files(), [".env", ".env.example"])
        return path.read_bytes()

    def test_a_pasted_token_is_checked_and_saved(self):
        self.ask(columns=9, lines=5)
        self.read("The")
        self.type(f"  \n {TOKEN[:12]}\r".encode())
        self.read()
        self.assertEqual(self.files(), [".env.example"])
        self.resize(40, 10)
        self.read("8123••••••••")
        self.resize(30, 8)
        self.read("Enlarge it")
        self.type(b"\r")
        self.read()
        self.assertEqual(self.files(), [".env.example"])
        self.resize(80, 24)
        self.read("╭─ Paste your bot's token here")
        self.read("8123••••••••")
        started = time.monotonic()
        self.type(f"{TOKEN[12:]} \r\nsecond line\n".encode())
        self.read("GOT")
        self.assertGreaterEqual(time.monotonic() - started, 2.5)
        self.assertEqual(self.ended(), 0)
        self.assertIn(f"CHECKED 1 GOT {len(TOKEN)}", self.plain)
        self.assertNotIn("second line", self.output)
        self.check_secret()
        self.assertTrue(
            self.saved() == EXAMPLE.replace(b"TOKEN=", b"TOKEN=" + TOKEN.encode())
        )

    def test_wrong_tokens_and_a_lost_network_can_be_tried_again(self):
        self.ask(
            failures=1, environment={"COLORTERM": "truecolor", "LONG_SUCCESS": "1"}
        )
        self.read("BotFather")
        self.read()
        start = len(self.output)
        self.type(b"\x1b[D")
        self.read()
        updates = re.findall(
            r"\033\[(\d+);1H(.*?)(?=\033\[\d+;1H|\Z)",
            self.output[start:],
            re.S,
        )
        self.assertTrue(any("\033[1G" in line for _, line in updates))
        self.assertTrue(
            any(
                re.search(r"\033\[(?:59|6[0-9]|7[0-9])G", line)
                for row, line in updates
                if 4 <= int(row) <= 19
            )
        )
        self.assertFalse(
            any("\033[28G" in line for row, line in updates if 5 <= int(row) <= 19)
        )
        for typed, key in (
            ("hello\n", "bad"),
            (f"{TOKEN}\n", "offline"),
            (f"zz\x7f\x7f{OTHER}\n", "bad"),  # This replaces the token before.
        ):
            self.output = ""
            self.type(typed.encode())
            self.read(translate("en", f"host_token_{key}"))
            self.assertEqual(self.files(), [".env.example"])
            self.check_secret()
        self.type(b"\x1b[A\x1b[D" + TOKEN.encode() + b"xy\x7f\x7f\r")
        self.read(translate("en", "host_token_success"))
        self.type(b"\r")
        self.read("GOT", seconds=3)
        self.assertEqual(self.ended(), 0)
        self.assertIn("CHECKED 3", self.plain)
        self.assertTrue(TOKEN.encode() in self.saved())
        self.check_secret()

    def test_leaving_keeps_nothing(self):
        self.ask(wait=1)
        self.read("BotFather")
        self.type(TOKEN.encode() + b"\n")
        self.read("awaiting token check")
        self.type(b"\x03")
        self.assertEqual(self.ended(), 130)
        self.assertNotIn("Traceback", self.output)
        self.assertNotIn("KeyboardInterrupt", self.output)
        self.check_secret()
        self.assertEqual(self.files(), [".env.example"])


class TokenFrameTest(unittest.TestCase):
    def test_first_phone_step_plane_keeps_its_shape_with_new_palette(self):
        original = (
            "           s",
            "       sssss",
            "    sssswws",
            "ssssswwwass",
            "  swwaaasss",
            "   aaaassss",
            "    aa sss",
            "    a    s",
        )
        palette = {"s": (255, 246, 222), "a": (214, 196, 170), "w": (255, 246, 190)}
        gradient = ((255, 169, 124), (239, 146, 166), (157, 131, 202))
        background = {}
        setup_layout.phone_shell(background, 58, 7, 21, 31)
        pixels, _ = token_art.phone_step(1, 0, "Start")
        for column in range(12):
            painted = 0
            for row, line in enumerate(original):
                pixel = (63 + column, 14 + row)
                mark = line.ljust(12)[column]
                expected = background.get(pixel)
                if mark != " ":
                    painted += 1
                    expected = (
                        gradient[column // 4]
                        if mark == "s" and painted <= 2
                        else palette[mark]
                    )
                self.assertEqual(pixels.get(pixel), expected, pixel)

    @patch.dict(os.environ, {"COLORTERM": "truecolor"})
    def test_phone_steps_fit_every_state_and_language_in_both_layouts(self):
        fake_entry = TOKEN
        for language in LANGUAGES:
            for state in ("wait", "watch", "typing", "check", "bad", "offline", "ok"):
                screen = TokenScreen(None, None, Actor(0), language, back=True)
                screen.name = "a" * 80
                screen.state = "wait" if state in ("watch", "typing") else state
                if state not in ("wait", "watch", "bad"):
                    screen.entry.text = fake_entry
                screen.rejected = "8123" + "•" * (len(fake_entry) - 4)
                for step in range(1, 6):
                    seconds = (180 if state == "watch" else 0) + (step - 1) * 2.4 + 0.01
                    screen.manual = step, seconds
                    for columns, rows in ((80, 24), (40, 10)):
                        with self.subTest(
                            language=language, state=state, step=step, columns=columns
                        ):
                            lines = screen(seconds, columns, rows).lines
                            self.assertEqual(len(lines), rows)
                            if columns == 80:
                                self.assertTrue(fits(lines, columns, rows))
                            for line in lines:
                                end = 0
                                for start, span in parts(line):
                                    self.assertGreater(start, end)
                                    end = start - 1 + width(span)
                                self.assertLessEqual(end, columns)
                            shown = CONTROL.sub(
                                "",
                                "\n".join(
                                    "".join(span for _, span in parts(line))
                                    for line in lines
                                ),
                            )
                            self.assertIn(BOTFATHER, shown)
                            if state in ("wait", "watch", "typing"):
                                self.assertIn(
                                    translate(language, "host_token_paste"), shown
                                )
                            if state != "ok":
                                self.assertIn(f"{step}/5", shown)
                                action = translate(language, f"host_token_step_{step}")
                                self.assertIn(
                                    "".join(action.split()), "".join(shown.split())
                                )
                            if state not in ("wait", "watch"):
                                self.assertIn("8123••••", shown)
                            for secret in (SECRET[:12], fake_entry[4:10]):
                                self.assertFalse(secret in shown)
                            if state == "ok":
                                found = translate(language, "host_token_found")
                                heading = (
                                    lines[0]
                                    if columns == 40
                                    else CONTROL.sub("", dict(parts(lines[1]))[28])
                                )
                                self.assertTrue(heading.startswith(found + "  @a"))
                                self.assertTrue(heading.endswith("…"))
                                self.assertNotIn(f"{step}/5", shown)
                                self.assertIn(
                                    translate(language, "host_token_success"), shown
                                )
                                self.assertIn(
                                    translate(language, "host_token_continue"), shown
                                )

    @patch.dict(os.environ, {"COLORTERM": "truecolor"})
    def test_qr_modules_stay_fixed_while_the_portrait_and_phone_update(self):
        expected = [
            [(0, 0, 0) if cell else (255, 255, 255) for cell in row]
            for row in segno.make(BOTFATHER, error="l", micro=False).matrix_iter(
                border=2
            )
        ]

        def qr_pixels(lines):
            pixels = []
            for line in lines[4:19]:
                tile = dict(parts(line))[28]
                foreground = background = None
                upper, lower = [], []
                for style, glyph in re.findall(r"\x1b\[([0-9;]+)m|([ ▀▄])", tile):
                    if style == "0":
                        foreground = background = None
                    elif style.startswith("38;2;"):
                        foreground = tuple(map(int, style.split(";")[2:]))
                    elif style.startswith("48;2;"):
                        background = tuple(map(int, style.split(";")[2:]))
                    elif glyph:
                        upper.append(foreground if glyph == "▀" else background)
                        lower.append(foreground if glyph == "▄" else background)
                pixels.extend((upper, lower))
            return pixels[:-1]

        screen = TokenScreen(None, None, Actor(0), back=True)
        previous = screen(0, 80, 24).lines
        self.assertEqual(qr_pixels(previous), expected)
        both_updated = False
        for seconds in (0.15, 0.3, 0.8, 1.0, 2.41, 4.81, 7.21, 9.61):
            current = screen(seconds, 80, 24).lines
            delta = [redraw(before, after) for before, after in zip(previous, current)]
            both_updated |= any("\033[1G" in line for line in delta[:19]) and any(
                re.search(r"\033\[(?:59|6[0-9]|7[0-9])G", line) for line in delta[3:19]
            )
            self.assertFalse(any("\033[28G" in line for line in delta[4:19]))
            self.assertEqual(qr_pixels(current), expected)
            if screen.shown_step == 3:
                self.assertEqual(
                    CONTROL.sub("", dict(parts(current[13]))[60]),
                    "│+Create a New Bot│",
                )
            previous = current
        self.assertTrue(both_updated)

    def test_idle_expression_and_manual_step_timing(self):
        screen = TokenScreen(Mock(side_effect=OSError), Mock(), Actor(0))
        live = SimpleNamespace(drawing=True, stream=None, wake=Mock())
        drop = Mock()
        with patch.object(screen.portrait, "draw", wraps=screen.portrait.draw) as draw:

            def shown(seconds, pose, step):
                lines = screen(seconds, 80, 24).lines
                self.assertEqual(draw.call_args.args[0], pose)
                self.assertIn(f"{step}/5", dict(parts(lines[1]))[28])

            for step in range(1, 6):
                shown((step - 1) * 2.4 + 0.01, "guide", step)
            screen.handle(["\033[D"], live, drop)
            shown(10, "guide", 4)
            shown(10 + STEP_HOLD - 0.01, "guide", 4)
            shown(10 + STEP_HOLD + 0.01, "guide", 5)
            screen.handle(["8"], live, drop)
            shown(20, "privacy", 5)
            screen.handle(["\x15"], live, drop)
            shown(21, "guide", 1)
            shown(201, "watch", 1)
            screen.handle(list("wrong\n"), live, drop)
            shown(202, "oops", 5)
            screen.handle(list(TOKEN + "\n"), live, drop)
            shown(203, "signal", 5)
            screen.handle(["\x15"], live, drop)
            shown(204, "guide", 1)
            screen(204.1, 80, 24)
            screen.state = "check"
            screen(204.2, 80, 24)
            screen.state = "ok"
            with patch.object(
                screen.portrait, "picture", wraps=screen.portrait.picture
            ) as picture:
                screen(204.3, 80, 24)
                player = screen.portrait.player
                self.assertEqual(player.segment, "loop")
                self.assertEqual(
                    picture.call_args.args[0],
                    player.actions.states["linked"]["loop"].rows[0][0],
                )

        for kind, actor in (("cat", 6), ("girl", 0), ("butler", 12)):
            with self.subTest(kind=kind):
                screen = TokenScreen(None, None, Actor(actor))
                with patch.object(
                    screen.portrait, "picture", wraps=screen.portrait.picture
                ) as picture:
                    screen(0, 80, 24)
                    player = screen.portrait.player

                    def check_step(seconds, step):
                        screen(seconds, 80, 24)
                        self.assertEqual(screen.shown_step, step)
                        segment = player.actions.states["guide"][player.segment]
                        row = segment.rows[step - 1 if kind == "cat" else 0]
                        index = int((seconds - player.began) / segment.interval + 1e-9)
                        self.assertEqual(
                            picture.call_args.args[0], row[index % len(row)]
                        )

                    for step in range(1, 6):
                        start = (step - 1) * 2.4
                        check_step(start, step)
                        if step < 5:
                            for offset in (0.5, 1, 1.5, 2):
                                screen(start + offset, 80, 24)
                    began = player.began
                    self.assertEqual(player.segment, "loop")
                    screen.handle(["\033[D"], live, drop)
                    check_step(9.6, 4)
                    self.assertEqual((player.segment, player.began), ("loop", began))
                    screen.handle(["\033[C"], live, drop)
                    check_step(9.6, 5)
                    self.assertEqual((player.segment, player.began), ("loop", began))


class TokenFileTest(unittest.TestCase):
    def test_an_error_of_telegram_never_holds_the_token(self):
        address = f"https://api.telegram.org/bot{TOKEN}/getMe"
        for error, known in (
            (
                HTTPError(
                    address,
                    401,
                    address,
                    {},
                    io.BytesIO(b'{"ok":false,"error_code":401}'),
                ),
                True,
            ),
            (
                HTTPError(
                    address,
                    404,
                    address,
                    {},
                    io.BytesIO(b'{"ok":false,"error_code":404}'),
                ),
                True,
            ),
            (HTTPError(address, 401, address, {}, io.BytesIO()), False),
            (
                HTTPError(address, 404, address, {}, io.BytesIO(b"<html>Login</html>")),
                False,
            ),
            (
                HTTPError(
                    address,
                    401,
                    address,
                    {},
                    io.BytesIO(b'{"ok":false,"error_code":404}'),
                ),
                False,
            ),
            (
                HTTPError(
                    address,
                    401,
                    address,
                    {},
                    io.BytesIO(b'{"ok":false,"error_code":401.0}'),
                ),
                False,
            ),
            (
                HTTPError(
                    address,
                    401,
                    address,
                    {},
                    io.BytesIO(b'{"ok":false,"error_code":401}' + b" " * 4096),
                ),
                False,
            ),
            (HTTPError(address, 429, address, {}, io.BytesIO()), False),
            (HTTPError(address, 502, address, {}, io.BytesIO()), False),
            (TimeoutError(address), False),
            (HTTPException(address), False),
            (ValueError(address), False),
        ):
            logs, shown = io.StringIO(), io.StringIO()
            handler = logging.StreamHandler(logs)
            logging.getLogger().addHandler(handler)
            self.addCleanup(logging.getLogger().removeHandler, handler)
            with (
                self.subTest(error=type(error).__name__),
                patch.object(bot, "telegram_request", side_effect=error),
                redirect_stdout(shown),
                redirect_stderr(shown),
            ):
                text = ""
                try:
                    self.assertIsNone(bot.bot_name(TOKEN))
                    self.assertTrue(known)
                except OSError as raised:
                    self.assertFalse(known)
                    self.assertIsNone(raised.__cause__)
                    text = "".join(traceback.format_exception(raised)) + repr(raised)
                for place in (text, logs.getvalue(), shown.getvalue()):
                    self.assertFalse(SECRET in place)


if __name__ == "__main__":
    unittest.main()
