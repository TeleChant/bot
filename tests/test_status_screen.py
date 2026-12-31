"""Exercise the status screen without loading the development action sheets."""

import json
import os
import select
import signal
import time
import lzma
import subprocess
import sys
import unittest
from itertools import chain, repeat
from unittest.mock import patch

import tests
from tests.terminal import TerminalCase, folder

from app.host import host_screen, live, mascot, status_file, status_screen
from app.paths import PROJECT
from app.host.playback import Actions, Playback
from app.setup.install_progress import InstallProgress
from app.status import Snapshot
from app.translations import CATALOGS


def action_sheet(path, red=40):
    def state(base, *, progress=False):
        loop = [base, base + 1, base + 1]
        return {
            "in": {"ms": 100, "frames": [[0, base]]},
            "loop": {"ms": 100, "frames": [loop, loop[::-1]] if progress else [loop]},
            "out": {"ms": 100, "frames": [[base, 0]]},
        }

    states = {
        "idle_wave": state(1),
        "idle_read": state(3),
        "paint": state(5, progress=True),
        "download": state(7),
        "stop": state(9),
        "failed": state(11),
    }
    header = {
        "colors": [f"{red:02x}7aca", "fae080"],
        "steps": 2,
        "states": states,
    }
    pictures = b"".join(
        bytes((column + number) % 3 for column in range(80 * 40))
        for number in range(13)
    )
    path.write_bytes(lzma.compress(json.dumps(header).encode() + b"\n" + pictures))


class PlaybackTest(unittest.TestCase):
    def test_latest_goal_wins_and_stop_interrupts(self):
        path = folder(self) / "sheet.xz"
        action_sheet(path)
        player = Playback(Actions.load(path), choose=lambda choices: choices[0])

        def frame(state, now, share=None):
            result = player.frame(Snapshot(state, now, share=share), now)
            return result.state, result.segment, result.index, result.picture

        self.assertEqual(frame("idle", 0), ("idle_wave", "in", 0, 0))
        self.assertEqual(frame("paint", 0.11), ("idle_wave", "in", 1, 1))
        self.assertEqual(frame("download", 0.21), ("idle_wave", "out", 0, 1))
        self.assertEqual(frame("idle", 0.32), ("idle_wave", "out", 1, 0))
        self.assertEqual(frame("paint", 0.42), ("paint", "in", 0, 0))
        self.assertEqual(frame("paint", 0.63, 1), ("paint", "loop", 0, 6))
        self.assertEqual(frame("stop", 0.65), ("stop", "in", 0, 0))
        self.assertEqual(frame("download", 90), ("download", "in", 0, 0))

        self.assertEqual(frame("idle", 100), ("idle_wave", "in", 0, 0))
        for tick in range(1, 301):
            frame("idle", 100 + tick / 10)
        self.assertEqual(frame("idle", 130.05)[:2], ("idle_wave", "loop"))
        self.assertEqual(frame("idle", 130.21)[:2], ("idle_wave", "out"))
        self.assertEqual(frame("idle", 130.42), ("idle_read", "in", 0, 0))


