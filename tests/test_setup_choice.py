"""Choosing optional parts of the host in Telegram."""

import itertools
import json
import tempfile
import threading
import unittest
from concurrent.futures import Future
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch

import bot
import telegram_setup
from setup_host import (
    EnvironmentsError,
    MissingUpscalerError,
    OptionPlan,
    SetupError,
    SetupPlan,
    SpaceError,
)
from tests.test_telegram_setup import INSTALLED, TAGGER, UPSCALER, SetupCase, plan
from workflow_defaults import fill_models, omit_example_hires

READY = OptionPlan()
host_setup = telegram_setup.host_setup  # The tests of the messages replace it.
BLOCKED = OptionPlan(error=SetupError("/secret"))
BASE = {"base": ("SDXL (6,938,078,334 bytes)",), "size": 6938078334}
OPTIONS = (-101, "options")
LACKS = SpaceError("/secret", 1.5 * 2**30)


EVENTS = [
    (name, chat) for name in ("owner", "other", "press") for chat in (-101, -102)
] + [("finish", -101)]


class Later:
    """An executor whose jobs end only when the test says so."""

    def __init__(self):
        self.jobs = []
        self.started = None

    def submit(self, work, *args):
        self.started = future = Future()
        self.jobs.append((future, work, args))
        return future

    def finish(self):
        for future, work, args in self.jobs:
            if not future.running() and not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(work(*args))
            except Exception as error:
                future.set_exception(error)
        self.jobs = []

    def shutdown(self):
        pass


class ChoiceCase(SetupCase):
    def activate_group(self, chat=-101):
        group = self.groups[chat] = self.create_group(chat)
        group.initialized = True
        return group

    def check(self, found, *, active=True, **kwargs):
        """Send /start, and return the last message about the host, if there is one."""
        self.plan = self.ready_plan = found
        if active and -101 not in self.groups:
            self.activate_group()
        with patch.object(bot, "comfy_configured", return_value=True):
            self.start(**kwargs)
        if self.route.job is not None:
            self.route.job[2].exception(timeout=3)
            self.route.tick()
        return self.shown()

    def shown(self, chat=-101):
        """Return the visible messages about the host by their ID."""
        messages = {}
        number = 1000
        for method, fields in self.calls:
            number += 1
            if (fields or {}).get("chat_id") != chat:
                continue
            if method == "sendMessage" and "reply_parameters" not in fields:
                messages[number] = fields
            elif method == "editMessageText":
                messages[fields["message_id"]] = fields
            elif method == "deleteMessage":
                messages.pop(fields["message_id"], None)
        return messages

    def only(self, messages):
        self.assertEqual(len(messages), 1, messages)
        return next(iter(messages.items()))

    def press(self, number, button, **kwargs):
        data, action = button["callback_data"].rsplit(":", 1)
        self.confirm(data, panel=number, action=action, **kwargs)
        return self.methods("answerCallbackQuery")[-1].get("text")

    def button(self, shown, action):
        """Return the button with this action, or the one that starts with it."""
        for button in self.buttons(shown):
            if button["callback_data"].split(":")[2].startswith(action):
                return button

    def finish(self):
        self.pending.set()
        self.tick_after_job()


