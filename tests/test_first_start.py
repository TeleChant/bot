"""First startup and explicit setup with isolated host files and fake Telegram."""

import errno
import io
import json
import os
import stat
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
from contextlib import nullcontext

import bot
from owner import OwnerRegistration
from owner_language import OwnerLanguage
from tests.terminal import TerminalCase, folder
from translations import translate

PROGRAM = """
import os, sys, threading, time
from contextlib import nullcontext
from pathlib import Path
import bot
import data_files
import owner_language
import token_screen
if os.environ.get("FAIL_LANGUAGE_SAVE"):
    def fail_language_save(*_):
        raise PermissionError
    owner_language.write_json = fail_language_save
from types import SimpleNamespace
from owner import OwnerRegistration
if os.environ.get("SPLIT_KEY"):
    select = token_screen.select.select
    def wait_for_escape(*args):
        os.write(1, b"Escape prefix read\\n")
        return select(*args)
    token_screen.select = SimpleNamespace(select=wait_for_escape)
    token_screen.ESC_WAIT = 30
root = Path(sys.argv[1])
if os.environ.get("NO_POSIX_MODES"):
    import errno
    from types import SimpleNamespace
    def no_hard_links(*_):
        raise OSError(errno.ENOTSUP, "hard links unsupported")
    os.link = no_hard_links
    data_files.fstat = lambda _: SimpleNamespace(st_mode=0o700)
    original_chmod, original_stat = Path.chmod, Path.stat
    def chmod(path, mode, **kwargs):
        if path.name in ("owner.local.json", "data"):
            raise OSError(errno.EPERM, "chmod unsupported")
        original_chmod(path, mode, **kwargs)
    def fat_stat(path, **kwargs):
        facts = original_stat(path, **kwargs)
        if path.name in ("owner.local.json", "data"):
            fields = list(facts)
            fields[0] |= 0o044
            return os.stat_result(fields)
        return facts
    Path.chmod, Path.stat = chmod, fat_stat
if os.environ.get("FAIL_MODE_PROBE"):
    def fail_probe(**_):
        raise PermissionError("test probe denied")
    data_files.TemporaryFile = fail_probe
bot.DIRECTORY = root
if os.environ.get("CHECK_SAVED_TOKEN"):
    bot.load_bot_env(root / ".env")
bot.DATA = root / "data"
bot.ROOMS_FILE = bot.DATA / "rooms.json"
bot.COMFY_DIR = root / "ComfyUI"
bot.upgrade_settings = lambda *_: []
bot.comfy_configured = lambda: False
bot.startup_issues = lambda *_: []
bot.bot_name = lambda _: "test_bot"
bot.telegram_transport = nullcontext
def poll(api, idle, workers, *, actor=None, language="en", languages=None):
    registration = OwnerRegistration(
        api, lambda *_: None, bot.DATA / "owner.local.json",
        next_steps=bot.next_steps, actor=actor, language=language, languages=languages,
    )
    workers.callback(registration.screen.close)
    registration.open("test_bot")
    if registration.available and os.environ.get("CLAIM"):
        while not (root / "claim").exists():
            time.sleep(0.02)
        registration.handle_update({"message": {
            "chat": {"type": "private", "id": 42},
            "from": {"id": 42},
            "text": "/start " + registration.code,
        }})
        if registration.screen.live:
            registration.screen.live.thread.join(6)
    print("POLL", language, flush=True)
    if os.environ.get("HOLD"):
        threading.Event().wait()
bot.poll_bot = poll
bot.cli(sys.argv[2:])
"""
TOKEN_ENTRY = b"123456789:" + b"x" * 35 + b"\n"