class TextTest(unittest.TestCase):
    def test_failure_without_reason_values_and_no_private_input(self):
        root = folder(self)
        actor = mascot.characters()[0]
        action_sheet(root / f"{actor.id}.xz")
        with (
            patch.object(status_screen, "ACTIONS", root),
            patch.object(status_screen, "current_actor") as current,
            patch.dict(
                CATALOGS["en"],
                {
                    f"host_{actor.kind}_status_paint": "Drawing now",
                    f"host_{actor.kind}_offline": "Token page only",
                    "example_failure": "Try again.\n" + "Long reason. " * 15,
                    "example_next_step": "Connection failed. " * 4 + "Restart ComfyUI.",
                    f"host_{actor.kind}_status_failed": "Repair needed",
                    f"host_{actor.kind}_status_done": "Success",
                },
            ),
        ):
            current.return_value.character = actor
            for state, reason, count, jobs, expected, note, shade in (
                ("idle", None, 0, 0, "ComfyUI running", "", host_screen.GRAY),
                (
                    "idle",
                    None,
                    3,
                    2,
                    "ComfyUI running · Queued 2",
                    "3 images finished since startup",
                    host_screen.GRAY,
                ),
                (
                    "done",
                    None,
                    3,
                    0,
                    "Finished",
                    "3 images finished since startup",
                    host_screen.GREEN,
                ),
                (
                    "failed",
                    "setup_failed_space",
                    3,
                    2,
                    "Failed · Queued 2",
                    "Check Telegram messages",
                    host_screen.RED,
                ),
                (
                    "failed",
                    None,
                    0,
                    2,
                    "Failed · Queued 2",
                    "Check Telegram messages",
                    host_screen.RED,
                ),
                (
                    "failed",
                    "example_failure",
                    0,
                    2,
                    "Failed · Try again. Long reason.",
                    "Long",
                    host_screen.RED,
                ),
                (
                    "failed",
                    "example_next_step",
                    0,
                    2,
                    "Failed · Connection failed.",
                    "Connection failed. Restart ComfyUI.",
                    host_screen.RED,
                ),
                (
                    "offline",
                    None,
                    3,
                    2,
                    "Can't reach Telegram",
                    "Check this computer's network.",
                    host_screen.RED,
                ),
                (
                    "stop",
                    None,
                    0,
                    1,
                    "Stopping · 1 jobs left",
                    "Finishing the current job",
                    host_screen.YELLOW,
                ),
                (
                    "stop",
                    None,
                    0,
                    0,
                    "Stopping · 0 jobs left",
                    "Exiting. Please wait.",
                    host_screen.YELLOW,
                ),
                ("paint", None, 3, 0, "Generating 45%", "", host_screen.GRAY),
                (
                    "download",
                    None,
                    0,
                    0,
                    "Downloading 45%",
                    "Keep this window open.",
                    host_screen.GRAY,
                ),
                (
                    "fix",
                    None,
                    0,
                    0,
                    "Installing or repairing",
                    "Keep this window open.",
                    host_screen.GRAY,
                ),
            ):
                with self.subTest(state=state, reason=reason, count=count, jobs=jobs):
                    snapshot = Snapshot(
                        state,
                        0,
                        "/private/photo.png",
                        0.45,
                        finished=count,
                        reason=reason,
                    )
                    screen = status_screen.StatusScreen(
                        "test_bot", "en", root, lambda _: (True, jobs), {}
                    )
                    with patch.object(
                        status_screen.status, "now", return_value=snapshot
                    ):
                        screen.watch()
                        for columns, rows in ((80, 23), (79, 24), (20, 5), (1, 1)):
                            compact = screen(0, columns, rows).lines
                            self.assertLessEqual(len(compact), rows)
                            self.assertTrue(
                                all(live.width(line) <= columns for line in compact)
                            )
                            if columns >= 20:
                                self.assertEqual(
                                    compact[0].split()[0], expected.split()[0]
                                )
                            if columns >= 79 and reason == "example_next_step":
                                self.assertIn(CATALOGS["en"][reason], " ".join(compact))
                        lines = screen(0, 80, 24).lines
                    self.assertEqual(len(lines), 24)
                    self.assertTrue(all(live.extent(line) < 80 for line in lines))
                    first, second = (dict(line)[2] for line in lines[21:23])
                    body, detail = (
                        live.CONTROL.sub("", line).strip() for line in (first, second)
                    )
                    self.assertTrue(body.startswith(expected), body)
                    self.assertNotIn("images finished", body)
                    border = host_screen.VIOLET if shade == host_screen.GRAY else shade
                    self.assertTrue(
                        lines[20].startswith(host_screen.color("╭─", border))
                    )
                    self.assertEqual("\033" in first, shade != host_screen.GRAY)
                    if shade != host_screen.GRAY:
                        self.assertTrue(
                            first.startswith(
                                host_screen.color(" ", shade).removesuffix(live.RESET)
                            )
                        )
                    self.assertTrue(detail.startswith(note), detail)
                    note_ink = (
                        None
                        if shade in (host_screen.RED, host_screen.YELLOW)
                        else host_screen.GRAY
                    )
                    self.assertEqual("\033" in second, note_ink is not None)
                    if note_ink:
                        self.assertTrue(
                            second.startswith(
                                host_screen.color(" ", note_ink).removesuffix(
                                    live.RESET
                                )
                            )
                        )
                    self.assertNotIn("\n", detail)
                    if not note:
                        self.assertEqual(detail, "")
                    if reason in ("example_failure", "example_next_step"):
                        self.assertNotIn("Queued", body)
                        self.assertTrue(
                            body.endswith("reason.") or body.endswith("failed.")
                        )
                        self.assertEqual(
                            detail.endswith("…"), reason == "example_failure"
                        )
                    self.assertNotIn("private", body + detail)
                    self.assertNotIn("photo.png", body + detail)
                    self.assertNotIn("host_", lines[20])
                    self.assertNotIn("Token page only", lines[20])
                    self.assertEqual("Drawing now" in lines[20], state == "paint")
                    if state in ("paint", "done", "failed"):
                        speech = {
                            "paint": "Drawing now",
                            "done": "Success",
                            "failed": "Repair needed",
                        }[state]
                        self.assertIn(
                            host_screen.color(
                                f" {speech} ",
                                (
                                    host_screen.RED
                                    if state == "failed"
                                    else host_screen.YELLOW
                                ),
                            ),
                            lines[20],
                        )

            screen = status_screen.StatusScreen(
                "test_bot", "en", root, lambda _: (True, 0), {}
            )
            with (
                patch.object(status_screen, "monotonic", side_effect=[0, 0.21, 0.41]),
                patch.object(status_screen.status, "now") as snapshot,
            ):
                snapshot.return_value = Snapshot("paint", 0, share=0.45)
                screen.watch()
                screen(0, 80, 24)
                screen(0.21, 80, 24)
                began = screen.player.began
                snapshot.return_value = Snapshot("send", 0.41)
                screen.watch()
                lines = screen(0.41, 80, 24).lines
            self.assertEqual(
                (screen.player.state, screen.player.segment, screen.player.began),
                ("paint", "loop", began),
            )
            self.assertEqual(screen.player.share, 1)
            self.assertIn("Drawing now", lines[20])
            self.assertIn("Uploading to Telegram", dict(lines[21])[2])

        for language in ("ja", "zh-Hant", "zh-Hans"):
            reason = "詳" * 35 + "下一步"
            with (
                self.subTest(language=language),
                patch.dict(CATALOGS[language], {"example_failure": reason}),
            ):
                snapshot = Snapshot("failed", 0, reason="example_failure")
                first, second, _ = status_screen.status_lines(
                    language, snapshot, True, 2, 0, {}, 75
                )
                self.assertEqual(first.split(" · ", 1)[1] + second, reason)
                self.assertTrue(second.endswith("下一步"))


