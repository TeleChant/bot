"""Entering the token in a real terminal, with a made-up Telegram and token."""

import io
import logging
import stat
import sys
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPException
from unittest.mock import patch
from urllib.error import HTTPError

from tests.terminal import TerminalCase, folder
from app import main as bot
from app.translations import translate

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
        self.ask(columns=50, lines=12)
        self.read("BotFather")
        self.type(f"  \n {TOKEN} \r\nsecond line\n".encode())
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
