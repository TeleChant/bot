"""Exercise the status screen without loading the development action sheets."""

import json
import lzma
import subprocess
import sys
import unittest
from unittest.mock import patch

import tests
from tests.terminal import TerminalCase, folder

from app.host import host_screen, live, mascot, status_screen
from app.host.playback import Actions, Playback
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
                    "Finishing the remaining jobs",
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
from contextlib import nullcontext
from pathlib import Path

import tests
from app import main
from app.host import host_screen, status_screen
from app.status import status

root = Path(sys.argv[1])
main.state.DATA = root
main.state.ROOMS_FILE = root / "rooms.json"
status_screen.ACTIONS = root
main.first_start = lambda *args, **kwargs: ("fixture", None, "en", None)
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
                if text.startswith("character "):
                    host_screen.change_character(text.split()[1], root)
                logging.info("info %s", text)
                logging.warning("warning %s", text)
            time.sleep(0.02)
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
