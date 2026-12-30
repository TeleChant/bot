"""Entering the token in a real terminal, with a made-up Telegram and token."""

import io
import logging
import os
import signal
import stat
import sys
import time
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPException
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import bot
import token_screen
from tests.terminal import TerminalCase, folder
from translations import translate

SECRET = "MADE_up-secret_0123456789_abcdefghi"
TOKEN = f"8123456789:{SECRET}"
OTHER = f"9123456789:{SECRET}"
PROGRAM = """
import logging, pathlib, sys, time
logging.basicConfig(level=logging.DEBUG)
import token_screen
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
        for paste in (f"{TOKEN}\n", f"  \n {TOKEN} \r\nsecond line\n"):
            for size in ((80, 24), (120, 30), (50, 12)):
                with self.subTest(paste=paste.replace(SECRET, "…"), size=size):
                    self.ask(columns=size[0], lines=size[1])
                    self.read("BotFather")
                    self.type(paste.encode())
                    self.read("GOT")
                    self.assertEqual(self.ended(), 0)
                    self.assertIn(f"CHECKED 1 GOT {len(TOKEN)}", self.plain)
                    self.assertNotIn("second line", self.output)
                    self.check_secret()
                    self.assertEqual(
                        self.saved(),
                        EXAMPLE.replace(b"TOKEN=", b"TOKEN=" + TOKEN.encode()),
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
        for name, act in (
            ("ctrl+c", b"\x03"),
            ("while checking", b"\x03"),
            ("sigterm", signal.SIGTERM),
            ("sighup", signal.SIGHUP),
        ):
            with self.subTest(name=name):
                self.ask(wait=int(name == "while checking"))
                self.read("BotFather")
                self.type(TOKEN.encode())
                if name == "while checking":
                    self.type(b"\n")
                    self.read("awaiting token check")
                self.read()
                if isinstance(act, bytes):
                    self.type(act)
                else:
                    os.kill(self.pid, act)
                code = {"sigterm": 143, "sighup": 129}.get(name, 130)
                self.assertEqual(self.ended(), code)
                self.assertNotIn("Traceback", self.output)
                self.assertNotIn("KeyboardInterrupt", self.output)
                self.check_secret()
                self.assertEqual(self.files(), [".env.example"])

    def test_job_control_keys_are_disabled_during_input(self):
        import termios

        self.ask()
        self.read("BotFather")
        controls = termios.tcgetattr(self.main)[6]
        disabled = bytes([os.fpathconf(self.main, "PC_VDISABLE")])
        for name in ("VSUSP", "VQUIT"):
            if hasattr(termios, name):
                self.assertEqual(controls[getattr(termios, name)], disabled)
        self.type(TOKEN[:20].encode())
        self.read(TOKEN[:4] + "•", seconds=4)
        if sys.platform == "darwin":
            self.assertEqual(controls[11], disabled)
        self.type(b"\x1a\x1c\x19")
        self.read()
        self.assertTrue(self.running())
        self.type(TOKEN[20:].encode() + b"\n")
        self.read("GOT")
        self.assertEqual(self.ended(), 0)
        self.assertIn(TOKEN.encode(), self.saved())
        self.check_secret()

    def test_a_terminal_without_drawing_hides_the_input(self):
        for environment, size in (
            ({"TERM": "dumb"}, (80, 24)),
            ({"NO_COLOR": "1"}, (80, 24)),
            (None, (30, 6)),
        ):
            with self.subTest(environment=environment, size=size):
                self.ask(environment=environment, columns=size[0], lines=size[1])
                self.read("not shown")
                self.type(b"hello\n")
                self.read("not a valid token")
                self.type(TOKEN.encode() + b"\n")
                self.read("GOT")
                self.assertEqual(self.ended(), 0)
                self.assertNotIn("\033", self.output)
                self.assertIn(TOKEN.encode(), self.saved())
                self.check_secret()

    def test_a_changed_or_unusable_file_is_never_overwritten(self):
        for original, changed in ((None, b""), (b"A=1\n", None), (b"", b"A=1\n")):
            with self.subTest(original=original, changed=changed):
                self.ask(wait=1)
                path = self.root / ".env"
                if original is not None:
                    # Start again against an existing file.
                    self.type(b"\x03")
                    self.ended()
                    path.write_bytes(original)
                    self.start(sys.executable, "-c", PROGRAM, str(self.root), "1", "0")
                self.read("BotFather")
                self.type(TOKEN.encode() + b"\n")
                self.read("awaiting token check")
                if changed is None:
                    path.unlink()
                else:
                    path.write_bytes(changed)
                (self.root / "continue").touch()
                self.read("was not saved", seconds=5)
                self.assertEqual(self.ended(), 1)
                self.assertEqual(path.read_bytes() if path.exists() else None, changed)
                self.check_secret()


class TokenFileTest(unittest.TestCase):
    def test_token_fills_a_single_effective_empty_line_or_appends(self):
        line = b"TELEGRAM_BOT_TOKEN=" + TOKEN.encode()
        for before, after in (
            (b"", line + b"\n"),
            (b"A='1'", b"A='1'\n" + line + b"\n"),
            (
                b"A=1\r\n  export TELEGRAM_BOT_TOKEN =  \r\nB=2",
                b"A=1\r\n  export TELEGRAM_BOT_TOKEN =  " + TOKEN.encode() + b"\r\nB=2",
            ),
            (b"A=1\rB=2", b"A=1\rB=2\r" + line + b"\r"),
        ):
            with self.subTest(before=before):
                self.assertTrue(token_screen.with_token(before, TOKEN) == after)
        for before in (
            b"TELEGRAM_BOT_TOKEN# keep\n",
            b'TELEGRAM_BOT_TOKEN="old" # keep\nOTHER=${TELEGRAM_BOT_TOKEN}\n',
            b"TELEGRAM_BOT_TOKEN=\nTELEGRAM_BOT_TOKEN=old\n",
            b"TELEGRAM_BOT_TOKEN=\nTELEGRAM_BOT_TOKEN=\n",
            b'NOTE="one\nTELEGRAM_BOT_TOKEN=\nlast"\n',
        ):
            with self.subTest(before=before):
                self.assertTrue(
                    token_screen.with_token(before, TOKEN) == before + line + b"\n"
                )
        with self.assertRaises(token_screen.SetupError):
            token_screen.with_token(b"\xff\xfe=1\n", TOKEN)

        before = b"TELEGRAM_BOT_TOKEN=\nOTHER=${TELEGRAM_BOT_TOKEN}\n"
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "OTHER": ""}):
            self.assertTrue(
                token_screen.with_token(before, TOKEN) == before + line + b"\n"
            )

    def test_a_file_that_cannot_be_written_stops_before_asking(self):
        root = folder(self)
        path = root / ".env"
        path.symlink_to(root / "other")
        with self.assertRaisesRegex(SystemExit, "not a regular file"):
            token_screen.read_env(path)
        path.unlink()
        path.mkdir()
        with self.assertRaisesRegex(SystemExit, "not a regular file"):
            token_screen.read_env(path)
        path.rmdir()
        if os.name != "nt" and os.getuid():
            path.write_text("A=1\n")
            path.chmod(0o400)
            with self.assertRaisesRegex(SystemExit, "cannot be read or written"):
                token_screen.read_env(path)
            path.unlink()
            root.chmod(0o500)
            self.addCleanup(root.chmod, 0o700)
            with self.assertRaisesRegex(SystemExit, "cannot be read or written"):
                token_screen.read_env(path)

    def test_no_terminal_ends_at_once(self):
        with (
            patch.object(sys, "stdin", io.StringIO()),
            patch.object(sys, "stdout", io.StringIO()),
            self.assertRaisesRegex(SystemExit, "Set TELEGRAM_BOT_TOKEN"),
        ):
            token_screen.ask_token(folder(self), None)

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