class FirstStartTerminalTest(TerminalCase):
    def launch(self, *args, environment=None):
        self.start(
            sys.executable,
            "-c",
            PROGRAM,
            str(self.root),
            *args,
            environment=environment,
        )

    def read_language(self, language):
        self.read(translate(language, "host_language_title"))

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_first_start_and_restart_without_links_or_posix_modes(self):
        self.root = folder(self)
        environment = {
            "NO_POSIX_MODES": "1",
            "LANG": "en_US.UTF-8",
            "CLAIM": "1",
            "CHECK_SAVED_TOKEN": "1",
        }
        self.launch(environment=environment)
        self.read_language("en")
        self.type(b"\n")
        self.read("BotFather")
        self.type(TOKEN_ENTRY)
        self.read(translate("en", "host_scan"))
        (self.root / "claim").touch()
        self.read("POLL en")
        self.assertEqual(self.ended(), 0)
        warning = translate("en", "host_token_permissions")
        self.assertEqual(self.plain.count(warning), 1)
        self.assertIn(TOKEN_ENTRY.strip(), (self.root / ".env").read_bytes())
        self.assertEqual(
            json.loads((self.root / "data/owner.local.json").read_bytes()),
            {"owner_id": 42},
        )
        self.launch(environment=environment)
        self.read("POLL en")
        self.assertEqual(self.ended(), 0)
        self.assertEqual(self.plain.count(warning), 1)

        env = self.root / ".env"
        env.chmod(0o644)
        for probe_failure in ("", "1"):
            with self.subTest(probe_failure=probe_failure):
                self.launch(
                    environment={
                        "CHECK_SAVED_TOKEN": "1",
                        "FAIL_MODE_PROBE": probe_failure,
                    }
                )
                self.read("POLL en")
                self.assertEqual(self.ended(), 0)
                self.assertNotIn(warning, self.plain)
                self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o644)

    def expect_language(self, owner, language):
        self.assertEqual(
            json.loads((self.root / "data/owner-language.local.json").read_bytes()),
            {"owner_id": owner, "language": language},
        )

    def test_new_host_selects_language_then_token_then_registers(self):
        self.root = folder(self)
        self.launch(
            environment={
                "LANG": "zh_TW.UTF-8",
                "CLAIM": "1",
                "TERM": "xterm",
                "SPLIT_KEY": "1",
            }
        )
        self.read_language("zh-Hant")
        self.read("日本語")
        self.read(translate("zh-Hant", "host_language_keys"))
        self.assertIn("▀", self.output)
        self.type(b"\x1b")
        self.read("Escape prefix read")
        self.type(b"[B\r")
        self.read(translate("zh-Hans", "host_token_paste"))
        self.type(TOKEN_ENTRY)
        self.read(translate("zh-Hans", "host_scan"))
        (self.root / "claim").touch()
        self.read(translate("zh-Hans", "host_done"))
        self.read("POLL zh-Hans")
        self.assertEqual(self.ended(), 0)
        self.assert_true_token_saved()
        self.expect_language(42, "zh-Hans")

        self.root = folder(self)
        self.launch()
        self.read_language("en")
        env = self.root / ".env"
        contents = b"TELEGRAM_BOT_TOKEN=external-choice\n"
        env.write_bytes(contents)
        self.type(b"1\r")
        self.read(translate("en", "host_token_paste"))
        self.type(TOKEN_ENTRY)
        self.read("was not saved", seconds=5)
        self.assertNotEqual(self.ended(), 0)
        self.assertTrue(env.read_bytes() == contents)

        self.root = folder(self)
        self.launch(environment={"FAIL_LANGUAGE_SAVE": "1"})
        self.read_language("en")
        self.type(b"4\r")
        self.read(translate("ja", "host_language_save_failed"))
        self.read(translate("ja", "host_token_paste"))
        self.type(TOKEN_ENTRY)
        self.read("POLL ja")
        self.assertEqual(self.ended(), 0)
        self.assertNotIn(translate("ja", "host_setup_done"), self.output)
        self.assertFalse((self.root / "data/host-language.local.json").exists())

    def assert_true_token_saved(self):
        self.assertTrue(
            b"TELEGRAM_BOT_TOKEN=" + TOKEN_ENTRY in (self.root / ".env").read_bytes()
        )
        self.assertNotIn("x" * 20, self.output)

    def test_esc_returns_to_language_and_keeps_the_new_choice_after_exit(self):
        self.root = folder(self)
        self.launch()
        self.read_language("en")
        self.type(b"\x132\r")
        self.read(translate("zh-Hant", "host_token_paste"))
        self.type(b"\x11")
        import termios

        self.assertFalse(termios.tcgetattr(self.main)[3] & termios.ECHO)
        self.type(b"\x1b[A")
        self.read()
        self.assertNotIn(translate("zh-Hant", "host_language_title"), self.output)
        self.type(b"\x1b")
        self.read_language("zh-Hant")
        self.type(b"4\r")
        self.read(translate("ja", "host_token_paste"))
        self.type(b"\x04")
        self.assertNotEqual(self.ended(), 0)
        self.assertEqual(
            json.loads((self.root / "data/host-language.local.json").read_bytes()),
            {"language": "ja"},
        )
        self.assertFalse((self.root / ".env").exists())
        (self.root / "data/owner.local.json").write_text('{"owner_id":42}')
        OwnerLanguage(self.root / "data/owner.local.json").choose_on_host(42, "ja")
        self.launch()
        self.read(translate("ja", "host_token_paste"))
        self.assertNotIn(translate("ja", "host_language_title"), self.output)
        self.type(b"\x1b")
        self.read_language("ja")
        self.type(b"1\r")
        self.read(translate("en", "host_token_paste"))
        self.type(b"\x03")
        self.assertEqual(self.ended(), 130)
        self.expect_language(42, "en")

    def test_setup_plain_changes_only_the_language(self):
        self.root = folder(self)
        data = self.root / "data"
        data.mkdir()
        files = {
            self.root / ".env": b"# Keep these bytes\n",
            data / "owner.local.json": b'{"owner_id":42}\n',
            data / "rooms.-100.json": b'{"initialized":true}\n',
        }
        for path, contents in files.items():
            path.write_bytes(contents)
        self.launch(
            "--setup", environment={"TERM": "dumb", "PYTHONIOENCODING": "ascii"}
        )
        self.read("4. Japanese", seconds=5)
        self.type(b"4\r")
        self.assertEqual(self.ended(), 0)
        self.assertNotIn("\x1b", self.output)
        self.assertIn("bot.py", self.output)
        self.assertNotIn("POLL", self.output)
        self.expect_language(42, "ja")
        for path, contents in files.items():
            self.assertEqual(path.read_bytes(), contents)

        self.launch("--setup", environment={"TERM": "dumb", "FAIL_LANGUAGE_SAVE": "1"})
        self.read("2. 繁體中文")
        self.type(b"2\r")
        self.read(translate("zh-Hant", "host_language_save_failed"))
        self.assertNotEqual(self.ended(), 0)
        self.assertNotIn(translate("zh-Hant", "host_setup_done"), self.output)
        self.expect_language(42, "ja")

        self.launch(environment={"TERM": "dumb", "PYTHONIOENCODING": "ascii"})
        self.read("Paste the bot token", seconds=5)
        self.type(b"\x03")
        self.assertEqual(self.ended(), 130)
        (data / "owner.local.json").unlink()
        self.launch(environment={"TELEGRAM_BOT_TOKEN": "fixture", "HOLD": "1"})
        self.read(translate("en", "host_scan"))
        self.read("POLL")
        self.type(b"\x03")
        self.assertEqual(self.ended(), 130)
        self.assertNotIn("Traceback", self.output)


