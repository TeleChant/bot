"""Restarting ComfyUI, so that it loads the image tagger."""

import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import URLError

import psutil
from comfy_cli import constants

import bot
from tests.bot_files import bot_files
import telegram_setup
import comfy_launch
from comfy_launch import LaunchError, launch_fingerprint
from setup_host import SetupError, SetupPlan
from tests.test_setup_choice import ChoiceCase, Later, host_setup
from tests.test_telegram_setup import INSTALLED, UPSCALER, plan
from tests.bot_env import without_environment
from tests.guard import allow_port

READY = plan(upscaler=INSTALLED, tagger=INSTALLED)
TAGGER_ONLY = plan(upscaler=INSTALLED)


class World:
    """A host with one ComfyUI. It records on whose behalf something stopped it."""

    def __init__(self, test):
        self.test = test
        self.state = "idle"
        self.owned = True
        self.loaded = False
        self.launch_error = None
        self.changed = self.shared = False
        self.stop_error = self.start_error = None
        self.loads = True
        self.stops = []
        self.starts = 0
        self.slow = lambda step: None  # What happens during a slow step.

    def tagger_loaded(self):
        return self.loaded if self.state in ("idle", "busy") else None

    def blocker(self):
        if not self.owned or self.state == "off":
            return "external"
        return "changed" if self.changed else "address" if self.shared else None

    def select_launch(self, *args):
        self.slow("probe")
        if self.launch_error:
            raise LaunchError(self.launch_error)

    def stop_owned(self, saved):
        self.test.assertEqual(self.state, "idle")
        self.test.assertIsNone(self.blocker())
        self.test.assertEqual(saved, {"pid": 12})
        self.stops.append("own")
        if self.stop_error:
            raise bot.ComfyError(self.stop_error)
        self.state = "off"
        return True

    def ensure_comfy(self):
        self.slow("start")
        self.starts += 1
        if self.start_error:
            raise bot.ComfyError(self.start_error)
        self.state, self.owned, self.loaded = "idle", True, self.loads