class SetupChoiceTest(ChoiceCase):
    def test_every_message_installs_exactly_what_it_lists(self):
        states = {
            "installed": INSTALLED,
            "download": None,
            "ready": READY,
            "blocked": BLOCKED,
        }
        for (first, second), needs_base, space in itertools.product(
            itertools.product(states, states),
            (True, False),
            ("enough", "one", "none"),
        ):
            upscaler = states[first] or UPSCALER
            tagger = states[second] or TAGGER
            usable = (first in ("download", "ready")) | 2 * (
                second in ("download", "ready")
            )
            lacks = {frozenset(): None}
            for names in ({"Upscaler"}, {"WDTagger"}, {"Upscaler", "WDTagger"}):
                full = space == "none" or (space == "one" and len(names) == 2)
                lacks[frozenset(names)] = LACKS if full else None
            found = plan(
                upscaler=upscaler,
                tagger=tagger,
                space=lacks,
                **(BASE if needs_base else {}),
            )
            with self.subTest(first=first, second=second, base=needs_base, space=space):
                self.calls.clear()
                self.groups.clear()
                self.route.panels.clear()
                self.route.offers.clear()
                self.install_calls.clear()
                bot.group_rooms_file(-101).unlink(missing_ok=True)
                messages = self.check(found, active=not needs_base)
                if not needs_base and not usable:
                    self.assertEqual(messages, {})
                    continue
                number, shown = self.only(messages)
                seen = {}
                # Follow every button until each choice was on the screen.
                waiting = [shown]
                while waiting:
                    shown = waiting.pop()
                    selected = sum(
                        bit
                        for bit, name in ((1, "Hires"), (2, "Image to"))
                        for button in self.buttons(shown)
                        if button["text"].startswith(f"✅ {name}")
                    )
                    if selected in seen:
                        continue
                    seen[selected] = shown
                    for button in self.buttons(shown):
                        if button["callback_data"].split(":")[2].startswith("s"):
                            self.press(number, button)
                            waiting.append(self.shown()[number])
                self.assertEqual(set(seen), {c for c in range(4) if c & ~usable == 0})
                for choice in set(range(4)) - set(seen):
                    token = self.data(seen[0])
                    self.confirm(token, panel=number, action=f"i{choice}")
                    self.assertIsNone(self.route.job)
                for choice, shown in seen.items():
                    names = frozenset(telegram_setup.chosen_names(choice))
                    fits = not lacks[names]
                    can = fits and bool(needs_base or choice)
                    self.assertEqual(self.chosen(shown), choice if can else None)
                    self.assertEqual("needs 1.5 GiB more" in shown["text"], not fits)
                    self.assertNotIn("/secret", shown["text"])
                    for item in (*found.base, *upscaler.items, *tagger.items):
                        self.assertIn(item, shown["text"])
                    size = found.size
                    size += (choice & 1 > 0) * upscaler.size
                    size += (choice & 2 > 0) * tagger.size
                    self.assertIn(
                        f"Models to download: {telegram_setup.size_text(size)}",
                        shown["text"],
                    )
                    if not can:
                        # Nothing starts, even if someone makes up such a button.
                        token = self.data(shown)
                        self.confirm(token, panel=number, action=f"i{choice}")
                        self.assertIsNone(self.route.job)
                choices = [c for c, shown in seen.items() if self.chosen(shown) == c]
                if choices:
                    # The last message on the screen can be any of them.
                    choice = max(choices)
                    self.press(number, self.button(seen[choice], "i"))
                    self.finish()
                    self.pending.clear()
                    self.assertEqual(self.install_calls, [(found, choice)])

    def test_an_old_message_installs_what_it_shows(self):
        """Telegram can delay or drop the message with the new choice."""
        for code in (429, 500):
            for tries in (1, 5):
                with self.subTest(code=code, tries=tries):
                    self.calls.clear()
                    self.route.panels.clear()
                    self.route.progress.clear()
                    self.route.cooldown.clear()
                    self.install_calls.clear()
                    number, old = self.only(self.check(plan()))
                    for _ in range(tries):
                        self.fail_progress["editMessageText"] = code
                        self.press(number, self.button(old, "s1"))
                        self.clock += 11
                    self.fail_progress.clear()
                    # The screen still shows no choice, so there is nothing to start.
                    self.assertIsNone(self.button(old, "i"))
                    self.route.tick()
                    self.clock += 11
                    self.route.tick()
                    new = self.shown()[number]
                    self.assertEqual(self.chosen(new), 1)
                    self.press(number, self.button(new, "s3"))
                    # Pressing start of the previous screen still means that screen.
                    self.press(number, self.button(new, "i"))
                    self.finish()
                    self.pending.clear()
                    self.assertEqual([call[1] for call in self.install_calls], [1])

    def test_pressing_twice_changes_nothing(self):
        number, shown = self.only(self.check(plan()))
        select = self.button(shown, "s1")
        for _ in range(2):
            self.press(number, select)
            self.assertEqual(self.chosen(self.shown()[number]), 1)
        start = self.button(self.shown()[number], "i")
        self.assertIn("Installing", self.press(number, start))
        for button in (start, select, self.button(shown, "x")):
            self.assertIn("Installing", self.press(number, button))
        self.finish()
        self.assertEqual(len(self.install_calls), 1)
        self.assertIn("✅ Hires upscaling", self.shown()[number]["text"])
        self.assertIn("expired", self.press(number, start))
        self.assertIsNone(self.route.job)

    def test_nobody_else_can_use_the_buttons(self):
        for needs_base in (True, False):
            self.calls.clear()
            self.groups.clear()
            self.route.panels.clear()
            found = plan(**(BASE if needs_base else {}))
            number, shown = self.only(self.check(found, active=not needs_base))
            self.press(number, self.button(shown, "s1"))
            shown = self.shown()[number]
            for button in self.buttons(shown):
                for fields in (
                    {"user": 8},
                    {"user": 9},
                    {"user": 10},
                    {"user": 1087968824},
                    {"chat": -102},
                    {"message_thread_id": 29},
                    {"date": 0},
                ):
                    with self.subTest(button=button["text"], base=needs_base, **fields):
                        text = self.press(number, button, **fields)
                        self.assertIn("Only the Bot owner", text)
                        self.assertEqual(self.shown()[number], shown)
                        self.assertIsNone(self.route.job)
                self.press(number + 1, button)
                self.assertEqual(self.shown()[number], shown)
                self.assertIsNone(self.route.job)
        with patch.object(self.route, "is_owner", return_value=False):
            for button in self.buttons(shown):  # Someone else became the owner.
                self.assertIn("Only the Bot owner", self.press(number, button))
        self.assertEqual(self.shown()[number], shown)
        # The owner needs to be an administrator only to install.
        self.admins.discard((-101, 7))
        text = self.press(number, self.button(shown, "i"))
        self.assertIn("Only the Bot owner", text)
        with patch.object(bot.Bot, "admin_status", return_value=None):
            text = self.press(number, self.button(shown, "i"))
        self.assertIn("Try again shortly", text)
        self.assertIsNone(self.route.job)
        self.assertEqual(self.shown()[number], shown)
        self.assertFalse(self.install_calls)

    def test_rights_are_checked_again_before_the_installation(self):
        number, shown = self.only(self.check(plan()))
        self.press(number, self.button(shown, "s1"))
        self.press(number, self.button(self.shown()[number], "i"))
        self.admins.discard((-101, 7))
        self.finish()
        self.assertIn("Only the Bot owner", self.shown()[number]["text"])
        self.assertTrue(self.groups[-101].initialized)

    def test_old_buttons_expire(self):
        number, shown = self.only(self.check(plan()))
        self.clock += telegram_setup.OFFER_SECONDS - 1
        self.press(number, self.button(shown, "s1"))  # Using them keeps them.
        self.clock += telegram_setup.OFFER_SECONDS - 1
        self.assertIsNone(self.press(number, self.button(shown, "s1")))
        self.clock += telegram_setup.OFFER_SECONDS
        for forget in (False, True):  # The second time is after a restart.
            if forget:
                self.route.offers.clear()
                self.route.panels.clear()
            for button in self.buttons(shown):
                self.assertIn("expired", self.press(number, button))
        self.confirm("host-setup", panel=number, action="0" * 32)  # An old version's.
        self.assertIn("expired", self.methods("answerCallbackQuery")[-1]["text"])
        self.assertIsNone(self.route.job)

    def test_an_active_group_hears_only_about_what_can_be_installed(self):
        for found, expected in (
            (plan(), True),
            (plan(upscaler=INSTALLED), True),
            (plan(tagger=INSTALLED, upscaler=READY), True),
            (plan(upscaler=INSTALLED, tagger=INSTALLED), False),
            (plan(upscaler=INSTALLED, tagger=BLOCKED), False),
        ):
            for user, extra in ((7, {}), (8, {}), (9, {}), (10, {})) + (
                (7, {"sender_chat": {"id": -101}}),
            ):
                for thread in (None, 1, 55, 83):
                    self.calls.clear()
                    self.route.panels.clear()
                    self.route.offers.clear()
                    with self.subTest(user=user, thread=thread, **extra):
                        messages = self.check(found, user=user, thread=thread, **extra)
                        # The usual reply always comes first, in its own topic.
                        method, reply = next(
                            call for call in self.calls if call[0] == "sendMessage"
                        )
                        self.assertIn("already set up", reply["text"])
                        offered = expected and user == 7 and not extra
                        self.assertEqual(len(messages), offered)
                        if offered:
                            _, shown = self.only(messages)
                            self.assertNotIn("message_thread_id", shown)

    def test_a_new_start_moves_the_message_to_the_end(self):
        first, _ = self.only(self.check(plan()))
        second, shown = self.only(self.check(plan()))
        self.assertGreater(second, first)
        self.press(second, self.button(shown, "x"))
        self.assertEqual(self.shown(), {})
        self.assertFalse(self.route.offers)

    def test_a_restart_still_finds_the_message_of_the_activation(self):
        group = self.activate_group()
        group.start_progress_id = 555
        self.check(plan())
        self.assertEqual(group.start_progress_id, 555)

    def test_a_ready_host_offers_the_options_after_the_language_menu(self):
        for limited in (False, True):
            self.calls.clear()
            self.groups.clear()
            self.route.panels.clear()
            bot.group_rooms_file(-101).unlink(missing_ok=True)
            self.ready_plan, self.ready = plan(), True
            with self.subTest(limited=limited):
                self.start()
                if limited:
                    self.fail_progress["sendMessage"] = 429
                self.tick_after_job()
                if limited:
                    self.assertNotIn(OPTIONS, self.route.panels)
                    for _ in range(3):
                        self.clock += 10
                        self.route.tick()
                self.assertTrue(self.groups[-101].initialized)
                number, shown = self.only(self.shown())
                self.assertIn("Choose what to install", shown["text"])
                self.assertEqual(self.route.panels, {OPTIONS: number})
                # A restart only removes the message of the activation.
                self.route.restore_completed_progress(self.create_group(-101))
                self.only(self.shown())

    def test_someone_else_starting_a_ready_host_sees_no_options(self):
        self.ready_plan, self.ready = plan(), True
        self.admins.add((-101, 10))
        for user in (8, 10):
            self.calls.clear()
            self.groups.clear()
            bot.group_rooms_file(-101).unlink(missing_ok=True)
            self.start(user=user)
            self.tick_after_job()
            self.assertTrue(self.groups[-101].initialized)
            self.assertEqual(self.shown(), {})

    def test_a_check_makes_no_other_group_wait_for_a_new_start(self):
        self.admins.add((-102, 10))
        for optional in (True, False):
            self.calls.clear()
            self.groups.clear()
            self.route.panels.clear()
            for chat in (-101, -102):
                bot.group_rooms_file(chat).unlink(missing_ok=True)
            self.ready = True
            self.ready_plan = plan(upscaler=INSTALLED, tagger=INSTALLED)
            release = self.pending
            release.clear()

            def slow(*args):
                release.wait(3)
                return self.ready_plan

            with (
                self.subTest(optional=optional),
                patch.object(telegram_setup, "host_setup", slow),
                patch.object(bot, "comfy_configured", return_value=True),
            ):
                if optional:
                    self.activate_group()
                self.start()
                job = self.route.job
                self.start(chat=-102)
                self.start(chat=-102, user=10)
                self.assertIs(self.route.job, job)
                # Someone else cannot take the place of the owner.
                self.assertEqual(self.route.waiting[-102].owner, 7)
                _, shown = self.only(self.shown(-102))
                self.assertIn("Checking the host", shown["text"])
                release.set()
                for _ in range(2):
                    self.route.job[2].result(timeout=3)
                    self.route.tick()
                self.assertTrue(self.groups[-102].initialized)
                self.assertFalse(self.route.waiting)
                self.assertIsNone(self.route.job)
                self.assertNotIn("in progress", str(self.calls))

    def reset(self, *active):
        self.calls.clear()
        self.groups.clear()
        self.install_calls.clear()
        for state in (self.route.panels, self.route.offers, self.route.waiting):
            state.clear()
        for chat in (-101, -102, -103):
            bot.group_rooms_file(chat).unlink(missing_ok=True)
            self.admins.add((chat, 7))
        for chat in active:
            self.activate_group(chat)

    def run_jobs(self):
        for _ in range(6):
            if self.route.job is None:
                break
            self.route.job[2].exception(timeout=3)
            self.route.tick()
        self.assertIsNone(self.route.job)
        self.assertFalse(self.route.waiting)

    def test_every_group_gets_its_turn(self):
        """The first group keeps the host busy when the second one sends /start."""
        self.admins.update({(-102, 8), (-102, 10)})
        people = ((7, {}), (8, {}), (10, {}), (7, {"sender_chat": {"id": -102}}))
        for first, second, installing, (user, extra) in itertools.product(
            ("new", "active"), ("new", "active"), (True, False), people
        ):
            with (
                self.subTest(
                    first=first,
                    second=second,
                    installing=installing,
                    user=user,
                    **extra,
                ),
                patch.object(bot, "comfy_configured", return_value=True),
            ):
                self.reset(
                    *([-101] if first == "active" else []),
                    *([-102] if second == "active" else []),
                )
                self.pending.clear()
                needs = BASE if "new" in (first, second) else {}
                self.plan, self.ready = plan(**needs), False
                self.start()
                if installing:
                    self.route.job[2].result(timeout=3)
                    self.route.tick()
                    number, shown = self.only(self.shown())
                    self.press(number, self.button(shown, "s1"))
                    self.press(number, self.button(self.shown()[number], "i"))
                self.start(chat=-102, user=user, **extra)
                replies = str(self.methods("sendMessage"))
                self.ready_plan = plan(upscaler=INSTALLED)
                self.pending.set()
                self.run_jobs()
                self.assertEqual(len(self.install_calls), installing)
                owner = user == 7 and not extra
                messages = self.shown(-102)
                if second == "active":
                    self.assertIn("already set up", replies)
                    self.assertNotIn("in progress", replies)
                    self.assertEqual(len(messages), owner)
                elif installing:
                    self.assertIn("in progress", replies)
                    self.assertEqual(messages, {})
                else:
                    _, shown = self.only(messages)
                    self.assertEqual("Choose what" in shown["text"], owner)
                    self.assertEqual("can install" in shown["text"], not owner)
                for shown in messages.values() if owner else ():
                    self.assertIn("Choose what to install", shown["text"])

    def test_any_order_of_two_groups_and_two_people(self):
        """Every start gets its result, and only the owner changes the owner's buttons."""
        for active in ((), (-101,), (-101, -102)):
            for events in itertools.product(EVENTS, repeat=4):
                self.follow(active, events)

    def follow(self, active, events):
        self.reset(*active)
        self.admins.add((-102, 8))
        self.plan = plan(**({} if active else BASE))
        self.ready_plan = plan()  # Something is always left to choose.
        self.ready, self.pending = False, threading.Event()
        self.pending.set()
        jobs = self.route.executor = Later()
        self.route.job = None
        self.route.progress.clear()
        self.route.activations.clear()
        self.options = {}
        installs, asked = 0, set()

        with (
            self.subTest(active=active, events=events),
            patch.object(bot, "comfy_configured", return_value=True),
        ):
            for name, chat in events:
                other = -203 - chat
                before = self.shown(chat)
                key = (chat, "options") if chat in self.groups else chat
                offered = [
                    offer
                    for offer in self.route.offers.values()
                    if offer.start.panel == key
                ]
                beside = self.shown(other)
                if name == "owner":
                    self.start(chat=chat)
                    busy = self.route.job is not None and self.route.job[1]
                    if chat in self.groups or not busy:
                        asked.add(chat)
                elif name == "other":
                    self.start(chat=chat, user=8)
                    if offered:  # The owner's buttons stay on the screen.
                        self.assertEqual(self.shown(chat), before)
                elif name == "finish":
                    jobs.finish()
                    self.route.tick()
                    continue
                elif before:
                    number, screen = max(before.items())
                    button = self.button(screen, "i") or self.button(screen, "s1")
                    if button is None:
                        continue
                    self.press(number, button, chat=chat)
                    if self.route.job is not None and self.route.job[1]:
                        installs += self.route.job[2] is jobs.started
                        jobs.started = None
                self.assertEqual(self.shown(other), beside)
            for _ in range(12):
                jobs.finish()
                self.route.tick()
            self.assertIsNone(self.route.job)
            self.assertFalse(self.route.waiting)
            self.assertEqual(len(self.install_calls), installs)
            for chat in (-101, -102):
                messages = self.shown(chat)
                self.assertLessEqual(len(messages), 2 if chat not in active else 1)
                for screen in messages.values():
                    self.assertNotIn("Checking the host", screen["text"])
                    self.assertNotIn("Installing the", screen["text"])
                if chat not in asked:
                    continue
                if chat in self.groups and chat not in active and not messages:
                    # Only the base was chosen, so there is nothing more to say.
                    self.assertIn(0, [choice for _, choice in self.install_calls])
                    continue
                self.assertTrue(messages)
                number, screen = max(messages.items())
                if self.buttons(screen):  # They work, and nothing is left over.
                    answer = self.press(number, self.buttons(screen)[0], chat=chat)
                    self.assertIsNone(answer)

    def test_the_owner_gets_the_result_of_a_check_that_already_runs(self):
        self.admins.add((-101, 10))
        for others in ((8,), (10, 8)):
            for needs in (BASE, {}):
                with self.subTest(others=others, base=bool(needs)):
                    self.reset()
                    self.plan = plan(**needs)
                    self.route.executor = jobs = Later()
                    for user in (*others, 7, *others):
                        self.start(user=user)
                    self.assertEqual(len(jobs.jobs), 1)
                    jobs.finish()
                    self.route.tick()
                    _, shown = self.only(self.shown())
                    self.assertIn("Choose what to install", shown["text"])

    def test_only_the_latest_request_of_a_group_waits(self):
        self.reset(-101, -102)
        with patch.object(bot, "comfy_configured", return_value=True):
            self.plan = plan()
            self.start()
            for _ in range(3):
                self.start(chat=-102)
                self.start()  # Its own check is already running.
            self.assertEqual(list(self.route.waiting), [(-102, "options")])
            self.assertEqual(self.shown(-102), {})  # Nobody asked for this check.
            self.run_jobs()
        self.only(self.shown())
        self.only(self.shown(-102))

    def test_nobody_can_take_the_buttons_of_the_owner(self):
        people = ((8, {}), (9, {}), (10, {}), (7, {"sender_chat": {"id": -101}}))
        for kind, busy, (user, extra) in itertools.product(
            ("base", "options", "retry"), ("idle", "check", "install"), people
        ):
            with (
                self.subTest(kind=kind, busy=busy, user=user, **extra),
                patch.object(bot, "comfy_configured", return_value=True),
            ):
                self.reset(*([] if kind == "base" else [-101]), -102)
                found = plan(**(BASE if kind == "base" else {}))
                number, shown = self.only(self.check(found, active=kind != "base"))
                self.press(number, self.button(shown, "s1"))
                if kind == "retry":
                    self.pending.clear()
                    self.press(number, self.button(self.shown()[number], "i"))
                    self.finish_with(TimeoutError())
                    self.failure = None
                shown = self.shown()[number]
                self.pending.clear()
                if busy != "idle":
                    self.start(chat=-102)
                    if busy == "install":
                        self.route.job[2].result(timeout=3)
                        self.route.tick()
                        other, choice = self.only(self.shown(-102))
                        for action in ("s2", "i"):
                            self.press(other, self.button(choice, action), chat=-102)
                            choice = self.shown(-102)[other]
                self.start(user=user, **extra)
                self.assertEqual(self.only(self.shown()), (number, shown))
                self.pending.set()
                self.run_jobs()
                self.assertEqual(self.only(self.shown()), (number, shown))
                # The owner can go on as if nothing had happened.
                self.pending.clear()
                before = len(self.install_calls)
                self.press(number, self.button(shown, "r" if kind == "retry" else "i"))
                self.pending.set()
                self.run_jobs()
                self.assertEqual(
                    len(self.install_calls) - before, 0 if kind == "retry" else 1
                )

    def test_a_new_owner_can_replace_the_buttons_of_the_old_one(self):
        number, _ = self.only(self.check(plan(**BASE), active=False))
        self.route.is_owner = lambda user: user == 8
        _, shown = self.only(self.check(plan(**BASE), active=False, user=8))
        self.assertIsNone(self.press(number, self.button(shown, "s1"), user=8))
        self.assertIn("Only the Bot", self.press(number, self.button(shown, "s1")))

    def test_the_owners_buttons_work_until_the_next_message(self):
        with patch.object(bot, "comfy_configured", return_value=True):
            number, shown = self.only(self.check(plan()))
            self.start()
            self.press(number, self.button(shown, "s1"))  # The new check still runs.
            shown = self.shown()[number]
            self.assertEqual(self.chosen(shown), 1)
            self.assertIn("in progress", self.press(number, self.button(shown, "i")))
            self.plan = plan()
            self.run_jobs()
            new, _ = self.only(self.shown())
            self.assertGreater(new, number)
            # A check that fails leaves the buttons alone.
            with patch.object(telegram_setup, "host_setup", side_effect=OSError):
                self.start()
                self.run_jobs()
            self.assertEqual(self.only(self.shown())[0], new)
            self.assertIsNone(self.press(new, self.button(self.shown()[new], "s1")))
            # Someone installed everything on the host.
            self.plan = plan(upscaler=INSTALLED, tagger=INSTALLED)
            self.start()
            self.run_jobs()
            self.assertEqual(self.shown(), {})

    def test_the_space_is_checked_again_before_the_installation(self):
        def space(level):
            return {
                frozenset(): None,
                frozenset({"Upscaler"}): None if level in ("one", "all") else LACKS,
                frozenset({"WDTagger"}): None if level in ("one", "all") else LACKS,
                frozenset({"Upscaler", "WDTagger"}): None if level == "all" else LACKS,
            }

        with (
            patch.object(telegram_setup, "file_lock", return_value=nullcontext()),
            patch.object(bot, "COMFY_CLI", True),
        ):
            for choice, offered, now in itertools.product(
                (0, 1, 2, 3), ("all", "one"), ("base", "one", "all", "nothing")
            ):
                names = frozenset(telegram_setup.chosen_names(choice))
                if space(offered)[names]:
                    continue  # That screen has no button to start.
                first = plan(space=space(offered), **BASE)
                current = plan(space=space(now), **BASE)
                result = SetupPlan((), {})

                def setup(args, root, *, preview=False, progress=None):
                    if preview and now == "nothing":
                        raise LACKS
                    return current if preview else result

                with (
                    self.subTest(choice=choice, offered=offered, now=now),
                    patch.object(telegram_setup, "setup", side_effect=setup) as calls,
                ):
                    request = (self.root, first, choice, lambda: True)
                    if now == "nothing" or space(now)[names]:
                        with self.assertRaises(SpaceError):
                            host_setup(*request)
                        calls.assert_called_once()
                    else:
                        self.assertIs(host_setup(*request), result)
                        self.assertEqual(calls.call_count, 2)

    def test_a_disk_that_fills_up_is_explained_and_can_be_tried_again(self):
        number, shown = self.only(self.check(plan()))
        self.press(number, self.button(shown, "s1"))
        self.press(number, self.button(self.shown()[number], "i"))
        self.finish_with(LACKS)
        shown = self.shown()[number]
        self.assertIn("at least 1.5 GiB more", shown["text"])
        self.failure = None
        full = {frozenset({"Upscaler"}): LACKS}
        for space, chosen in ((full, None), ({}, 1)):
            self.plan = plan(space=space)
            self.press(number, self.button(shown, "r"))
            self.run_jobs()
            now = self.shown()[number]
            self.assertEqual(self.chosen(now), chosen)
            self.assertEqual("needs 1.5 GiB more" in now["text"], chosen is None)
            if chosen is None:
                self.check(plan(space=space))  # The first button is gone by now.
                number, shown = self.only(self.shown())
                self.press(number, self.button(shown, "s1"))
                break

    def test_the_log_has_the_reason_that_the_message_leaves_out(self):
        for active in (True, False):
            self.reset()
            blocked = plan(tagger=BLOCKED, **({} if active else BASE))
            blocked = replace(blocked, failures={"WDTagger": BLOCKED.error})
            with self.subTest(active=active), self.assertLogs(level="WARNING") as logs:
                _, shown = self.only(self.check(blocked, active=active))
            self.assertIn("Bot's log on the host has the reason", shown["text"])
            self.assertIn("WDTagger is not installed (/secret)", str(logs.output))

    def test_a_failed_request_does_not_deny_the_rights(self):
        group = self.activate_group()
        self.assertIs(group.admin_status(7), True)
        self.assertIs(group.admin_status(10), False)
        self.assertIs(group.admin_status(None), False)
        with patch.object(bot, "telegram_request", side_effect=OSError()):
            self.assertIsNone(group.admin_status(7))
            self.assertIs(group.is_admin(7), False)
        self.fail_progress.clear()

    def test_another_group_hears_about_an_installation(self):
        number, shown = self.only(self.check(plan()))
        self.press(number, self.button(shown, "s1"))
        self.press(number, self.button(self.shown()[number], "i"))
        self.start(chat=-102)
        self.assertIn("in progress", self.methods("sendMessage")[-1]["text"])
        self.finish()
        self.assertEqual(len(self.install_calls), 1)
        self.assertIn("✅ Hires upscaling", self.shown()[number]["text"])
        self.assertNotIn(-102, self.groups)

    def test_each_result_names_what_works_and_what_to_do(self):
        errors = {
            "Upscaler": MissingUpscalerError({"/secret/a.pth"}),
            "WDTagger": EnvironmentsError([(Path("/secret/.venv"), "3.15.1")]),
        }
        for choice, failed, waits in itertools.product(
            (1, 2, 3), (0, 1, 2, 3), (True, False)
        ):
            if failed & ~choice:
                continue
            with self.subTest(choice=choice, failed=failed, waits=waits):
                self.calls.clear()
                self.route.panels.clear()
                self.pending.clear()
                self.route.tagger_waits = lambda: waits
                names = telegram_setup.chosen_names(failed)
                self.options = {name: errors[name] for name in names}
                number, shown = self.only(self.check(plan()))
                self.press(number, self.button(shown, f"s{choice & 1 or 2}"))
                if choice == 3:
                    self.press(number, self.button(self.shown()[number], "s3"))
                self.press(number, self.button(self.shown()[number], "i"))
                self.finish()
                _, shown = self.only(self.shown())
                text = shown["text"]
                for bit, name in ((1, "Hires upscaling"), (2, "Image to tags")):
                    self.assertEqual(f"✅ {name}" in text, bool(choice & ~failed & bit))
                    self.assertEqual(f"❌ {name}" in text, bool(failed & bit))
                tagged = bool(choice & ~failed & 2)
                self.assertEqual("/settings" in text, tagged)
                self.assertEqual("press Start" in text, tagged and waits)
                self.assertEqual(bool(self.button(shown, "r")), bool(failed))
                self.assertNotIn("/secret", str(self.calls))
                self.assertTrue(self.groups[-101].initialized)

    def test_a_failed_installation_can_be_tried_again(self):
        number, shown = self.only(self.check(plan()))
        self.press(number, self.button(shown, "s2"))
        for error in (
            SetupError("Host setup changed after confirmation. /secret"),
            TimeoutError("/secret"),
        ):
            self.pending.clear()
            self.failure = error
            self.press(number, self.button(self.shown()[number], "i"))
            self.pending.set()
            self.route.job[2].exception(timeout=3)
            self.route.tick()
            _, shown = self.only(self.shown())
            self.assertNotIn("/secret", str(self.calls))
            self.clock += 3600  # The reason can take a while to correct.
            self.route.tick()
            self.ready_plan = plan()
            self.press(number, self.button(shown, "r"))
            self.route.job[2].result(timeout=3)
            self.route.tick()
            self.assertEqual(self.chosen(self.shown()[number]), 2)
        # Someone corrected it on the host meanwhile.
        self.pending.clear()
        self.press(number, self.button(self.shown()[number], "i"))
        self.finish_with(TimeoutError())
        self.plan = plan(upscaler=INSTALLED, tagger=INSTALLED)
        self.press(number, self.button(self.shown()[number], "r"))
        self.route.job[2].result(timeout=3)
        self.route.tick()
        self.assertIn("both installed", self.shown()[number]["text"])

    def finish_with(self, error):
        self.failure = error
        self.pending.set()
        self.route.job[2].exception(timeout=3)
        self.route.tick()

    def test_without_an_owner_the_group_learns_how_to_register(self):
        self.route.has_owner = lambda: False
        self.route.is_owner = lambda _: False
        self.admins.add((-101, 10))
        for user in (7, 10):
            self.calls.clear()
            self.route.panels.clear()
            _, shown = self.only(self.check(plan(**BASE), active=False, user=user))
            self.assertIn("no owner yet", shown["text"])
            self.assertFalse(self.buttons(shown))
            self.assertNotIn("t.me", shown["text"])

    def test_long_names_fit_into_a_message(self):
        long = OptionPlan(tuple(f"{n} -> {'模型' * 3000}" for n in range(3)), 5)
        found = plan(base=("x" * 9000,) * 4, upscaler=long, tagger=long)
        _, shown = self.only(self.check(found, active=False))
        self.assertLess(len(shown["text"].encode("utf-16-le")) // 2, 4096)
        for button in self.buttons(shown):
            self.assertLessEqual(len(button["callback_data"].encode()), 64)

    def test_every_language_has_every_text(self):
        from translations import CATALOGS

        english = CATALOGS["en"]
        for language, catalog in CATALOGS.items():
            for key in english:
                if key.startswith("setup_") or key == "tagger_not_loaded":
                    with self.subTest(language=language, key=key):
                        self.assertIn(key, catalog)
                        fields = {
                            part.split("}")[0] for part in catalog[key].split("{")[1:]
                        }
                        expected = {
                            part.split("}")[0] for part in english[key].split("{")[1:]
                        }
                        self.assertEqual(fields, expected)


class NewOptionTest(unittest.TestCase):
    """Groups that were active before an option was installed."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workflow = self.root / "workflow.local.json"
        self.tagger = self.root / "tagger.local.json"
        for patcher in (
            patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"),
            patch.object(bot, "WORKFLOW", self.workflow),
            patch.object(bot, "TAG_WORKFLOW", self.tagger),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_hires_works_and_stays_off_until_someone_turns_it_on(self):
        text = (bot.DIRECTORY / "examples/text-to-image-hires.json").read_text()
        plain, full = json.loads(text), json.loads(text)
        fill_models(plain, checkpoint="a.safetensors")
        omit_example_hires(plain)
        fill_models(full, checkpoint="a.safetensors", upscaler="new.pth")
        edited = deepcopy(plain)
        bot.set_widget(bot.find_node(edited, "KSampler"), "steps", 7)
        fill_models(edited, upscaler="new.pth")
        for name, after in (("unedited", full), ("edited", edited)):
            for direct in (None, False, True):
                with self.subTest(workflow=name, direct=direct):
                    self.workflow.write_text(json.dumps(plain))
                    bot.group_rooms_file(-101).unlink(missing_ok=True)
                    group = bot.Bot("", -101, None, None, SimpleQueue())
                    self.assertTrue(group.initialize_generation_settings(activate=True))
                    self.assertIsNone(group.generation_settings["direct"])
                    self.assertIsNone(bot.host_upscaler())
                    group.save_generation_settings(direct=direct)
                    self.workflow.write_text(json.dumps(after))
                    # The same after a restart, which reads the saved settings.
                    for group in (group, bot.Bot("", -101, None, None, SimpleQueue())):
                        self.assertTrue(group.initialize_generation_settings())
                        self.assertEqual(group.generation_settings["direct"], direct)
                        self.assertEqual(bot.host_upscaler(), "new.pth")
                        active = group.generation_workflow(42)
                        switch = bot.hires_node(active, bot.HIRES_SWITCH)
                        self.assertEqual(switch is not None, name == "unedited")
                        if switch:
                            self.assertEqual(
                                bot.get_widget(switch, "switch"), direct is True
                            )

    def test_an_active_group_gets_its_threshold_when_it_tags(self):
        self.workflow.write_text(
            (bot.DIRECTORY / "examples/text-to-image-hires.json").read_text()
        )
        group = bot.Bot("", -101, None, None, SimpleQueue())
        self.assertTrue(group.initialize_generation_settings(activate=True))
        self.assertNotIn("tag_threshold", group.generation_settings)
        self.assertFalse(bot.tag_workflow_configured())
        self.tagger.write_text(
            (bot.DIRECTORY / "examples/image-to-text.json").read_text()
        )
        self.assertTrue(bot.tag_workflow_configured())
        self.assertEqual(group.tagging_threshold(), bot.get_threshold())

    def test_tagging_before_a_restart_says_what_to_do(self):
        failed = bot.ComfyError("generation_failed")
        for answer, expected in (
            ({}, "tagger_not_loaded"),
            ({"WDTagger": {}}, "generation_failed"),
            (OSError(), "generation_failed"),
            ([], "generation_failed"),
        ):
            with (
                self.subTest(answer=answer),
                patch.object(bot, "run_workflow", side_effect=failed),
                patch.object(bot, "request_json", side_effect=[answer]),
                self.assertRaises(bot.ComfyError) as raised,
            ):
                bot.tag_image("a.png", 0.3, None)
            self.assertEqual(str(raised.exception), expected)
        with (
            patch.object(bot, "run_workflow", side_effect=bot.Cancelled),
            patch.object(bot, "request_json") as ask,
            self.assertRaises(bot.Cancelled),
        ):
            bot.tag_image("a.png", 0.3, None)
        ask.assert_not_called()
