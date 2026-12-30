import contextlib
import io
import itertools
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import segno

import bot
import host_screen
import live
import mascot
import owner
import tests  # Installs the guard.
from translations import LANGUAGES, translate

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


def cells(lines):
    """Read half blocks back as rows of dark cells."""
    result = []
    for line in lines:
        dark = [[], []]
        colors = [None, None]
        for change, value, mark in re.findall(
            r"\x1b\[([34]8);2;(\d+);\d+;\d+m|([ ▀])", line
        ):
            if change:
                colors[change == "48"] = int(value == "0")
            else:
                for half in (0, 1):
                    dark[half].append(colors[half])
        result += dark
    return result


class HostScreenTest(unittest.TestCase):
    def setUp(self):
        host_screen.shared_actor.cache_clear()
        self.addCleanup(host_screen.shared_actor.cache_clear)

    def frames(
        self,
        size,
        *,
        left=600,
        actor=0,
        link=LINK,
        seconds=(0,),
        rounds=1,
        language="en",
    ):
        """Return what the owner screen draws, without starting it."""
        with (
            patch.dict(os.environ, COLOR, clear=True),
            patch.object(host_screen, "can_draw", return_value=True),
            patch.object(host_screen, "terminal_size", return_value=size),
            patch.object(host_screen, "Live") as drawing,
            patch.object(host_screen, "say") as say,
        ):
            drawing.return_value.start.return_value.ended = False
            screen = host_screen.OwnerScreen(host_screen.Actor(actor), language)
            for _ in range(rounds):
                screen.waiting("test_bot", CODE, lambda: left, 600, TEXT, link)
            if not drawing.called:
                say.assert_called_with(TEXT)
                return None
            say.assert_not_called()
            frame, instead = drawing.call_args.args[1:]
            if rounds > 1:
                show = drawing.return_value.start.return_value.show
                frame, instead = show.call_args.args
            self.assertEqual(instead, TEXT)
            return [frame(second, *size) for second in seconds]

    def code_in(self, lines, link=LINK):
        """Return the parts of the code: its column, and its lines."""
        with patch.dict(os.environ, COLOR, clear=True):
            expected, side = host_screen.draw_code(link)
        found = [
            (number, column)
            for number, line in enumerate(lines)
            for column, text in live.parts(line)
            if text in expected and live.width(text) == side
        ]
        columns = {column for _, column in found}
        self.assertEqual(len(columns), 1)
        start = found[0][0]
        rows = lines[start : start + len(expected)]
        shown = [dict(live.parts(line))[found[0][1]] for line in rows]
        self.assertEqual(shown, expected)
        return found

    def test_the_code_holds_exactly_the_link_with_a_light_border(self):
        for name in ("a" * 5, "a" * 25, "a" * 32):
            link = f"https://t.me/{name}?start={CODE}"
            with patch.dict(os.environ, COLOR, clear=True):
                lines, side = host_screen.draw_code(link)
            grid = cells(lines)
            matrix = segno.make(link, error="l", micro=False).matrix
            self.assertEqual(side, len(matrix) + 8)
            expected = [[0] * side] * 4
            expected += [
                [0] * 4 + [int(bool(cell)) for cell in row] + [0] * 4 for row in matrix
            ]
            expected += [[0] * side] * (len(grid) - len(expected))
            self.assertGreaterEqual(len(grid), side)
            self.assertEqual(grid, expected)

    def test_every_window_shows_the_code_the_link_and_the_character(self):
        times = [step * 0.17 for step in range(0, 100, 3)]
        for size, actor in itertools.product(SIZES, (0, 6, 12)):
            with self.subTest(size=size, actor=actor):
                frames = self.frames(size, actor=actor, seconds=times)
                places = set()
                for lines in frames:
                    self.assertTrue(host_screen.fits(lines, *size))
                    places.add(tuple(self.code_in(lines)))
                    text = "\n".join(
                        text for line in lines for _, text in live.parts(line)
                    )
                    self.assertIn(CODE, text.replace(LINK, ""))
                    self.assertIn(LINK, [live.parts(line)[0][1] for line in lines])
                self.assertEqual(len(places), 1)  # The code never moves.
                self.assertNotEqual(frames[0], frames[1])  # The character does.
                for before, after in zip(frames, frames[1:]):
                    changed = "".join(map(live.redraw, before, after))
                    number, column = next(iter(places))[0]
                    code = dict(live.parts(before[number]))[column]
                    self.assertNotIn(code, changed)

    def test_a_long_name_or_a_small_window_shows_less(self):
        link = f"https://t.me/{'a' * 32}?start={CODE}"
        (lines,) = self.frames((80, 24), link=link)
        self.code_in(lines, link)
        self.assertEqual(self.frames((60, 24)), [None])
        self.assertEqual(self.frames((80, 18)), [None])

    def test_an_expired_or_replaced_code_says_so(self):
        for size in SIZES:
            (lines,) = self.frames(size, left=0)
            text = "\n".join(t for line in lines for _, t in live.parts(line))
            self.assertIn(translate("en", "host_expired"), text)
        for size, language in itertools.product(SIZES, LANGUAGES):
            with self.subTest(size=size, language=language):
                (lines,) = self.frames(size, rounds=2, language=language)
                self.code_in(lines)
                text = "\n".join(t for line in lines for _, t in live.parts(line))
                self.assertIn(translate(language, "host_replaced"), text)
                self.assertIn("10:00", text)
                self.assertIn(CODE, text.replace(LINK, ""))
                self.assertIn(LINK, text)

    def test_the_words_fit_in_every_language(self):
        for language in LANGUAGES:
            for key in ("owner", "scan", "press", "or_send", "expired", "replaced"):
                text = translate(language, f"host_{key}")
                self.assertLessEqual(live.width(text), 36, text)
            for kind in ("girl", "cat", "butler"):
                for key in ("scan", "hey", "hurry", "typing", "bad", "offline", "ok"):
                    text = translate(language, f"host_{kind}_{key}")
                    self.assertLessEqual(live.width(text), 30, text)

    def test_only_a_suitable_terminal_gets_more_than_text(self):
        settings = (
            COLOR,
            {"TERM": "dumb"},
            {},
            {**COLOR, "NO_COLOR": "1"},
        )
        for terminal, encoding, front, environment in itertools.product(
            (True, False), ("utf-8", "cp950", "ascii", None), (True, False), settings
        ):
            if os.name == "nt":
                self.skipTest("Windows asks the console for colors")
            with (
                self.subTest(
                    terminal=terminal,
                    encoding=encoding,
                    front=front,
                    environment=environment,
                ),
                self.assertNoCode(),
                patch.dict(os.environ, environment, clear=True),
                patch.object(live, "in_front", return_value=front),
                patch.object(host_screen, "terminal_size", return_value=(80, 24)),
                patch.object(host_screen.sys, "stdout", Screen(terminal, encoding)),
                patch.object(host_screen, "Live") as drawing,
            ):
                screen = host_screen.OwnerScreen()
                screen.waiting("test_bot", CODE, lambda: 600, 600, TEXT, LINK)
                suitable = (
                    terminal and front and encoding == "utf-8" and environment is COLOR
                )
                self.assertEqual(drawing.called, suitable)
                printed = host_screen.sys.stdout.getvalue()
                self.assertEqual(printed, "" if suitable else TEXT)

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

    @unittest.skipIf(os.name == "nt", "Needs a shell")
    def test_output_that_cannot_be_written_never_stops_the_bot(self):
        program = """
import logging, pathlib, resource, sys, tempfile
logging.basicConfig(level=logging.INFO)
import live, owner
def limit(size):
    if sys.argv[1] == "full":
        resource.setrlimit(resource.RLIMIT_FSIZE, (size, resource.RLIM_INFINITY))
limit(0)
live.say("Next steps:\\n")
with tempfile.TemporaryDirectory() as folder:
    registration = owner.OwnerRegistration("", None, pathlib.Path(folder) / "o.json")
    codes = []
    registration.open("test_bot")
    codes.append(registration.code)
    registration.issue()
    codes.append(registration.code)
assert len(set(codes)) == 2
limit(1000)
pathlib.Path(sys.argv[2]).write_text(" ".join(["CODES", *codes]))
limit(0)
"""
        root = Path(host_screen.__file__).parent
        with tempfile.TemporaryDirectory() as folder:
            noted = Path(folder) / "codes"
            for state, shell in (
                ("normal", '"$@" >/dev/null'),
                ("closed", '"$@" >&-'),
                ("reader gone", '{ sleep 0.3; "$@"; echo "exit $?" >&2; } | true'),
                ("full", f'"$@" >"{folder}/bot.log"'),
            ):
                with self.subTest(state=state):
                    done = subprocess.run(
                        ["/bin/sh", "-c", shell, "sh", sys.executable, "-c", program]
                        + [state, str(noted)],
                        cwd=root,
                        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(root)},
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(done.returncode, 0, done.stderr)
                    if state == "reader gone":
                        self.assertIn("exit 0", done.stderr)
                    self.assertNotIn("Traceback", done.stderr)
                    self.assertNotIn("Exception ignored", done.stderr)
                    word, *codes = noted.read_text().split()
                    self.assertEqual((word, len(codes)), ("CODES", 2))
                    for code in codes:
                        self.assertNotIn(code, done.stderr)
                    noted.unlink()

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
                steps = "\\n".join(bot.next_steps())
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