class RestartCase(ChoiceCase):
    def setUp(self):
        super().setUp()
        self.world = World(self)
        self.renderer = Later()
        self.route.idle = self.idle = Mock()
        self.route.submit_restart = lambda work: self.renderer.submit(
            lambda: work(bot.restart_comfy)
        )
        self.route.tagger_waits = lambda: self.world.tagger_loaded() is False
        self.route.restart_blocker = lambda: self.world.blocker()
        for patcher in (
            patch.object(bot, "engine_state", lambda: self.world.state),
            patch.object(bot, "tagger_loaded", self.world.tagger_loaded),
            patch.object(bot, "select_launch", self.world.select_launch),
            patch.object(
                bot, "restart_blocker", lambda saved=None: self.world.blocker()
            ),
            patch.object(bot, "own_comfy", return_value={"pid": 12}),
            patch.object(bot, "stop_owned_comfy", self.world.stop_owned),
            patch.object(bot, "ensure_comfy", self.world.ensure_comfy),
            patch.object(bot.time, "sleep", lambda seconds: None),
            patch.object(telegram_setup, "file_lock", lambda *a, **k: nullcontext()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fresh_messages(self):
        self.calls.clear()
        self.route.panels.clear()
        self.route.offers.clear()

    def fresh(self):
        """Forget the last case of a test."""
        self.calls.clear()
        self.route.panels.clear()
        self.route.offers.clear()
        self.route.restarting.clear()
        self.route.restart = None
        self.route.restart_due = 0
        self.renderer.jobs = []
        self.world.__init__(self)

    def turn(self):
        """The Bot's own images are done, so the next job of the queue runs."""
        self.route.tick()
        self.renderer.finish()
        self.route.tick()

    def install(self, chat=-101):
        """Install the image tagger, and return the message with the result."""
        self.activate_group(chat)
        self.ready = False
        self.plan, self.ready_plan = TAGGER_ONLY, READY
        with patch.object(bot, "comfy_configured", return_value=True):
            self.start(chat=chat)
        self.route.job[2].result(timeout=3)
        self.route.tick()
        number, shown = self.only(self.shown(chat))
        self.press(number, self.button(shown, "s2"), chat=chat)
        self.press(number, self.button(self.shown(chat)[number], "i"), chat=chat)
        self.finish()
        return self.panel(chat)

    def offer_again(self):
        """The owner sends /start and presses the button."""
        self.check(READY)
        self.assert_offers()
        number, shown = self.panel()
        self.press(number, self.button(shown, "b"))
        self.assert_waits()

    def panel(self, chat=-101):
        return self.only(self.shown(chat))

    def text(self, chat=-101):
        return self.panel(chat)[1]["text"]

    def later(self, seconds=5):
        self.clock += seconds
        self.route.tick()

    def assert_waits(self, chat=-101):
        _, shown = self.panel(chat)
        self.assertRegex(shown["text"], "restarts by itself|web page")
        self.assertIsNotNone(self.button(shown, "c"))
        self.assertIsNone(self.button(shown, "b"))

    def assert_offers(self, chat=-101):
        _, shown = self.panel(chat)
        self.assertIsNotNone(self.button(shown, "b"), shown)
        self.assertIsNone(self.button(shown, "c"))
        self.assertFalse(self.route.restarting)

    def assert_steps(self, chat=-101):
        """The user restarts it, and the Bot leaves it alone."""
        _, shown = self.panel(chat)
        self.assertIn("press Start", shown["text"])
        self.assertEqual(self.buttons(shown), [])
        self.assertNotIn((chat, "options"), self.route.restarting)
        for offer in self.route.offers.values():
            self.assertNotEqual(offer.start.group.chat_id, chat)

    def assert_ready(self, chat=-101):
        _, shown = self.panel(chat)
        self.assertIn("ready to use", shown["text"])
        self.assertEqual(self.buttons(shown), [])


class RestartTest(RestartCase):
    def test_the_bots_own_comfyui_restarts_after_its_images(self):
        self.install()
        self.assert_waits()
        for _ in range(3):
            self.later()  # Images are still in the queue.
        self.assertEqual((self.world.stops, len(self.renderer.jobs)), ([], 1))
        self.idle.extend.assert_not_called()
        self.turn()
        self.assertEqual((self.world.stops, self.world.starts), (["own"], 1))
        self.assert_ready()
        self.assertIn("/settings", self.text())
        self.idle.extend.assert_called_once()
        self.later()
        self.assertEqual(self.renderer.jobs, [])

    def test_jobs_from_the_web_page_are_never_interrupted(self):
        self.install()
        self.world.state = "busy"
        self.turn()
        self.assertIn("web page", self.text())
        edits = len(self.methods("editMessageText"))
        for _ in range(4):
            # Between two looks, nothing holds up the images of the Bot.
            self.assertEqual(self.renderer.jobs, [])
            self.later()
            self.turn()
        self.assertEqual(len(self.methods("editMessageText")), edits)
        self.assertEqual(self.world.stops, [])
        self.world.state = "idle"
        self.later()
        self.turn()
        self.assertEqual(self.world.stops, ["own"])
        self.assert_ready()

    def test_a_job_that_arrives_during_the_checks_is_not_interrupted(self):
        self.install()
        self.world.slow = lambda step: setattr(self.world, "state", "busy")
        self.turn()
        self.assertEqual(self.world.stops, [])
        self.assertIn("web page", self.text())

    def test_a_slow_answer_is_not_a_stopped_comfyui(self):
        self.install()
        self.world.state = "unknown"
        for _ in range(3):
            self.turn()
            self.assert_waits()
            self.later()
        self.assertEqual((self.world.stops, self.world.starts), ([], 0))

    def test_nothing_restarts_if_the_nodes_cannot_be_checked(self):
        self.install()
        with patch.object(bot, "tagger_loaded", return_value=None):
            self.turn()
        self.assertEqual(self.world.stops, [])
        self.assert_waits()

    def test_a_comfyui_of_the_user_is_left_alone(self):
        self.world.owned = False
        self.install()
        self.assert_steps()
        for _ in range(3):
            self.later(3600)
        self.assertEqual((self.renderer.jobs, self.world.stops), ([], []))

    def test_a_comfyui_that_changed_hands_is_not_stopped(self):
        for slow in (False, True):  # Before the checks, or during them.
            with self.subTest(slow=slow):
                self.fresh()
                self.install()
                self.world.launch_error = None if slow else "launch_backend"
                if slow:
                    self.world.slow = lambda step: setattr(self.world, "owned", False)
                else:
                    self.world.owned = False
                self.turn()
                self.assertEqual(self.world.stops, [])
                self.assert_steps()

    def test_nothing_stops_if_it_could_not_start_again(self):
        self.world.launch_error = "launch_dependencies"
        self.install()
        self.turn()
        self.assertEqual(self.world.stops, [])
        self.assertIn("/start", self.text())
        self.later(3600)
        self.assertEqual(self.renderer.jobs, [])

    def test_a_blocked_restart_says_why(self):
        texts = {
            "owned": "press Start",
            "changed": "launch settings of ComfyUI have changed",
            "shared": "address or port",
        }
        for name, text in texts.items():
            for moment in ("before", "waiting", "checks"):
                with self.subTest(name, moment=moment):
                    self.fresh()

                    def change(*args):
                        setattr(self.world, name, name != "owned")

                    if moment == "before":
                        change()
                    self.install()
                    if moment == "waiting":
                        change()
                    elif moment == "checks":
                        self.world.slow = change
                    self.turn()
                    self.assertEqual(self.world.stops, [])
                    self.assertIn(text, self.text())
                    self.assertEqual("press Start" in self.text(), name != "shared")
                    self.assertEqual(self.buttons(self.panel()[1]), [])
                    # The choice of what is missing says the same.
                    self.world.slow = lambda step: None
                    self.fresh_messages()
                    _, shown = self.only(self.check(plan(tagger=INSTALLED)))
                    self.assertIn(text, shown["text"])
                    self.assertIsNone(self.button(shown, "b"))
                    self.assertIsNotNone(self.button(shown, "s1"))

    def test_a_comfyui_that_is_off_needs_no_restart(self):
        self.world.state = "off"
        _, shown = self.install()
        self.assertNotIn("estart", shown["text"])
        self.assertEqual(self.buttons(shown), [])
        self.assertFalse(self.route.restarting)

    def test_a_restart_is_dropped_when_it_is_no_longer_needed(self):
        for change in ({"state": "off"}, {"loaded": True}):
            with self.subTest(**change):
                self.fresh()
                self.install()
                for name, value in change.items():
                    setattr(self.world, name, value)
                self.turn()
                self.assert_ready()
                self.assertEqual((self.world.stops, self.world.starts), ([], 0))

    def test_each_failure_is_named_and_never_repeats_by_itself(self):
        cases = {
            "stop_error": ("stop_failed", "failed to stop", 0),
            "start_error": ("boot_failed", "failed to start", 1),
            "loads": (False, "still did not load", 1),
        }
        for name, (value, text, starts) in cases.items():
            with self.subTest(name):
                self.fresh()
                setattr(self.world, name, value)
                self.install()
                self.turn()
                self.assertIn(text, self.text())
                self.assertEqual(self.buttons(self.panel()[1]), [])
                self.assertEqual(self.world.starts, starts)
                self.later(60)
                self.assertEqual(self.renderer.jobs, [])
                if self.world.state == "off":  # The next image starts it.
                    continue
                setattr(self.world, name, World(self).__dict__[name])
                self.offer_again()
                self.turn()
                self.assert_ready()
                self.assertEqual(self.world.starts, starts + 1)

    def test_an_unexpected_error_does_not_stop_the_bot(self):
        self.install()
        with patch.object(bot, "select_launch", side_effect=OSError("/secret")):
            self.turn()
        self.assertIn("did not finish restarting", self.text())
        self.assertFalse(self.route.restarting)
        self.assertNotIn("/secret", str(self.calls))

    def test_only_the_owner_can_use_the_buttons(self):
        number, shown = self.only(self.check(READY))
        for user in (8, 9, 1087968824):
            self.press(number, self.button(shown, "b"), user=user)
        self.assertFalse(self.route.restarting)
        self.assertEqual(self.panel(), (number, shown))
        self.press(number, self.button(shown, "b"))
        number, shown = self.panel()
        for user in (8, 9):
            self.press(number, self.button(shown, "c"), user=user)
            with patch.object(bot, "comfy_configured", return_value=True):
                self.start(user=user)
        self.assertEqual(self.panel(), (number, shown))
        self.assertTrue(self.route.restarting)

    def test_someone_who_lost_the_rights_gets_no_button(self):
        self.admins.discard((-101, 7))
        self.assertEqual(self.check(READY), {})

    def test_a_forged_button_does_nothing(self):
        for changed in (False, True):
            self.fresh()
            self.world.changed = changed
            found = plan(tagger=INSTALLED) if changed else plan()
            number, shown = self.only(self.check(found))
            data = self.button(shown, "s1")["callback_data"].rsplit(":", 1)[0]
            for action in ("b", "c"):
                answer = self.press(number, {"callback_data": f"{data}:{action}"})
                self.assertIn("expired", answer)
        self.assertFalse(self.route.restarting)

    def test_a_former_owner_restarts_nothing(self):
        self.install()
        self.route.is_owner = lambda user: user == 9
        self.turn()
        self.assertEqual((self.world.stops, self.route.offers), ([], {}))
        self.assertIn("Only the Bot owner", self.text())

    def test_the_rights_are_checked_again_before_the_restart(self):
        self.install()
        group = self.groups[-101]
        with patch.object(group, "admin_status", return_value=None):
            self.turn()  # Telegram does not answer, so it tries again later.
        self.assertEqual(self.world.stops, [])
        self.assert_waits()
        self.admins.discard((-101, 7))
        self.later()
        self.turn()
        self.assertEqual((self.world.stops, self.route.restarting), ([], {}))
        self.assertIn("Only the Bot owner", self.text())

    def test_one_group_with_the_rights_is_enough(self):
        self.install(-101)
        self.install(-102)
        self.admins.discard((-101, 7))
        self.turn()
        self.assertEqual(self.world.stops, ["own"])

    def test_two_groups_share_one_restart(self):
        self.install(-101)
        self.install(-102)
        self.assertEqual(len(self.renderer.jobs), 1)
        self.turn()
        self.later()
        self.turn()
        self.assertEqual((self.world.stops, self.world.starts), (["own"], 1))
        self.assert_ready(-101)
        self.assert_ready(-102)

    def test_waiting_can_be_given_up(self):
        number, shown = self.install()
        self.press(number, self.button(shown, "c"))
        self.assert_steps()
        self.turn()
        self.later()
        self.turn()
        self.assertEqual(self.world.stops, [])
        # One group leaves, and the restart goes on for the other one.
        self.offer_again()
        self.install(-102)
        number, shown = self.panel()
        self.press(number, self.button(shown, "c"))
        self.later()
        self.turn()
        self.assertEqual(self.world.stops, ["own"])
        self.assert_steps(-101)
        self.assert_ready(-102)

    def test_waiting_can_be_given_up_after_days(self):
        for state in ("busy", "unknown"):
            for days in (0, 1, 3):
                with self.subTest(state=state, days=days):
                    self.fresh()
                    self.world.state = "idle"
                    self.install(-101)
                    self.install(-102)
                    self.world.state = state
                    for _ in range(days * 24 + 1):
                        self.later(3600)
                        self.turn()
                    for chat in (-101, -102):
                        number, shown = self.panel(chat)
                        self.press(number, self.button(shown, "c"), chat=chat)
                        self.assert_steps(chat)
                    self.assertEqual(self.world.stops, [])

    def test_a_press_right_after_giving_up_is_not_denied(self):
        number, shown = self.install()
        self.press(number, self.button(shown, "c"))
        with patch.object(self.route, "tick_restart"):
            self.renderer.finish()  # Nobody waited at that moment.
            self.offer_again()
        self.route.tick()
        self.assert_waits()
        self.assertEqual(self.world.stops, [])
        self.later()
        self.turn()
        self.assertEqual(self.world.stops, ["own"])
        self.assert_ready()

    def test_it_can_be_given_up_until_comfyui_stops(self):
        """The owner presses at each step of the engine, and nobody else waits."""
        steps = ("engine_state", "tagger_loaded", "restart_blocker", "select_launch")
        for name in steps:
            for others in (False, True):
                with self.subTest(name, others=others):
                    self.fresh()
                    if others:
                        self.install(-102)
                    number, shown = self.install()
                    real, pressed = getattr(bot, name), []

                    def step(*args):
                        if not pressed:
                            pressed.append(True)
                            self.press(number, self.button(shown, "c"))
                        return real(*args)

                    with patch.object(bot, name, step):
                        self.renderer.finish()
                    self.assertTrue(pressed)
                    self.route.tick()
                    self.assert_steps()
                    self.assertEqual(self.world.stops, ["own"] if others else [])
                    if others:
                        self.assert_ready(-102)

    def test_it_cannot_be_given_up_once_comfyui_stops(self):
        for name in ("stop_owned_comfy", "ensure_comfy"):
            with self.subTest(name):
                self.fresh()
                number, shown = self.install()
                self.install(-102)
                real, answers = getattr(bot, name), []

                def step(*args):
                    answers.append(self.press(number, self.button(shown, "c")))
                    return real(*args)

                with patch.object(bot, name, step):
                    self.turn()
                self.assertIn("about to restart", answers[0])
                self.assert_ready(-101)
                self.assert_ready(-102)
                self.assertFalse(self.route.committed)

    def test_nobody_restarts_it_for_someone_without_the_rights(self):
        """The one with the rights gives up after they were checked."""
        number, shown = self.install(-101)
        self.install(-102)
        self.admins.discard((-102, 7))
        looks = []

        def state():
            looks.append(True)
            if len(looks) == 2:  # The last look, after the rights.
                self.press(number, self.button(shown, "c"))
            return self.world.state

        with patch.object(bot, "engine_state", state):
            self.renderer.finish()
        self.route.tick()
        self.assertEqual(self.world.stops, [])
        self.assert_steps(-101)
        self.assert_waits(-102)
        self.later()
        self.turn()
        self.assertEqual(self.world.stops, [])
        self.assertIn("Only the Bot owner", self.text(-102))

    def test_a_refusal_counts_only_for_those_who_were_checked(self):
        self.install(-101)
        self.admins.discard((-101, 7))
        self.renderer.finish()
        with patch.object(self.route, "tick_restart"):
            self.install(-102)
        self.route.tick()
        self.assertIn("Only the Bot owner", self.text(-101))
        self.assert_waits(-102)
        self.turn()
        self.assertEqual(self.world.stops, ["own"])
        self.assert_ready(-102)

    def slow_look(self):
        """Make the look at ComfyUI wait, and return how to let it go on."""
        begun, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def look():
            begun.set()
            if not go.wait(5):
                raise AssertionError("Nobody let the look go on")
            return self.world.blocker()

        self.route.restart_blocker = look
        return begun, go

    def install_until_the_look(self):
        """Press the button to install, and return when the look has begun."""
        begun, go = self.slow_look()
        self.activate_group()
        self.plan, self.ready_plan = TAGGER_ONLY, READY
        with patch.object(bot, "comfy_configured", return_value=True):
            self.start()
        self.route.job[2].result(timeout=3)
        self.route.tick()
        number, shown = self.panel()
        self.press(number, self.button(shown, "s2"))
        self.press(number, self.button(self.panel()[1], "i"))
        self.pending.set()
        self.assertTrue(begun.wait(3))
        self.route.tick()
        return go

    def test_a_slow_look_at_comfyui_holds_up_nobody(self):
        go = self.install_until_the_look()
        self.assertIn("Checking", self.text())  # It promises nothing yet.
        self.assertNotIn("estart", self.text())
        number, _ = self.panel()
        self.clock += 40
        self.route.tick()
        # An image of another group ends, and its owner sends /start.
        self.turn()
        self.activate_group(-102)
        sent = len(self.methods("sendMessage"))
        with patch.object(bot, "comfy_configured", return_value=True):
            self.start(chat=-102)
            self.start(chat=-102, user=8)
        self.assertEqual(len(self.methods("sendMessage")), sent + 2)
        self.assertEqual(self.only(self.shown())[0], number)
        go.set()
        self.route.job[2].result(timeout=3)
        self.route.tick()
        self.assert_waits()
        self.route.job[2].result(timeout=3)  # The check that waited for its turn.
        self.route.tick()
        self.assert_offers_for(-102)

    def assert_offers_for(self, chat):
        self.assertIsNotNone(self.button(self.panel(chat)[1], "b"))

    def test_a_restart_can_be_given_up_during_a_slow_look(self):
        self.install(-101)
        begun, go = self.slow_look()
        self.activate_group(-102)
        with patch.object(bot, "comfy_configured", return_value=True):
            self.start(chat=-102)
        self.assertTrue(begun.wait(3))
        number, shown = self.panel(-101)
        self.press(number, self.button(shown, "c"))
        self.assert_steps(-101)

    def test_only_the_state_at_the_restart_counts(self):
        """ComfyUI changes after the look at it, or during it."""
        for change, stops in (
            ({"state": "off"}, 0),
            ({"loaded": True}, 0),
            ({"owned": False}, 0),
            ({"changed": True}, 0),
            ({}, 1),
        ):
            with self.subTest(change=change):
                self.fresh()
                self.ready = False
                self.pending.clear()
                go = self.install_until_the_look()
                go.set()
                self.route.job[2].result(timeout=3)
                for name, value in change.items():
                    setattr(self.world, name, value)
                self.route.tick()
                self.assert_waits()
                self.turn()
                self.assertEqual(len(self.world.stops), stops)
                self.assertFalse(self.route.restarting)
                self.assertIsNone(self.button(self.panel()[1], "c"))

    def test_a_look_that_fails_ends_with_the_steps(self):
        for name in ("tagger_waits", "restart_blocker"):
            with self.subTest(name):
                self.fresh()
                with patch.object(self.route, name, side_effect=RuntimeError("/x")):
                    self.install()
                    self.assert_steps()
                    self.fresh_messages()
                    self.only(self.check(READY))
                    self.assert_steps()
                self.assertNotIn("/x", str(self.calls))

    def test_nothing_newer_is_lost_during_a_slow_look(self):
        """The owner uses an older message while the host is checked again."""
        for action in ("start", "s1", "x", "b", "i1", "other"):
            with self.subTest(action):
                self.fresh()
                self.ready = False
                self.pending.clear()
                self.route.restart_blocker = lambda: self.world.blocker()
                found = plan(tagger=INSTALLED)
                number, shown = self.only(self.check(found))
                if action == "i1":
                    self.press(number, self.button(shown, "s1"))
                    shown = self.panel()[1]
                begun, go = self.slow_look()
                with patch.object(bot, "comfy_configured", return_value=True):
                    self.start()
                    self.assertTrue(begun.wait(3))
                    if action == "start":
                        self.start()
                    elif action == "other":
                        self.start(user=8)
                    else:
                        answer = self.press(number, self.button(shown, action))
                        self.assertEqual(
                            "in progress" in (answer or ""), action == "i1"
                        )
                go.set()
                self.route.job[2].result(timeout=3)
                self.route.tick()
                number, shown = self.panel()
                if action == "b":
                    self.assert_waits()
                    self.turn()
                    self.assert_ready()
                    continue
                self.assertIsNone(self.route.job)
                # The one message has buttons that work.
                self.press(number, self.button(shown, "s"))
                self.assertIsNotNone(self.button(self.panel()[1], "b"))
                self.press(number, self.button(self.panel()[1], "b"))
                self.assert_waits()
                self.assertEqual(self.install_calls, [])

    def test_an_installation_and_a_restart_never_overlap(self):
        self.install()
        with telegram_setup.HOST_BUSY:
            self.turn()
        self.assertEqual(self.world.stops, [])
        self.assert_waits()

        entered, results = threading.Event(), []

        def setup(*args, **kwargs):
            entered.set()
            return SetupPlan((), {})

        def during(step):
            if step != "start":
                return
            thread = threading.Thread(
                target=lambda: results.append(host_setup(self.root))
            )
            thread.start()
            self.addCleanup(thread.join, 3)
            self.assertFalse(entered.wait(0.2))

        self.world.slow = during
        with (
            patch.object(telegram_setup, "setup", setup),
            patch.object(bot, "COMFY_CLI", "comfy"),
        ):
            self.later()
            self.turn()
            self.assertTrue(entered.wait(3))
        self.assert_ready()

    def test_another_program_that_installs_makes_the_restart_wait(self):
        self.install()
        with patch.object(telegram_setup, "file_lock", side_effect=TimeoutError):
            self.turn()
        self.assertEqual(self.world.stops, [])
        self.assert_waits()
        self.assertFalse(telegram_setup.HOST_BUSY.locked())

    def test_start_offers_a_restart_that_is_still_needed(self):
        self.only(self.check(READY))
        self.assert_offers()
        self.later(3600)
        self.assertEqual(self.renderer.jobs, [])  # Only after a press.
        number, shown = self.panel()
        self.later(48 * 3600)
        self.assertIn("expired", self.press(number, self.button(shown, "b")))
        self.fresh()
        self.offer_again()
        self.turn()
        self.assert_ready()
        self.calls.clear()
        self.route.panels.clear()
        self.assertEqual(self.check(READY), {})

    def test_start_shows_only_the_steps_for_a_comfyui_of_the_user(self):
        self.world.owned = False
        self.only(self.check(READY))
        self.assert_steps()

    def test_a_comfyui_that_is_off_has_nothing_to_offer(self):
        self.world.state = "off"
        self.assertEqual(self.check(READY), {})

    def test_the_choice_also_offers_the_restart(self):
        found = plan(tagger=INSTALLED)
        for owned in (False, True):
            self.fresh()
            self.world.owned = owned
            number, shown = self.only(self.check(found))
            self.assertIn("Installed. Restart", shown["text"])
            self.assertEqual(self.button(shown, "b") is not None, owned)
            self.assertEqual("press Start" in shown["text"], not owned)
        self.press(number, self.button(shown, "s1"))
        shown = self.panel()[1]
        self.assertIsNotNone(self.button(shown, "i1"))
        self.press(number, self.button(shown, "b"))
        self.assert_waits()
        self.turn()
        self.assert_ready()

    def test_a_new_start_moves_the_message_of_a_restart(self):
        number, shown = self.install()
        with patch.object(bot, "comfy_configured", return_value=True):
            self.start()
        self.assertIsNone(self.route.job)
        moved, _ = self.panel()
        self.assertGreater(moved, number)
        self.assert_waits()
        self.turn()
        self.assert_ready()

    def test_a_check_that_ends_later_leaves_the_restart_alone(self):
        self.route.executor.shutdown()
        self.route.executor = checks = Later()
        self.activate_group()
        self.plan = self.ready_plan = READY
        with patch.object(bot, "comfy_configured", return_value=True):
            self.start()
            checks.finish()
            self.route.tick()
            number, shown = self.panel()
            self.start()  # This check is still running when the owner presses.
        self.press(number, self.button(shown, "b"))
        checks.finish()
        self.route.tick()
        self.assert_waits()
        self.turn()
        self.assert_ready()

    def test_only_the_image_tagger_needs_a_restart(self):
        self.options = {"WDTagger": SetupError("/secret")}
        _, shown = self.install()
        self.assertIsNone(self.button(shown, "b"))
        self.assertIsNotNone(self.button(shown, "r"))
        self.assertFalse(self.route.restarting)

    def test_a_failed_option_can_be_tried_again_after_the_restart(self):
        self.options = {"Upscaler": SetupError("/secret")}
        number, shown = self.only(self.check(plan()))
        self.press(number, self.button(shown, "s1"))
        self.press(number, self.button(self.panel()[1], "s3"))
        self.press(number, self.button(self.panel()[1], "i"))
        self.finish()
        self.assertIsNone(self.button(self.panel()[1], "r"))
        self.turn()
        self.ready_plan = plan(upscaler=UPSCALER, tagger=INSTALLED)
        self.press(number, self.button(self.panel()[1], "r"))
        self.route.job[2].result(timeout=3)
        self.route.tick()
        self.assertEqual(self.chosen(self.panel()[1]), 1)

    def test_old_buttons_do_nothing(self):
        number, old = self.only(self.check(READY))
        self.press(number, self.button(old, "b"))
        waits = self.panel()[1]
        self.assertIn("expired", self.press(number, self.button(old, "b")))
        self.turn()
        for shown, action in ((old, "b"), (waits, "c")):
            answer = self.press(number, self.button(shown, action))
            self.assertIn("expired", answer)
        self.later()
        self.assertEqual((self.world.stops, self.renderer.jobs), (["own"], []))

    def test_any_order_ends_with_at_most_the_restarts_that_were_allowed(self):
        for seed in range(150):
            with self.subTest(seed=seed):
                self.explore(random.Random(seed))

    def explore(self, draw):
        self.fresh()
        waited = 0

        def change(step):
            """Things also happen while the Bot looks at the host."""
            if step == "probe" and draw.random() < 0.3:
                self.world.state = draw.choice(("busy", "unknown", "off"))
            elif step == "probe" and draw.random() < 0.3:
                self.world.owned = draw.random() < 0.5
            if draw.random() < 0.3:  # The owner may give up at any time.
                chat = draw.choice(tuple(self.groups))
                for number, shown in list(self.shown(chat).items()):
                    if button := self.button(shown, "c"):
                        self.press(number, button, chat=chat)

        self.world.slow = change
        self.world.owned = draw.random() < 0.7
        for chat in draw.sample((-101, -102), draw.choice((1, 2))):
            self.install(chat)
        for _ in range(12):
            before = len(self.world.stops)
            chat = draw.choice((-101, -102))
            step = draw.choice(
                (
                    "press",
                    "cancel",
                    "turn",
                    "state",
                    "owner",
                    "changed",
                    "later",
                    "start",
                )
            )
            shown = list(self.shown(chat).items())
            button = shown and self.button(shown[0][1], "bc"[step == "cancel"])
            if step in ("press", "cancel") and button:
                user = draw.choice((7, 7, 8))
                self.press(shown[0][0], button, chat=chat, user=user)
            elif step == "start" and chat in self.groups:
                with patch.object(bot, "comfy_configured", return_value=True):
                    self.start(chat=chat, user=draw.choice((7, 8)))
                if self.route.job is not None:
                    self.route.job[2].exception(timeout=3)
                    self.route.tick()
            elif step == "state" and self.world.state != "off":
                self.world.state = draw.choice(("idle", "busy", "unknown"))
            elif step == "changed":
                self.world.changed = draw.random() < 0.5
            elif step == "owner" and self.world.state != "off":
                self.world.owned = draw.random() < 0.5
            elif step == "later":
                self.later(draw.choice((5, 30 * 3600)))
            elif step == "turn":
                self.turn()
            self.assertTrue(step == "turn" or len(self.world.stops) == before)
            # A message that waits can be given up, and no other one can.
            for chat in self.groups:
                for shown in self.shown(chat).values():
                    waits = (chat, "options") in self.route.restarting
                    waited += waits
                    self.assertEqual(self.button(shown, "c") is not None, waits)
        # Whatever happened, a quiet host ends every wait.
        self.world.slow = lambda step: None
        if self.world.state != "off":
            self.world.state = "idle"
        for _ in range(4):
            self.later()
            self.turn()
        self.assertFalse(self.route.restarting)
        self.assertLessEqual(len(self.world.stops), 1)
        return waited


class MainLoopTest(unittest.TestCase):
    def test_the_restart_is_a_job_of_the_bot_until_it_shuts_down(self):
        found, idle, results = {}, bot.IdleTimer(15), []
        begun, commits = threading.Event(), [None]

        def request(api, method, fields, **kwargs):
            self.assertEqual(method, "getMe")
            future = found["restart"](lambda engine: engine(1, lambda: "go"))
            self.assertEqual(idle.jobs, [future])
            results.append(future.result(timeout=3))
            future = found["restart"](lambda engine: engine(1, self.fail))
            commits[0] = found["signal"]
            begun.set()
            results.append(future.result(timeout=3))
            future = found["restart"](lambda engine: engine(1, self.fail))
            results.append(future.result(timeout=3))
            raise SystemExit

        def engine(allowed, commit):
            """The Bot shuts down during the second restart."""
            if results:
                begun.wait(3)
                commits[0]()
            return commit()

        def setup(*args, **kwargs):
            found.update(kwargs)
            return Mock(executor=ThreadPoolExecutor(1))

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with (
            bot_files(Path(directory.name)),
            patch.object(bot, "ROOMS_FILE", Path(directory.name) / "rooms.json"),
            patch.object(bot, "TelegramSetup", setup),
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "restart_comfy", engine),
            patch.object(bot, "telegram_request", request),
            patch.object(
                bot.signal, "signal", lambda number, stop: found.update(signal=stop)
            ),
            ExitStack() as workers,
            self.assertRaises(SystemExit),
        ):
            bot.poll_bot("api", idle, workers)
        self.assertEqual(results, ["go", False, "unknown"])
        self.assertIs(found["restart_blocker"], bot.restart_blocker)


class EngineTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.record = Path(directory.name) / "process.json"
        for patcher in (
            patch.object(bot, "COMFY_STARTED", self.record),
            patch.object(bot, "COMFY_PROCESS", None),
            patch.object(bot, "COMFY_DIRECT_PROCESS", None),
            patch.object(bot.time, "sleep", lambda seconds: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_a_refused_connection_means_off(self):
        empty = {"queue_running": [], "queue_pending": []}
        for answer, state in (
            (empty, "idle"),
            ({**empty, "queue_running": [1]}, "busy"),
            ({**empty, "queue_pending": [1]}, "busy"),
            (URLError(ConnectionRefusedError()), "off"),
            (ConnectionRefusedError(), "off"),
            (URLError(TimeoutError()), "unknown"),
            (TimeoutError(), "unknown"),
            (ConnectionResetError(), "unknown"),
            (ValueError(), "unknown"),
            ({}, "unknown"),
            ([], "unknown"),
        ):
            with (
                self.subTest(answer=answer),
                patch.object(bot, "request_json", side_effect=[answer]),
            ):
                self.assertEqual(bot.engine_state(), state)

    def test_only_the_recorded_process_belongs_to_the_bot(self):
        cases = {
            "the same": (5.0, True, True),
            "another process answers": (5.0, False, False),
            "its ID was used again": (6.0, True, False),
            "it ended": (None, True, False),
        }
        with patch.object(bot, "process_started", return_value=5.0):
            bot.remember_process(11, "same")
        for name, (started, answers, expected) in cases.items():
            with (
                self.subTest(name),
                patch.object(bot, "process_started", return_value=started),
                patch.object(bot, "answers_from", return_value=answers),
                patch.object(bot, "comfy") as cli,
            ):
                saved = bot.own_comfy()
                self.assertEqual(saved and saved["pid"], 11 if expected else None)
                cli.assert_not_called()
        bot.COMFY_PROCESS = None
        for text in ("", "[]", "{}", '{"pid": 11}', '{"pid": 11, "started": null}'):
            self.record.write_text(text)
            with (
                self.subTest(text=text),
                patch.object(bot, "process_started", return_value=None),
                patch.object(bot, "comfy") as cli,
            ):
                self.assertFalse(bot.own_comfy())
                cli.assert_not_called()
        self.record.unlink()
        self.assertFalse(bot.own_comfy())

    def test_only_a_successful_start_is_recorded(self):
        folder = Path("/venv")
        launch = SimpleNamespace(environment=folder, args=())
        for envelope, recorded in (
            ({"ok": True, "data": {"pid": 11}}, True),
            ({"ok": False, "error": {"code": "port_in_use"}}, False),
            ({"ok": False, "error": {"code": "server_already_running"}}, False),
        ):
            self.record.unlink(missing_ok=True)
            bot.COMFY_PROCESS = None
            with (
                self.subTest(envelope=envelope),
                patch.object(bot, "comfy_queue", side_effect=[None, False]),
                patch.object(bot, "select_launch", return_value=launch),
                patch.object(bot, "load_profile"),
                patch.object(bot, "comfy", return_value=envelope),
                patch.object(
                    bot, "process_started", side_effect=[5.0] if recorded else []
                ),
                patch.object(bot, "comfy_settings", return_value="same"),
            ):
                bot.ensure_comfy()
                self.assertEqual(self.record.exists(), recorded)
                if recorded:
                    saved = json.loads(self.record.read_text())
                    self.assertEqual(
                        saved,
                        {
                            "pid": 11,
                            "started": 5.0,
                            "settings": "same",
                            "port": bot.COMFY_PORT,
                        },
                    )

    def test_a_process_that_still_answers_is_not_replaced(self):
        with (
            patch.object(bot, "tagger_loaded", return_value=False),
            patch.object(bot, "restart_blocker", return_value=None),
            patch.object(bot, "load_profile"),
            patch.object(bot, "select_launch"),
            patch.object(bot, "own_comfy", return_value={"pid": 11}),
            patch.object(bot, "stop_owned_comfy", return_value=True) as stop,
            patch.object(
                bot, "engine_state", side_effect=["idle", "idle", "unknown", "idle"]
            ),
            patch.object(bot, "ensure_comfy") as start,
            patch.object(bot.time, "monotonic", side_effect=[0, 1, 31]),
            self.assertRaisesRegex(bot.ComfyError, "stop_failed"),
        ):
            bot.restart_comfy(lambda: True, lambda: True)
        stop.assert_called_once_with({"pid": 11})
        start.assert_not_called()

    def test_a_slow_start_keeps_its_record_and_waits_without_relaunching(self):
        launch = SimpleNamespace(environment=Path("/venv"), args=())
        with (
            patch.object(bot, "comfy_queue", return_value=None),
            patch.object(bot, "select_launch", return_value=launch),
            patch.object(bot, "load_profile"),
            patch.object(bot, "comfy", return_value={"ok": True, "data": {"pid": 11}}),
            patch.object(bot, "process_started", return_value=5.0),
            patch.object(bot.time, "monotonic", side_effect=[0, 21]),
            self.assertRaisesRegex(bot.ComfyError, "launch_timeout"),
        ):
            bot.ensure_comfy()
        self.assertEqual(json.loads(self.record.read_text())["pid"], 11)
        bot.COMFY_PROCESS = None
        with (
            patch.object(bot, "process_started", return_value=5.0),
            patch.object(bot, "answers_from", return_value=True),
        ):
            self.assertEqual(bot.own_comfy()["pid"], 11)

        bot.COMFY_PROCESS = None
        for recorded_port, port in ((None, "8188"), ("9000", "9000")):
            for answers in (True, False):
                with self.subTest(recorded_port=recorded_port, answers=answers):
                    record = {"pid": 11, "started": 5.0, "settings": "same"}
                    if recorded_port is not None:
                        record["port"] = recorded_port
                    original = json.dumps(record)
                    self.record.write_text(original)
                    direct = Mock(pid=11) if recorded_port is not None else None
                    with (
                        patch.object(bot, "COMFY_PORT", port),
                        patch.object(bot, "COMFY_DIRECT_PROCESS", direct),
                        patch.object(bot, "process_started", return_value=5.0),
                        patch.object(
                            bot,
                            "comfy_queue",
                            side_effect=[None, None, False if answers else None],
                        ),
                        patch.object(bot, "select_launch") as launch,
                        patch.object(bot, "use_comfy_folders"),
                        patch.object(bot, "check_comfy_workspace") as check,
                        patch.object(bot, "stop_direct_comfy") as stop,
                        patch.object(bot.time, "monotonic", side_effect=[0, 1, 21]),
                    ):
                        if answers:
                            bot.ensure_comfy()
                            check.assert_called_once_with()
                        else:
                            with self.assertRaisesRegex(
                                bot.ComfyError, "launch_timeout"
                            ):
                                bot.ensure_comfy()
                            check.assert_not_called()
                        self.assertIs(bot.COMFY_DIRECT_PROCESS, direct)
                    launch.assert_not_called()
                    stop.assert_not_called()
                    self.assertEqual(self.record.read_text(), original)

    def test_only_the_same_settings_restart(self):
        for saved, now, free, expected in (
            ("same", "same", True, None),
            ("same", "same", False, "address"),
            ("same", "other", True, "changed"),
            ("same", None, True, "changed"),
            (None, None, True, "changed"),
            (..., "same", True, "changed"),  # From before this was recorded.
        ):
            record = {"pid": 11} | ({} if saved is ... else {"settings": saved})
            with (
                self.subTest(saved=saved, now=now, free=free),
                patch.object(bot, "own_comfy", return_value=record),
                patch.object(bot, "comfy_settings", return_value=now),
                patch.object(bot, "can_listen_again", return_value=free),
            ):
                self.assertEqual(bot.restart_blocker(), expected)
        with patch.object(bot, "own_comfy", return_value=None):
            self.assertEqual(bot.restart_blocker(), "external")

    def test_only_the_process_at_the_bots_address_counts(self):
        """Two real servers use the same port at different addresses."""
        code = (
            "import socket, sys, time\n"
            "s = socket.create_server((sys.argv[1], int(sys.argv[2])),"
            " family=socket.AF_INET6 if ':' in sys.argv[1] else socket.AF_INET)\n"
            "print(s.getsockname()[1], flush=True)\n"
            "kept = []\n"
            "while True: kept.append(s.accept())\n"
        )
        started = []

        def serve(address, port=0, wrapper=False):
            command = [sys.executable, "-c", code, address, str(port)]
            if wrapper:
                run = "import subprocess, sys; subprocess.run(sys.argv[1:])"
                command = [sys.executable, "-c", run, *command]
            process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
            started.append(process)
            return process, process.stdout.readline().strip()

        def stop():
            for process in started:
                for child in psutil.Process(process.pid).children(recursive=True):
                    child.kill()
                process.kill()
                process.communicate()

        self.addCleanup(stop)
        ours, port = serve("127.0.0.1", wrapper=True)
        reachable = allow_port(port)
        reachable.__enter__()
        self.addCleanup(reachable.__exit__, None, None, None)
        others = [os.getpid() + 10**7]
        if socket.has_ipv6:
            other, answer = serve("::1", port)
            if answer:  # This computer may have no such address.
                others.append(other.pid)
        with patch.object(bot, "COMFY_PORT", port):
            self.assertTrue(bot.answers_from(ours.pid))
            for pid in others:
                self.assertFalse(bot.answers_from(pid))
            names = socket.getaddrinfo("localhost", int(port), type=socket.SOCK_STREAM)
            both = len(others) == 2 and "::1" in {place[0] for *_, place in names}
            self.assertEqual(bot.can_listen_again(ours.pid), not both)
            if len(others) == 2:
                self.assertTrue(bot.answers_from(other.pid, "::1"))
                self.assertFalse(bot.answers_from(ours.pid, "::1"))
                other.kill()
                other.wait()
                started.remove(other)
                other.stdout.close()
            real = socket.create_connection

            def connect(address, *more, **options):
                if address[0] == "192.0.2.77":  # No computer has this address.
                    raise TimeoutError
                return real(address, *more, **options)

            for args, free in (
                ((), True),
                (("--listen",), True),
                (("--listen", "0.0.0.0,::"), True),
                (("--listen=127.0.0.1",), True),
                (("--listen", "127.0.0.1,192.0.2.77"), False),
                (("--listen", "no.such.host.invalid"), False),
            ):
                with (
                    self.subTest(args=args),
                    patch.object(bot, "COMFY_ARGS", args),
                    patch.object(bot.socket, "create_connection", connect),
                ):
                    self.assertEqual(bot.can_listen_again(ours.pid), free)
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            unused_port = unused.getsockname()[1]
        with patch.object(bot, "COMFY_PORT", str(unused_port)), allow_port(unused_port):
            self.assertFalse(bot.answers_from(ours.pid))


class SettingsTest(unittest.TestCase):
    def setUp(self):
        environment = without_environment()
        environment.start()
        self.addCleanup(environment.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.profile = self.root / "profile.json"
        self.config = self.root / "config"
        self.config.mkdir()
        self.manager = False
        for name in ("one", "two"):
            for venv in (".venv", "venv"):
                python = self.root / name / venv / "bin/python"
                python.parent.mkdir(parents=True)
                python.touch()

        def run(command, **kwargs):
            self.assertEqual(command[1:], ["-c", "import cm_cli"])
            return SimpleNamespace(returncode=0 if self.manager else 1)

        folders = {system: str(self.config) for system in constants.DEFAULT_CONFIG}
        for patcher in (
            patch.object(comfy_launch.platform, "system", return_value="Linux"),
            patch.object(comfy_launch.subprocess, "run", run),
            patch.dict(constants.DEFAULT_CONFIG, folders),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def settings(self, workspace="one", args=("--cpu", "--novram"), port="8188"):
        return launch_fingerprint(self.root / workspace, self.profile, args, port)

    def configure(self, **values):
        lines = [f"{key} = {value}" for key, value in values.items()]
        (self.config / "config.ini").write_text("\n".join(["[DEFAULT]", *lines]))

    def test_every_setting_counts_and_nothing_else_does(self):
        first = self.settings()
        self.assertRegex(first, "^[0-9a-f]{64}$")
        seen = {first}

        def differs(name, settings):
            with self.subTest(name):
                self.assertIsNotNone(settings)
                self.assertNotIn(settings, seen)
                seen.add(settings)

        differs("folder", self.settings("two"))
        differs("arguments", self.settings(args=("--cpu",)))
        differs("their order", self.settings(args=("--novram", "--cpu")))
        differs("port", self.settings(port="8189"))
        self.profile.write_text('"nvidia"')
        differs("profile", self.settings())
        self.profile.unlink()
        self.manager = True
        differs("manager installed", self.settings())
        self.manager = False
        for mode in ("disable", "disable-gui", "enable-legacy-gui"):
            self.configure(manager_gui_mode=mode)
            differs(mode, self.settings())
        self.configure(manager_gui_enabled="False")
        differs("old manager mode", self.settings())
        # An installation and a start change these.
        self.configure(background="('127.0.0.1', 8188, 5)", recent_workspace="/%x")
        (self.root / "one/custom_nodes/tagger").mkdir(parents=True)
        (self.root / "one/.venv/lib").mkdir()
        self.assertEqual(self.settings(), first)
        (self.root / "one/.venv/bin/python").unlink()
        differs("environment", self.settings())

    def test_settings_that_cannot_be_read_are_no_settings(self):
        self.assertIsNone(self.settings("none"))
        self.profile.write_text("{")
        self.assertIsNone(self.settings())
        self.profile.unlink()
        (self.config / "config.ini").write_text("no section")
        self.assertIsNone(self.settings())

    def test_a_portable_bundle_has_settings_too(self):
        workspace = self.root / "bundle/ComfyUI"
        workspace.mkdir(parents=True)
        python = self.root / "bundle/python_embeded/python.exe"
        python.parent.mkdir()
        python.touch()
        with patch.object(comfy_launch.platform, "system", return_value="Windows"):
            first = self.settings("bundle/ComfyUI", ())
            self.assertIsNotNone(first)
            self.assertNotEqual(first, self.settings("bundle/ComfyUI", ("--cpu",)))


if __name__ == "__main__":
    unittest.main()
