import contextlib
import io
import itertools
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import segno

import tests  # noqa: F401  Install the test guard.
from app.comfy import state
from app.host import host_screen, mascot
from app.setup import engine, owner, startup_checks
from app.translations import translate

CODE = "ABCD2345"
LINK = f"https://t.me/test_bot?start={CODE}"
TEXT = f"Send {CODE}, or open this link:\n{LINK}\n"
COLOR = {"TERM": "xterm-256color", "COLORTERM": "truecolor"}
SIZES = ((80, 24), (100, 30), (120, 30), (140, 34), (200, 60))


class Screen(io.StringIO):
    def __init__(self, terminal=True, encoding="utf-8"):
        super().__init__()
        self.terminal, self.name = terminal, encoding

    encoding = property(lambda self: self.name)

    def isatty(self):
        return self.terminal

    def fileno(self):
        return 1


class HostScreenTest(unittest.TestCase):
    def setUp(self):
        host_screen.shared_actor.cache_clear()
        self.addCleanup(host_screen.shared_actor.cache_clear)

    @contextlib.contextmanager
    def assertNoCode(self):
        """Fail if the code reaches logging or stderr."""
        errors, logs = io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(logs)
        logging.getLogger().addHandler(handler)
        level = logging.getLogger().level
        logging.getLogger().setLevel(logging.INFO)
        try:
            with contextlib.redirect_stderr(errors):
                yield logs
        finally:
            logging.getLogger().removeHandler(handler)
            logging.getLogger().setLevel(level)
        self.assertNotIn(CODE, errors.getvalue() + logs.getvalue())

    def test_any_failure_leaves_the_text_and_keeps_the_code_out_of_the_log(self):
        failure = ValueError(LINK)
        for target, name in ((segno, "make"), (mascot, "choose")):
            with (
                self.subTest(name=name),
                self.assertNoCode() as logs,
                patch.dict(os.environ, COLOR, clear=True),
                patch.object(sys, "stdout", Screen()),
                patch.object(host_screen.live, "in_front", return_value=False),
                patch.object(target, name, side_effect=failure),
                patch.object(host_screen, "say") as say,
            ):
                host_screen.OwnerScreen().waiting(
                    "test_bot", CODE, lambda: 1, 600, TEXT, LINK
                )
                say.assert_called_once_with(TEXT)
                self.assertIn("ValueError", logs.getvalue())
        with (
            self.assertNoCode(),
            patch.dict("sys.modules", {"segno": None}),
            patch.object(host_screen, "say") as say,
        ):
            host_screen.OwnerScreen().waiting(
                "test_bot", CODE, lambda: 1, 600, TEXT, LINK
            )
            say.assert_called_once_with(TEXT)

    def test_the_animation_ends_with_the_next_steps(self):
        for size, actor in itertools.product(SIZES, (0, 6, 12, None)):
            with (
                self.subTest(size=size, actor=actor),
                patch.dict(os.environ, COLOR, clear=True),
                patch.object(host_screen, "can_draw", return_value=True),
                patch.object(host_screen, "terminal_size", return_value=size),
            ):
                chosen = None if actor is None else host_screen.Actor(actor)
                screen = host_screen.OwnerScreen(chosen)
                screen.live = Mock()
                screen.linked("test_bot", "ja", ["one", "two"])
                frame, final = screen.live.show.call_args.args
                if actor is None:
                    self.assertIsNone(frame(0, *size))
                else:
                    for step in range(20):
                        shown = frame(step * 0.11, *size)
                        self.assertTrue(host_screen.fits(shown, *size))
                    seconds = screen.live.show.call_args.kwargs["seconds"]
                    self.assertEqual(seconds, host_screen.CHANT_SECONDS)
                for text in (translate("ja", "host_done"), "@test_bot", "one", "two"):
                    self.assertIn(text, final)
                self.assertTrue(final.endswith("\n"))

    def test_windows_gets_a_code_that_does_not_change(self):
        environment = {"TERM": "xterm-256color"}
        for size, drawn in (((80, 24), True), ((60, 20), False)):
            screen = Screen()
            with (
                self.subTest(size=size),
                tempfile.TemporaryDirectory() as folder,
                patch.dict(os.environ, environment, clear=True),
                patch.object(host_screen.live, "DRAWS", False),
                patch.object(host_screen, "Live", side_effect=AssertionError),
                patch.object(
                    os, "get_terminal_size", return_value=os.terminal_size(size)
                ),
                patch.object(sys, "stdout", screen),
            ):
                made = owner.OwnerRegistration(
                    "", lambda *_: None, Path(folder) / "owner.local.json"
                )
                made.open("a" * 32)
                first, start = made.code, len(screen.getvalue())
                made.issue()
                self.assertIs(sys.stdout, screen)
                shown = screen.getvalue()
                for text, code in ((shown[:start], first), (shown[start:], made.code)):
                    self.assertEqual("▀" in text, drawn)
                    self.assertIn(f"?start={code}", text.splitlines()[-1])
                self.assertIn("no longer work", shown[start:])
                before = screen.getvalue()
                message = {
                    "chat": {"id": 7, "type": "private"},
                    "from": {"id": 7},
                    "text": f"/start {made.code}",
                }
                made.handle_update({"message": message})
                self.assertEqual(made.owner, 7)
                self.assertEqual(screen.getvalue(), before)


class FirstSetupTest(unittest.TestCase):
    ACTIVE, WAITING = '{"initialized": true}', '{"initialized": false}'

    def start(self, owner=None, group=None, *, named=False, unfinished=False, cli=True):
        """Return the next steps and the problems that the host sees."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data, workspace = root / "data", root / "ComfyUI"
            data.mkdir()
            if unfinished:
                engine.install_marker(workspace).touch()
            for name, text in (("owner.local.json", owner), ("rooms.-100.json", group)):
                if text is not None:
                    (data / name).write_text(text)
            environment = {"COMFYUI_DIR": str(workspace)} if named else {}
            with (
                patch.multiple(
                    state,
                    DIRECTORY=root,
                    DATA=data,
                    COMFY_DIR=workspace,
                    COMFY_CLI=root / "comfy" if cli else None,
                    ROOMS_FILE=data / "rooms.json",
                    CHECKPOINTS=workspace / "models/checkpoints",
                    WORKFLOW=data / "workflow.local.json",
                    TAG_WORKFLOW=data / "tag-workflow.local.json",
                ),
                patch.dict(os.environ, environment, clear=True),
            ):
                stage = startup_checks.setup_stage()
                steps = "\\n".join(startup_checks.next_steps())
                return steps, "\n".join(startup_checks.startup_issues(stage))

    def test_a_first_setup_shows_the_next_steps_and_no_warnings(self):
        owner = '{"owner_id": 7}'
        for state, options, count in (
            ((), {}, 3),
            ((owner,), {}, 2),
            ((owner, self.WAITING), {}, 1),
            ((owner, self.WAITING), {"unfinished": True}, 1),
        ):
            with self.subTest(state=state, options=options):
                steps, issues = self.start(*state, **options)
                self.assertEqual(issues, "")
                self.assertIn(f"{count}. ", steps)
                self.assertNotIn(f"{count + 1}. ", steps)
                self.assertEqual("continue" in steps, bool(options))


if __name__ == "__main__":
    unittest.main()