BOT = """
import logging, sys, time
from concurrent.futures import Future
from contextlib import nullcontext
from pathlib import Path

import tests
from app import main
from app.host import host_screen, status_screen
from app.status import status
from app.setup.owner_language import OwnerLanguage
from app.host.run_log import HOME

root = Path(sys.argv[1])
main.state.DATA = root
main.state.ROOMS_FILE = root / "rooms.json"
status_screen.ACTIONS = root
languages = OwnerLanguage(root / "owner.local.json")
main.first_start = lambda *args, **kwargs: ("123:PRIVATE_TOKEN", None, "en", languages)
pending = Future()
if (root / "watch-fixture").exists():
    real_timer = main.IdleTimer
    def timer(minutes):
        idle = real_timer(minutes)
        idle.jobs.append(pending)
        return idle
    main.IdleTimer = timer
main.comfy_configured = lambda: False
main.check_token_permissions = lambda *args: None
main.startup_issues = lambda stage: []
main.setup_stage = lambda: None
main.next_steps = lambda language: ["Program instructions"]
main.telegram_transport = nullcontext
main.run_command_updates = lambda *_: None
main.state.COMFY_RUNNING = True

def telegram(api, method, fields, **kwargs):
    if method == "getMe":
        return {"result": {"username": "test_bot", "id": 900}}
    if method == "getWebhookInfo":
        return {"result": {"url": ""}}
    if method != "getUpdates":
        return {"result": True}
    if fields.get("limit"):
        return {"result": []}
    if (root / "quick").exists():
        logging.info("plain history")
        raise SystemExit(0)
    while (root / "start_idle").exists():
        time.sleep(0.02)
    if (root / "watch-fixture").exists():
        status.delivered()
        logging.warning("%s %s%s", HOME, chr(27) + "[31m", "w" * 350)
    with status.doing("paint", "private prompt/image.png"):
        status.progress(45, 100)
        while not (root / "exit").exists():
            command = root / "command"
            if command.exists():
                text = command.read_text()
                command.unlink()
                if text.startswith("progress "):
                    status.progress(int(text.split()[1]), 100)
                    continue
                if text.startswith("language "):
                    assert languages.choose(42, text.split()[1])
                    continue
                if text == "download":
                    with status.doing("download", main.CHECKPOINT.name):
                        status.progress(3, 4)
                        while not (root / "exit").exists():
                            time.sleep(0.02)
                    break
                if text.startswith("character "):
                    host_screen.change_character(text.split()[1], root)
                logging.info("info %s", text)
                logging.warning("warning %s", text)
            time.sleep(0.02)
    pending.set_result(None)
    if (root / "crash").exists():
        raise RuntimeError("https://api.telegram.org/botPRIVATE_TOKEN")
    raise SystemExit(0)
main.telegram_request = telegram
main.cli([])
"""


