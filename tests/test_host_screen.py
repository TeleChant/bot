import contextlib
import io
import json
import logging
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import segno

import bot
import tests  # Installs the guard.
import host_screen
import owner

CODE = "ABCD2345"
LINK = f"https://t.me/{'a' * 32}?start={CODE}"
TEXT = f"Send {CODE}, or open this link:\n{LINK}\n"
WORDS = ["Become the owner", "", f"@{'a' * 32}", CODE, "x" * 33]
WIDE = os.terminal_size((80, 24))


class Screen(io.StringIO):
    def __init__(self, terminal=True, encoding="utf-8"):
        super().__init__()
        self.terminal, self.name = terminal, encoding

    encoding = property(lambda self: self.name)

    def isatty(self):
        return self.terminal

    def fileno(self):
        return 1


def cells(printed):
    """Read the colors back as rows of dark cells."""
    result = []
    for line in printed.splitlines():
        found = re.findall(r"\033\[38;5;(\d+)m\033\[48;5;(\d+)m([ ▀])", line)
        for half in zip(*((int(a == "16"), int(b == "16")) for a, b, _ in found)):
            result.append(list(half))
    return result


class HostScreenTest(unittest.TestCase):
    def show(self, screen, size=WIDE, environment=None):
        environment = {"TERM": "xterm-256color"} if environment is None else environment
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(host_screen.os, "get_terminal_size", return_value=size),
            patch.object(host_screen.sys, "stdout", screen),
        ):
            host_screen.show(TEXT, WORDS, LINK)
        printed = screen.getvalue()
        self.assertEqual(printed.splitlines()[-1], LINK)
        if printed == TEXT:
            return ""
        self.assertEqual(printed.count(LINK), 1)
        for word in WORDS:
            self.assertIn(word, printed)
        return printed.removesuffix(LINK + "\n")

    @unittest.skipIf(os.name == "nt", "Windows asks the console for colors")
    def test_a_terminal_shows_the_link_as_a_code_with_fixed_colors(self):
        code = self.show(Screen())
        for line in code.splitlines():
            self.assertTrue(line.startswith("\033[38;5;231m\033[48;5;231m "))
            self.assertRegex(line, r"\x1b\[0m[^\x1b]*\Z")
        grid = cells(code)
        inner = [row[4:-4] for row in grid[4:]][: len(grid[0]) - 8]
        expected = segno.make(LINK, error="l", micro=False).matrix
        self.assertEqual(inner, [[int(bool(cell)) for cell in row] for row in expected])
        size = len(expected) + 8
        self.assertTrue(all(len(row) == size for row in grid))
        dark = [
            (y, x) for y, row in enumerate(grid) for x, cell in enumerate(row) if cell
        ]
        for axis in zip(*dark):
            self.assertEqual((min(axis), max(axis)), (4, size - 5))
        self.assertGreaterEqual(len(grid), size)

    @unittest.skipIf(os.name == "nt", "Windows asks the console for colors")
    def test_only_a_suitable_terminal_gets_more_than_text(self):
        color = {"TERM": "xterm-256color"}
        for name, terminal, encoding, size, environment, suitable in (
            ("usual", True, "utf-8", WIDE, color, True),
            ("a file", False, "utf-8", WIDE, color, False),
            ("small", True, "utf-8", os.terminal_size((60, 24)), color, False),
            ("characters", True, "ascii", WIDE, color, False),
            ("no color", True, "utf-8", WIDE, {**color, "NO_COLOR": "1"}, False),
        ):
            with self.subTest(name=name), self.assertNoCode():
                code = self.show(Screen(terminal, encoding), size, environment)
                self.assertEqual(bool(code), suitable)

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

    @unittest.skipIf(os.name == "nt", "Windows asks the console for colors")
    def test_any_failure_leaves_the_text_and_keeps_the_code_out_of_the_log(self):
        failure = ValueError(LINK)
        for target, name in (
            (segno, "make"),
            (host_screen, "draw"),
            (host_screen, "understands_colors"),
        ):
            with (
                self.subTest(name=name),
                self.assertNoCode() as logs,
                patch.object(target, name, side_effect=failure),
            ):
                self.assertEqual(self.show(Screen()), "")
                self.assertIn("ValueError", logs.getvalue())
        with self.assertNoCode(), patch.dict("sys.modules", {"segno": None}):
            self.assertEqual(self.show(Screen()), "")

    def test_a_new_code_says_that_the_previous_one_no_longer_works(self):
        with tempfile.TemporaryDirectory() as folder:
            screen = io.StringIO()
            with contextlib.redirect_stdout(screen):
                registration = owner.OwnerRegistration(
                    "", None, Path(folder) / "owner.local.json"
                )
                registration.open("test_bot")
                first = screen.getvalue()
                registration.issue()
        self.assertNotIn("no longer work", first)
        second = screen.getvalue().removeprefix(first)
        self.assertTrue(second.startswith("The previous code and link no longer work."))
        self.assertEqual(len(re.findall(r"\?start=", second)), 1)


class FirstSetupTest(unittest.TestCase):
    ACTIVE, WAITING = '{"initialized": true}', '{"initialized": false}'

    def start(self, owner=None, group=None, *, named=False, unfinished=False, cli=True):
        """Return the next steps and the problems that the host sees."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data, workspace = root / "data", root / "ComfyUI"
            data.mkdir()
            if unfinished:
                bot.install_marker(workspace).touch()
            for name, text in (("owner.local.json", owner), ("rooms.-100.json", group)):
                if text is not None:
                    (data / name).write_text(text)
            environment = {"COMFYUI_DIR": str(workspace)} if named else {}
            with (
                patch.multiple(
                    bot,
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
                stage = bot.setup_stage()
                steps = stage and bot.next_steps(stage, False)
                return steps, "\n".join(bot.startup_issues(stage))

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

    def test_what_is_missing_later_is_a_problem(self):
        owner = '{"owner_id": 7}'
        for name, state, options in (
            ("in use", (owner, self.ACTIVE), {}),
            ("damaged owner", ("{", None), {}),
            ("damaged group", (owner, "["), {}),
            ("named folder", (owner,), {"named": True}),
        ):
            with self.subTest(name=name):
                steps, issues = self.start(*state, **options)
                self.assertFalse(steps)
                self.assertIn("ComfyUI workspace missing", issues)
        _, issues = self.start(cli=False)
        self.assertIn("comfy-cli executable missing", issues)


if __name__ == "__main__":
    unittest.main()
