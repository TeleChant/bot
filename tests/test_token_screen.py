"""Entering the token in a real terminal, with a made-up Telegram and token."""

import io
import logging
import os
import re
import stat
import sys
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPException
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import segno

from tests.terminal import TerminalCase, folder
from app import main as bot
from app.host.host_screen import Actor, fits
from app.host.live import CONTROL, parts
from app.setup.token_screen import TokenScreen
from app.translations import LANGUAGES, translate

SECRET = "MADE_up-secret_0123456789_abcdefghi"
TOKEN = f"8123456789:{SECRET}"
OTHER = f"9123456789:{SECRET}"
PROGRAM = """
import logging, pathlib, sys, time
import tests
logging.basicConfig(level=logging.DEBUG)
from app.setup import token_screen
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
        self.assertNotIn(SECRET[:12], self.output)
        self.assertNotIn(TOKEN[4:14], self.output)

    def saved(self):
        path = self.root / ".env"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.files(), [".env", ".env.example"])
        return path.read_bytes()

    def test_a_pasted_token_is_checked_and_saved(self):
        self.ask(columns=9, lines=5)
        self.read("BotFather")
        self.type(f"  \n {TOKEN[:12]}".encode())
        self.resize(80, 24)
        self.read("╰───────━━━━━━───────╯")
        self.read("8123••••••••")
        self.type(f"{TOKEN[12:]} \r\nsecond line\n".encode())
        self.read("GOT")
        self.assertEqual(self.ended(), 0)
        self.assertIn(f"CHECKED 1 GOT {len(TOKEN)}", self.plain)
        self.assertNotIn("second line", self.output)
        self.check_secret()
        self.assertEqual(
            self.saved(), EXAMPLE.replace(b"TOKEN=", b"TOKEN=" + TOKEN.encode())
        )

    def test_wrong_tokens_and_a_lost_network_can_be_tried_again(self):
        self.ask(failures=1)
        self.read("BotFather")
        for typed, key in (
            ("hello\n", "bad"),
            (f"{TOKEN}\n", "offline"),
            (f"zz\x7f\x7f{OTHER}\n", "bad"),  # This replaces the token before.
        ):
            self.output = ""
            self.type(typed.encode())
            self.read(translate("en", f"host_token_{key}"))
            self.assertEqual(self.files(), [".env.example"])
        self.type(b"\x1b[A\x1b[D" + TOKEN.encode() + b"xy\x7f\x7f\r")
        self.read("GOT")
        self.assertEqual(self.ended(), 0)
        self.assertIn("CHECKED 3", self.plain)
        self.assertIn(TOKEN.encode(), self.saved())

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
    @patch.dict(os.environ, {"COLORTERM": "truecolor"})
    def test_phone_fits_in_every_language_and_stops_on_copy_when_typing(self):
        code = segno.make("https://t.me/BotFather", error="l", micro=False)
        expected = [
            [(0, 0, 0) if cell else (255, 255, 255) for cell in row]
            for row in code.matrix_iter(border=2)
        ]
        expected.append([None] * 29)

        def qr_pixels(lines, left):
            pixels = []
            for line in lines:
                tile = dict(parts(line))[left]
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
            return pixels

        for language in LANGUAGES:
            with self.subTest(language=language, columns=56):
                screen = TokenScreen(None, None, Actor(0), language, back=True)
                lines = screen.frame(0, 56, 18)
                self.assertTrue(fits(lines, 56, 18))
                text = CONTROL.sub(
                    "", "\n".join(text for line in lines for _, text in parts(line))
                )
                self.assertNotIn("╰───────━━━━━━───────╯", text)
                for step in (4, 5):
                    self.assertIn(
                        translate(language, f"host_token_step_{step}_detail"), text
                    )

            for columns, qr_left, title_left in ((80, 27, 27), (113, 50, 80)):
                with self.subTest(language=language, columns=columns):
                    screen = TokenScreen(None, None, Actor(0), language, back=True)

                    def shown(seconds, step):
                        lines = screen.frame(seconds, columns, 24)
                        self.assertTrue(fits(lines, columns, 24))
                        title = CONTROL.sub("", dict(parts(lines[0]))[title_left])
                        self.assertEqual(
                            title.strip(),
                            f"{step}/5 {translate(language, f'host_token_step_{step}')}",
                        )
                        self.assertIn(
                            "╰───────━━━━━━───────╯",
                            [text.strip() for line in lines for _, text in parts(line)],
                        )
                        self.assertEqual(qr_pixels(lines[3:18], qr_left), expected)

                    for step, seconds in enumerate((0, 2.4, 4.8, 7.21, 9.6), 1):
                        shown(seconds, step)
                    screen.handle(["8"], Mock(), Mock())
                    shown(24, 5)
                    shown(27, 5)

    def test_idle_expression_resets_after_clearing_or_retrying(self):
        actor = Actor(0)
        screen = TokenScreen(Mock(side_effect=OSError), Mock(), actor)
        live = Mock()

        def shows(seconds, state, speech, columns=113):
            lines = screen.frame(seconds, columns, 24)
            self.assertEqual(
                [dict(parts(line))[1] for line in lines[:20]],
                actor.block(state, seconds, short=True)[0],
            )
            self.assertIn(actor.says("en", speech), lines[-3])
            return lines

        def visible(lines):
            return CONTROL.sub(
                "", "\n".join(text for line in lines for _, text in parts(line))
            )

        shows(179.9, "scan", "calm")
        shows(180, "wait", "hey")
        shows(182, "wait", "hurry")
        screen.handle(["8"], live, Mock())
        self.assertIn("5/5 ", visible(shows(183, "scan", "typing")))
        screen.handle(["\x15"], live, Mock())
        shows(200, "scan", "calm")
        shows(379.9, "scan", "calm")
        shows(380, "wait", "hey")
        screen.handle(list("wrong\n"), live, Mock())
        shows(400, "bad", "bad", columns=80)
        for columns, height in ((80, 23), (60, 17), (35, 8)):
            error = screen.frame(400, columns, 24)
            self.assertEqual(len(error), height)
            contents = visible(error)
            self.assertIn(translate("en", "host_token_bad_copy"), contents)
            self.assertIn("https://t.me/BotFather", contents)
            self.assertIn("╭─", error[-3])
            self.assertIn(" > ", parts(error[-2])[1][1])
            self.assertIn("╰─", error[-1])
            self.assertNotIn("╰───────━━━━━━───────╯", contents)
        screen.handle(["\x15"], live, Mock())
        shows(401, "scan", "calm")
        screen.handle(list(TOKEN + "\n"), live, Mock())
        self.assertIn(
            "https://t.me/BotFather", visible(shows(600, "bad", "offline", 80))
        )
        screen.handle(["\x15"], live, Mock())
        shows(601, "scan", "calm")

        def checking(_):
            contents = visible(shows(602, "scan", "typing"))
            self.assertIn(translate("en", "host_token_checking"), contents)
            self.assertNotIn("https://t.me/BotFather", contents)
            return "test_bot"

        screen.check.side_effect = checking
        with patch("app.setup.token_screen.time.sleep"):
            screen.handle(list(TOKEN + "\n"), live, Mock())
        self.assertNotIn("https://t.me/BotFather", visible(shows(603, "ok", "ok", 80)))


class TokenFileTest(unittest.TestCase):
    def test_an_error_of_telegram_never_holds_the_token(self):
        address = f"https://api.telegram.org/bot{TOKEN}/getMe"
        for error, known in (
            (HTTPError(address, 401, address, {}, io.BytesIO()), True),
            (HTTPError(address, 404, address, {}, io.BytesIO()), True),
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
                    self.assertNotIn(SECRET, place)


if __name__ == "__main__":
    unittest.main()