class BotTerminalTest(TerminalCase):
    def fixture(self, *, damaged=False, absent=False):
        root = folder(self)
        owner = root / "owner.local.json"
        owner.write_text('{"owner_id": 42}')
        owner.chmod(0o600)
        for number, actor in enumerate(mascot.characters()):
            path = root / f"{actor.id}.xz"
            if damaged:
                path.write_bytes(b"invalid LZMA")
            elif not absent:
                action_sheet(path, 40 + number)
        return root

    def command(self, text):
        temp = self.root / "next"
        temp.write_text(text)
        temp.rename(self.root / "command")

    def test_terminal_resize_warning_and_interrupt(self):
        self.root = self.fixture()
        hold = self.root / "start_idle"
        hold.touch()
        chosen, replacement = mascot.characters()[0], mascot.characters()[-1]
        selection = self.root / host_screen.CHARACTER_FILE
        selection.write_text(json.dumps({"character": chosen.id}))
        self.start(
            sys.executable,
            "-c",
            BOT,
            str(self.root),
            columns=100,
            lines=30,
            environment={"COLORTERM": "truecolor"},
        )
        self.read("ComfyUI running")
        hold.unlink()
        self.read("Generating 45%")
        self.command("character " + replacement.id)
        self.read(f"38;2;{39 + len(mascot.characters())};122;202m")
        self.command("while drawing")
        self.read("warning while drawing")
        self.read()
        warning = self.output.index("warning while drawing")
        update = self.output[
            self.output.rfind("\033[?2026h", 0, warning) : self.output.index(
                "\033[?2026l", warning
            )
        ]
        self.assertIn("\033[?1049l", update[: update.index("warning while drawing")])
        self.assertIn("\033[?1049h", update)
        self.assertIn("Generating 45%", update)
        self.read("\033[2G\033[38;2;200;145;20m warning while drawing")
        self.assertNotIn("info while drawing", self.output)
        self.assertEqual(len(self.screen_lines), 24)
        self.resize(60, 20)
        self.command("progress 57")
        self.read("Generating 57%")
        self.command("while small")
        self.read("warning while small")
        self.read()
        self.assertEqual(
            self.screen_lines,
            [
                "Generating 57%",
                "warning while small",
                "Ctrl+C: Stop",
                "@test_bot running",
            ],
        )
        self.resize(20, 5)
        self.command("progress 68")
        self.read("Generating 68%")
        self.read()
        self.assertEqual(
            self.screen_lines,
            [
                "Generating 68%",
                "warning while small",
                "Ctrl+C: Stop",
                "@test_bot running",
            ],
        )
        self.resize(100, 30)
        self.command("progress 79")
        self.read("Generating 79%")
        self.read()
        self.assertEqual(len(self.screen_lines), 24)
        self.assertIn("Generating 79%", self.screen_lines[21])
        self.assertEqual(sum("Generating" in line for line in self.screen_lines), 1)
        self.assertNotIn("private prompt", self.output)
        self.type(b"\x03")
        self.assertEqual(self.ended(), 130)
        self.assertIn("Stopping", self.output)
        self.assertIn("Exiting. Please wait.", self.output)
        history, _ = self.screen
        self.assertIn("Program instructions", history)
        self.assertIn("warning while drawing", history)
        self.assertIn("warning while small", history)
        self.assertNotIn("info while small", history)
        self.assertIn("info while small", (self.root / "bot.log").read_text())
        self.assertNotIn("Generating", history)

    def test_no_or_broken_pictures_fall_back(self):
        for mode in ("absent", "damaged"):
            with self.subTest(mode=mode):
                self.root = self.fixture(**{mode: True})
                self.start(sys.executable, "-c", BOT, str(self.root))
                self.read("@test_bot running")
                self.command(mode)
                self.read(f"warning {mode}")
                self.read()
                self.assertEqual(self.screen_lines[0], "Generating 45%")
                self.assertIn(f"warning {mode}", self.screen_lines)
                (self.root / "exit").touch()
                self.assertEqual(self.ended(), 0)
                self.assertNotIn("Generating", self.screen[0])
                self.assertIn(f"info {mode}", (self.root / "bot.log").read_text())

    def test_log_depends_on_terminal_logging(self):
        self.root = self.fixture()
        log = self.root / "bot.log"
        log.write_bytes(b"old run\n" + b"a" * (5 * 1024 * 1024 - 8))
        log.chmod(0o644)
        self.start(sys.executable, "-c", BOT, str(self.root))
        self.read("Generating 45%")
        self.command("written privately")
        self.read("warning written privately")
        (self.root / "crash").touch()
        (self.root / "exit").touch()
        self.assertEqual(self.ended(), 1)
        text = log.read_text()
        archived = self.root / "bot.log.1"
        self.assertEqual(archived.stat().st_mode & 0o777, 0o600)
        with archived.open() as previous:
            self.assertEqual(previous.readline(), "old run\n")
        self.assertIn("Connected to Telegram as @test_bot", text)
        self.assertIn("info written privately", text)
        self.assertIn("Unhandled RuntimeError at", text)
        self.assertNotIn("PRIVATE_TOKEN", text)
        self.assertNotIn("Program instructions", text)
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("info written privately", self.output)

        redirected = self.fixture()
        (redirected / "quick").touch()
        with (redirected / "stdout.log").open("w") as output:
            subprocess.run(
                [sys.executable, "-c", BOT, str(redirected)],
                stdout=output,
                stderr=output,
                check=True,
                timeout=15,
            )
        output = (redirected / "stdout.log").read_text()
        self.assertIn("plain history", output)
        self.assertNotIn("\033[?", output)
        self.assertFalse((redirected / "bot.log").exists())

    def test_watcher_matches_bot_and_updates_character_language(self):
        self.root = self.fixture()
        (self.root / "watch-fixture").touch()
        path = self.root / status_file.FILE
        screen = status_screen.StatusScreen(
            source=lambda: status_file.read_status(path, "en")
        )

        def wait_for(predicate):
            until = time.monotonic() + 5
            while time.monotonic() < until:
                view = screen.watch()
                if view.snapshot and predicate(view):
                    return view
                time.sleep(0.05)
            self.fail(f"Status did not update: {view}")

        self.start(sys.executable, "-c", BOT, str(self.root), columns=60, lines=20)
        self.read("Generating 45% · Queued 1")
        view = wait_for(lambda view: view.snapshot.state == "paint")
        self.read()
        self.assertEqual(screen(0, 60, 20).lines[0], self.screen_lines[0])
        self.assertEqual(screen(0, 60, 20).lines[2], self.screen_lines[2])
        self.assertEqual(
            (view.snapshot.finished, view.name, view.language), (1, "test_bot", "en")
        )
        self.assertEqual(view.warning[1], "~ " + "w" * 350)
        first = view.character
        replacement = next(actor for actor in mascot.characters() if actor is not first)
        self.command(f"character {replacement.id}")
        wait_for(lambda view: view.character is replacement)
        self.command("language ja")
        changed = wait_for(lambda view: view.language == "ja")
        self.assertIs(changed.character, replacement)
        self.assertIn(CATALOGS["ja"]["host_watch_keys"], screen(0, 80, 20).lines)
        self.command("download")
        wait_for(lambda view: view.snapshot.state == "download")
        self.assertIn("SDXL 1.0", screen(0, 60, 20).lines[0])
        raw = path.read_text()
        for private in (
            "private prompt",
            "image.png",
            "PRIVATE_TOKEN",
            "safetensors",
        ):
            self.assertNotIn(private, raw)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        (self.root / "exit").touch()
        self.assertEqual(self.ended(), 0)
        self.assertTrue(json.loads(path.read_text())["stopped"])

    def test_write_failure_keeps_redirected_bot_running(self):
        root = self.fixture()
        (root / status_file.FILE).mkdir()
        (root / "quick").touch()
        result = subprocess.run(
            [sys.executable, "-c", BOT, str(root)],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        self.assertIn("Connected to Telegram as @test_bot", result.stderr)
        self.assertIn("plain history", result.stderr)
        self.assertEqual(result.stderr.count("Could not write Bot status"), 1)
        self.assertFalse((root / "bot.log").exists())

        path = folder(self) / status_file.FILE
        screen = status_screen.StatusScreen(data=root, counts=lambda _: (None, 0))
        samples = chain(
            [ValueError("Could not collect status")], repeat(screen.sample())
        )
        with (
            self.assertLogs(level="WARNING") as logs,
            patch.object(screen, "sample", side_effect=samples),
        ):
            with status_file.publish_status(path, screen):
                until = time.monotonic() + 5
                while not path.exists() and time.monotonic() < until:
                    time.sleep(0.05)
                self.assertFalse(json.loads(path.read_text())["stopped"])
            self.assertTrue(json.loads(path.read_text())["stopped"])
        self.assertEqual(
            logs.output, ["WARNING:root:Could not write Bot status (ValueError)"]
        )


WATCH = """
import os, runpy, sys
from pathlib import Path
import tests
from app.storage import data_files

data_files.DATA = Path(sys.argv[1])
def audit(event, args):
    if event == "open" and isinstance(args[0], (str, bytes)):
        path = Path(os.fsdecode(args[0]))
        assert path.name not in {".env", "bot.lock"}, path
        assert not (args[2] & (os.O_CREAT | os.O_TRUNC | os.O_APPEND)), path
    if event == "import":
        assert args[0] != "app.main" and not args[0].startswith("app.comfy"), args[0]
before = set(sys.modules)
sys.addaudithook(audit)
sys.argv = [sys.argv[2], "--watch"]
runpy.run_path(sys.argv[0], run_name="__main__")
assert sys.dont_write_bytecode
assert "app.main" not in sys.modules
assert not any(name.startswith("app.comfy") for name in sys.modules.keys() - before)
"""


def watch_record(now):
    return dict(
        status_file.record(
            status_screen.View(
                "en", Snapshot("paint", now, share=0.45), mascot.characters()[0]
            ),
            {},
        ),
        updated=now,
        stopped=False,
    )


class CharacterChangeTest(unittest.TestCase):
    def setUp(self):
        root = folder(self)
        self.path = root / status_file.FILE
        for number, actor in enumerate(mascot.characters()):
            action_sheet(root / f"{actor.id}.xz", 40 + number)
        patcher = patch.object(status_screen, "ACTIONS", root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start_screen(self):
        self.screen = status_screen.StatusScreen(
            source=lambda: status_file.read_status(self.path, "en")
        )

    def show(self, actor, now, state="paint", *, size=(100, 30), stopped=False):
        self.path.write_text(
            json.dumps(
                watch_record(now) | dict(character=actor, state=state, stopped=stopped)
            )
        )
        with (
            patch.object(status_file, "monotonic", return_value=now),
            patch.object(status_screen, "monotonic", return_value=now),
        ):
            self.screen.watch()
            return self.screen(now, *size).lines

    def switching(self, old, new):
        self.start_screen()
        self.show(old, 10)
        self.show(old, 10.21)
        self.show(new, 10.22)

    def test_change_clips_use_both_looks_and_finish_on_latest_status(self):
        with lzma.open(status_screen.CHANGE) as sheet:
            header = json.loads(sheet.readline())
            pixels = sheet.read()
        interval = header["ms"] / 1000
        cases = [
            ("girl-1", "girl-6", [("girl_dye", dict(old="girl-1", new="girl-6"))]),
            (
                "girl-4",
                "butler-2",
                [("butler_on", dict(girl="girl-4", butler="butler-2"))],
            ),
            (
                "butler-3",
                "girl-5",
                [("butler_off", dict(girl="girl-5", butler="butler-3"))],
            ),
            (
                "cat-1",
                "butler-1",
                [
                    ("cat_off.tabby", dict(girl="girl-3", cat="cat-1")),
                    ("butler_on", dict(girl="girl-3", butler="butler-1")),
                ],
            ),
            (
                "butler-2",
                "cat-5",
                [
                    ("butler_off", dict(girl="girl-3", butler="butler-2")),
                    ("cat_on.tuxedo", dict(girl="girl-3", cat="cat-5")),
                ],
            ),
            ("cat-1", "cat-2", []),
            ("butler-1", "butler-2", []),
        ]
        for cat, pattern in header["patterns"].items():
            cases.extend(
                [
                    (
                        "girl-2",
                        cat,
                        [(f"cat_on.{pattern}", dict(girl="girl-2", cat=cat))],
                    ),
                    (
                        cat,
                        "girl-6",
                        [(f"cat_off.{pattern}", dict(girl="girl-6", cat=cat))],
                    ),
                ]
            )

        for old, new, clips in cases:
            with self.subTest(old=old, new=new):
                self.switching(old, new)
                if not clips:
                    self.assertEqual(self.screen.character.id, old)
                    self.assertEqual(self.screen.player.segment, "out")
                    lines = self.show(new, 10.34)
                    standing = self.screen.player.actions.standing
                    self.assertEqual(lines[:20], self.screen.picture(standing)[1])
                began = 10.43
                for clip, roles in clips:
                    pictures = header["clips"][clip]
                    for index in (0, len(pictures) // 2, len(pictures) - 1):
                        with patch.dict(
                            CATALOGS["en"],
                            {
                                f"host_{old.split('-')[0]}_status_download": "A line of speech"
                            },
                        ):
                            lines = self.show(new, began + index * interval, "download")
                        start = pictures[index] * 3200
                        colors = []
                        for value in pixels[start : start + 3200]:
                            ink = header["inks"][value - 1] if value else None
                            if isinstance(ink, list):
                                group, key = ink
                                ink = header["looks"][roles[group]][key]
                            colors.append(tuple(bytes.fromhex(ink)) if ink else None)
                        grid = [colors[i : i + 80] for i in range(0, 3200, 80)]
                        self.assertEqual(
                            [dict(line)[1] for line in lines[:20]],
                            host_screen.halves([row[:79] for row in grid]),
                        )
                        self.assertNotIn("A line of speech", lines[20])
                        self.assertIn(
                            "Downloading 45%", live.CONTROL.sub("", dict(lines[21])[2])
                        )
                    began += len(pictures) * interval
                lines = self.show(new, began, "failed")
                self.assertIsNone(self.screen.change)
                self.assertEqual(self.screen.character.id, new)
                self.assertIn("Failed", live.CONTROL.sub("", dict(lines[21])[2]))
                if clips:
                    self.assertEqual(self.screen.player.state, "failed")
                    self.assertEqual(self.screen.player.began, began)
                self.show(new, began + 0.43, "failed")
                self.assertEqual(self.screen.player.state, "failed")

    def test_changes_cancel_or_skip_at_the_right_time(self):
        old, new, latest = "cat-1", "butler-2", "girl-5"
        for event in (
            "retarget",
            "stop",
            "resize",
            "resume",
            "unavailable",
            "empty_color",
            "first",
        ):
            with self.subTest(event=event):
                if event == "first":
                    self.start_screen()
                    with patch.object(status_screen.Changes, "load") as load:
                        self.show(new, 10)
                        load.assert_not_called()
                    latest_choice = new
                else:
                    self.switching(old, new)
                    if event in ("unavailable", "empty_color"):
                        path = self.path.with_name("change.xz")
                        if event == "empty_color":
                            with lzma.open(status_screen.CHANGE) as sheet:
                                header = json.loads(sheet.readline())
                                pixels = sheet.read()
                            first_fixed = next(
                                i
                                for i, ink in enumerate(header["inks"])
                                if isinstance(ink, str)
                            )
                            header["inks"][first_fixed] = ""
                            path.write_bytes(
                                lzma.compress(
                                    json.dumps(header).encode() + b"\n" + pixels
                                )
                            )
                        with patch.object(status_screen, "CHANGE", path):
                            self.show(new, 10.43)
                        latest_choice = new
                    else:
                        self.show(new, 10.43)
                        self.assertIsNotNone(self.screen.change)
                        if event == "retarget":
                            clip = self.screen.change
                            self.show("cat-2", 10.6)
                            self.show(latest, 10.7)
                            self.assertIs(self.screen.change, clip)
                            self.show(latest, clip.end - 0.01)
                            self.assertIs(self.screen.change, clip)
                            self.show(latest, clip.end)
                        elif event == "stop":
                            self.show(latest, 10.6, "stop")
                            self.assertEqual(self.screen.player.state, "stop")
                        elif event == "resize":
                            lines = self.show(latest, 10.6, size=(79, 30))
                            self.assertEqual(lines[0], "Generating 45%")
                            self.assertIsNone(self.screen.change)
                            self.show(latest, 10.7)
                        elif event == "resume":
                            with (
                                patch.object(
                                    status_screen, "monotonic", return_value=10.6
                                ),
                                patch.object(
                                    status_screen,
                                    "time",
                                    return_value=self.screen.change.wall_end,
                                ),
                            ):
                                self.screen.resume()
                            self.show(latest, 10.6)
                        latest_choice = latest
                self.assertIsNone(self.screen.change)
                self.assertEqual(self.screen.character.id, latest_choice)

        self.show(latest, 20, stopped=True)
        self.show(old, 21)
        self.assertIsNone(self.screen.change)
        self.assertEqual(self.screen.character.id, old)


class WatchTerminalTest(TerminalCase):
    def test_quit_interrupt_and_closed_terminal(self):
        root = folder(self)
        path = root / status_file.FILE
        for action in (b"zq", b"\x03", signal.SIGTERM, signal.SIGHUP, None):
            with self.subTest(action=action):
                path.write_text(json.dumps(watch_record(time.monotonic())))
                self.start(
                    sys.executable, "-c", WATCH, str(root), str(PROJECT / "bot.py")
                )
                self.read("Generating 45%")
                if isinstance(action, bytes):
                    self.type(action)
                elif action is not None:
                    os.kill(self.pid, action)
                else:
                    self.hangup()
                    self.assertEqual(self.tell(seconds=5).split()[:2], ["ended", "0"])
                    self.pid = None
                    continue
                self.assertEqual(self.ended(seconds=5), 0)
                self.assertNotIn("zq", self.plain)
                self.assertEqual(list(root.iterdir()), [path])

        for number in (signal.SIGINT, signal.SIGTERM):
            with subprocess.Popen(
                [sys.executable, "-c", WATCH, str(root), str(PROJECT / "bot.py")],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as viewer:
                try:
                    self.assertTrue(select.select([viewer.stdout], [], [], 5)[0])
                    self.assertIn("Generating 45%", viewer.stdout.readline())
                    self.assertFalse(
                        select.select([viewer.stdout], [], [], live.POLL * 2)[0]
                    )
                    viewer.send_signal(number)
                    self.assertEqual(viewer.communicate(timeout=5), ("", ""))
                    self.assertEqual(viewer.returncode, 0)
                finally:
                    if viewer.poll() is None:
                        viewer.kill()


class WatchFileTest(unittest.TestCase):
    def test_new_install_keeps_only_the_previous_private_log(self):
        from app.host import run_log

        root = folder(self)
        log, old = root / "install.log", root / "install.old.log"
        log.write_bytes(b"previous")
        old.write_bytes(b"older")
        with run_log.installation_log(root):
            self.assertEqual(old.read_bytes(), b"previous")
            log.write_bytes(b"current")
            with run_log.installer_output():
                pass
            self.assertEqual(old.read_bytes(), b"previous")
        with run_log.installation_log(root):
            self.assertEqual(old.read_bytes(), b"current")
        if os.name != "nt":
            self.assertEqual(old.stat().st_mode & 0o777, 0o600)

    def test_watch_reads_installation_step_and_elapsed_time(self):
        path = folder(self) / status_file.FILE
        view = status_screen.View(
            "zh-Hant",
            Snapshot(
                "fix",
                30,
                installation=InstallProgress("torch", 3, 40, 30, 0, None, None, 40),
            ),
            mascot.characters()[0],
        )
        data = status_file.record(view, {})
        path.write_text(
            json.dumps(dict(data, updated=400, stopped=False)), encoding="utf-8"
        )
        with patch.object(status_file, "monotonic", return_value=400):
            restored = status_file.read_status(path, "en")
        self.assertEqual(restored.snapshot.installation, view.snapshot.installation)
        screen = status_screen.StatusScreen(source=lambda: restored)
        screen.watch()
        self.assertEqual(screen.details(400)[0], "安裝 PyTorch · 6 分鐘")

    def test_unavailable_file_and_recovery(self):
        root = folder(self) / "data"
        path = root / status_file.FILE
        screen = status_screen.StatusScreen(
            source=lambda: status_file.read_status(path, "en")
        )

        def shown():
            screen.watch()
            return screen(0, 80, 23).lines[0]

        self.assertEqual(shown(), "Bot is not running.")
        self.assertFalse(root.exists())
        root.mkdir()
        missing = "Could not read Bot status."
        stopped = "Bot is not running."
        for change, expected in (
            (None, missing),
            ("{", missing),
            ({"version": 9}, missing),
            ({"started": None}, missing),
            ({"share": "NaN"}, missing),
            ({"download": "\033[31m"}, missing),
            ({"updated": 84}, stopped),
            ({"updated": 101}, stopped),
            ({"stopped": True}, stopped),
        ):
            with (
                self.subTest(change=change),
                patch.object(status_file, "monotonic", return_value=100),
            ):
                if change is not None:
                    path.write_text(
                        change
                        if isinstance(change, str)
                        else json.dumps(watch_record(100) | change)
                    )
                self.assertEqual(shown(), expected)
                path.write_text(json.dumps(watch_record(100) | {"future_field": []}))
                self.assertEqual(shown(), "Generating 45%")
                path.unlink()