class FirstStartTest(unittest.TestCase):
    def test_existing_owner_groups_or_corrupt_owner_do_not_prompt(self):
        from first_start import first_start

        for owner, groups in (
            ('{"owner_id":42}', False),
            (None, True),
            ("broken", False),
        ):
            with self.subTest(owner=owner, groups=groups):
                root = folder(self)
                path = root / "owner.local.json"
                if owner is not None:
                    path.write_text(owner)
                if groups:
                    (root / "rooms.-100.json").touch()
                with (
                    patch("first_start.ask_language") as ask,
                    patch("first_start.ask_token") as token,
                ):
                    first_start(root, path, "configured", None, interactive=True)
                ask.assert_not_called()
                token.assert_not_called()
                self.assertFalse(path.with_name("owner-language.local.json").exists())

    def test_noninteractive_without_token_exits(self):
        from first_start import first_start

        root = folder(self)
        with (
            patch("first_start.ask_language") as ask,
            self.assertRaisesRegex(SystemExit, "Set TELEGRAM_BOT_TOKEN"),
        ):
            first_start(root, root / "owner.local.json", "", None, interactive=False)
        ask.assert_not_called()
        path = root / "owner.local.json"
        path.write_text("broken")
        with (
            patch("first_start.ask_token") as token,
            self.assertRaisesRegex(SystemExit, "owner record"),
        ):
            first_start(root, path, "", None, interactive=True)
        token.assert_not_called()
        env = root / ".env"
        env.write_text("TELEGRAM_BOT_TOKEN=fixture\nOTHER=from-file\n")
        for external, expected in (
            ("", "fixture"),
            ("  ", "fixture"),
            (" other ", " other "),
        ):
            with patch.dict(
                os.environ, {"TELEGRAM_BOT_TOKEN": external, "OTHER": " "}, clear=True
            ):
                bot.load_bot_env(env)
                self.assertTrue(os.environ["TELEGRAM_BOT_TOKEN"] == expected)
                self.assertEqual(os.environ["OTHER"], " ")

        with (
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": " padded "}),
            patch.object(bot, "DIRECTORY", root),
            patch.object(bot, "upgrade_settings", return_value=[]),
            patch.object(
                bot, "first_start", return_value=("fixture", None, "ja", None)
            ) as start,
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "next_steps", return_value=[]),
            patch.object(bot, "startup_issues", return_value=[]),
            patch.object(bot, "telegram_transport", side_effect=nullcontext),
            patch.object(bot, "poll_bot", return_value=None) as poll,
        ):
            with (
                self.subTest("background without stdout"),
                patch("sys.stdout", None),
                patch("token_screen.file_modes_unsupported", return_value=True),
                self.assertLogs(level="WARNING") as logs,
            ):
                bot.run_bot()
                poll.assert_called_once()
                self.assertEqual(
                    logs.output,
                    ["WARNING:root:" + translate("en", "host_token_permissions")],
                )
            if os.name != "nt":
                for mode in (0o000, 0o400, 0o600, 0o700):
                    warning = (
                        self.assertLogs(level="WARNING")
                        if mode == 0o700
                        else self.assertNoLogs(level="WARNING")
                    )
                    with (
                        self.subTest(probe_mode=oct(mode)),
                        patch("sys.stdout", None),
                        patch(
                            "data_files.os.fchmod",
                            side_effect=PermissionError(errno.EPERM, "denied"),
                        ),
                        patch("data_files.fstat", return_value=Mock(st_mode=mode)),
                        warning as logs,
                    ):
                        bot.run_bot()
                        if logs is not None:
                            self.assertEqual(
                                logs.output,
                                [
                                    "WARNING:root:"
                                    + translate("en", "host_token_permissions")
                                ],
                            )
                for mask in (0o277, 0o777):
                    with (
                        self.subTest(umask=oct(mask)),
                        patch("token_screen.say") as say,
                        self.assertNoLogs(level="WARNING"),
                    ):
                        previous = os.umask(mask)
                        try:
                            bot.run_bot()
                        finally:
                            os.umask(previous)
                        say.assert_not_called()
        self.assertTrue(start.call_args.args[2] == " padded ")

    def test_telegram_choice_wins_over_host_choice(self):
        root = folder(self)
        host = root / "host-language.local.json"
        host.write_text('{"language":"ja"}')
        registration = OwnerRegistration("", None, root / "owner.local.json")
        registration.languages.choose(42, "zh-Hant")
        with patch.object(registration.screen, "waiting"):
            registration.open("test_bot")
        self.assertEqual(registration.claim(42, registration.code), "owner_registered")
        self.assertEqual(registration.registration_reply, ("zh-Hant", True))
        self.assertEqual(registration.languages.read(42), "zh-Hant")
        self.assertFalse(host.exists())

    def test_returning_owner_keeps_their_saved_language(self):
        root = folder(self)
        owner_path = root / "owner.local.json"
        languages = OwnerLanguage(owner_path)
        languages.choose_on_host(42, "zh-Hant")
        languages = OwnerLanguage(owner_path)
        languages.choose_on_host(None, "ja")
        registration = OwnerRegistration("", None, owner_path)
        with patch.object(registration.screen, "waiting"):
            registration.open("test_bot")
        self.assertEqual(registration.claim(42, registration.code), "owner_registered")
        self.assertEqual(registration.registration_reply, ("zh-Hant", True))
        self.assertEqual(languages.read(42), "zh-Hant")
        self.assertFalse((root / "host-language.local.json").exists())

        root = folder(self)
        owner_path = root / "owner.local.json"
        request = Mock()
        registration = OwnerRegistration("", request, owner_path)
        registration.languages.choose_on_host(None, "ja")
        with (
            patch.object(registration.screen, "waiting"),
            patch.object(registration.screen, "linked"),
            patch("owner_language.write_json", side_effect=PermissionError) as save,
        ):
            registration.open("test_bot")
            self.assertTrue(
                registration.handle_update(
                    {
                        "message": {
                            "chat": {"type": "private", "id": 42},
                            "from": {"id": 42},
                            "text": registration.code,
                        }
                    }
                )
            )
        save.assert_called_once()
        self.assertEqual(registration.registration_reply, ("ja", True))
        self.assertEqual(
            request.call_args.args[2]["text"],
            "\n".join(
                translate("ja", key)
                for key in ("owner_registered", "owner_language_unsaved")
            ),
        )
        self.assertFalse(list(root.glob("host-language*.local.json")))
        restored = OwnerRegistration("", None, owner_path)
        self.assertIsNone(restored.languages.read(42))
        owner_path.unlink()
        replacement = OwnerRegistration("", None, owner_path)
        with patch.object(replacement.screen, "waiting"):
            replacement.open("test_bot")
        self.assertEqual(replacement.claim(43, replacement.code), "owner_registered")
        self.assertEqual(replacement.registration_reply, ("en", False))

        for previous in (None, "zh-Hant"):
            with self.subTest(readback_failed=True, previous=previous):
                root = folder(self)
                owner_path = root / "owner.local.json"
                languages = OwnerLanguage(owner_path)
                if previous:
                    languages.choose_on_host(42, previous)
                registration = OwnerRegistration("", None, owner_path)
                registration.languages.choose_on_host(None, "ja")
                with patch.object(registration.screen, "waiting"):
                    registration.open("test_bot")
                with patch("owner.read_owner", side_effect=PermissionError):
                    reply = registration.claim(42, registration.code)
                self.assertEqual(reply, "owner_code_invalid")
                self.assertFalse(registration.is_owner(42))
                self.assertFalse(registration.available)
                self.assertFalse((root / "host-language.local.json").exists())

                restored = OwnerRegistration("", None, owner_path)
                self.assertTrue(restored.is_owner(42))
                self.assertEqual(restored.languages.read(42), previous or "ja")

    def test_setup_refuses_a_running_bot_and_can_reopen_a_stale_lock(self):
        from first_start import runtime_lock

        root = folder(self)
        with (
            runtime_lock(root) as held,
            patch.object(bot, "DATA", root),
            patch("bot.interactive_terminal", return_value=True),
            patch("first_start.ask_language") as ask,
            patch.object(sys, "stdout", io.StringIO()) as output,
        ):
            self.assertTrue(held)
            with self.assertRaises(SystemExit):
                bot.cli(["--setup"])
            self.assertIn("running", output.getvalue())
        ask.assert_not_called()
        if os.name != "nt":
            with (
                patch.object(bot, "DATA", root),
                patch("bot.interactive_terminal", return_value=True),
                patch("fcntl.flock", side_effect=OSError(errno.ENOLCK, "no locks")),
                patch("bot.run_bot") as run,
                patch("bot.setup_language") as setup,
                patch.object(sys, "stdout", io.StringIO()) as output,
            ):
                bot.cli([])
                bot.cli(["--setup"])
                run.assert_called_once_with()
                setup.assert_called_once_with(root / "owner.local.json")
                self.assertEqual(output.getvalue().count("unsupported"), 2)
            for target, error in (
                ("fcntl.flock", OSError(errno.EIO, "disk error")),
                ("pathlib.Path.open", OSError(errno.EACCES, "permission denied")),
                ("first_start.open_lock_file", OSError(errno.ENOLCK, "no locks")),
                ("pathlib.Path.mkdir", OSError(errno.ENOTSUP, "unsupported")),
            ):
                with (
                    self.subTest(target=target),
                    patch.object(bot, "DATA", root),
                    patch("bot.interactive_terminal", return_value=True),
                    patch(target, side_effect=error),
                    patch("bot.run_bot") as run,
                    patch("bot.setup_language") as setup,
                ):
                    for args in ([], ["--setup"]):
                        with self.assertRaisesRegex(SystemExit, "lock"):
                            bot.cli(args)
                    run.assert_not_called()
                    setup.assert_not_called()
        script = """
import subprocess, sys
from pathlib import Path
import bot
bot.DATA = Path(sys.argv[1])
def run():
    child = subprocess.Popen([sys.executable, "-c", "import threading; threading.Event().wait()"],
                             stdout=subprocess.DEVNULL, close_fds=False)
    print(child.pid, flush=True)
    child.wait()
if sys.argv[2] == "setup":
    bot.interactive_terminal = lambda: True
    bot.setup_language = lambda _: run()
    bot.cli(["--setup"])
else:
    bot.run_bot = run if sys.argv[2] == "hold" else lambda: print("started")
    bot.main()
"""
        command = [sys.executable, "-c", script, str(root)]
        for mode in ("hold", "setup"):
            with self.subTest(mode=mode):
                with subprocess.Popen(
                    [*command, mode], stdout=subprocess.PIPE, text=True
                ) as bot_process:
                    child = int(bot_process.stdout.readline())
                    try:
                        other = subprocess.run(
                            [*command, "try"], capture_output=True, text=True, timeout=5
                        )
                        self.assertNotEqual(other.returncode, 0)
                        self.assertIn("already running", other.stdout + other.stderr)
                        self.assertEqual(set(os.listdir(root)), {"bot.lock"})
                        bot_process.kill()
                        bot_process.wait(timeout=5)
                        os.kill(child, 0)
                        restarted = subprocess.run(
                            [*command, "try"], capture_output=True, text=True, timeout=5
                        )
                        self.assertEqual(restarted.returncode, 0, restarted.stderr)
                        self.assertIn("started", restarted.stdout)
                    finally:
                        import signal

                        os.kill(child, signal.SIGTERM)
                        if bot_process.poll() is None:
                            bot_process.kill()
