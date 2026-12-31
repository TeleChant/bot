"""Choosing optional parts of the host in Telegram."""

import itertools
import json
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch

from tests.patches import patch_users
from tests.test_telegram_setup import INSTALLED, TAGGER, UPSCALER, SetupCase, plan
from app.chat import updates
from app.chat.bot import Bot
from app.chat.bot.rooms import group_rooms_file
from app.comfy import api as comfy_api
from app.comfy import jobs as comfy_jobs
from app.comfy import models as comfy_models
from app.comfy import state
from app.comfy import tagger as comfy_tagger
from app.paths import ASSETS
from app.setup.setup_host import OptionPlan, SetupPlan
from app.setup.space import SpaceError
from app.setup.telegram_setup import host_run, texts
from app.storage.files import SetupError
from app.workflow import canvas as workflow_canvas
from app.workflow import workflow_defaults
from app.workflow.workflow_defaults import fill_models, omit_example_hires

READY = OptionPlan()
host_setup = host_run.host_setup  # The tests of the messages replace it.
BASE = {"base": ("SDXL (6,938,078,334 bytes)",), "size": 6938078334}
LACKS = SpaceError("/secret", 1.5 * 2**30)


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
        with patch.object(updates, "comfy_configured", return_value=True):
            self.start(**kwargs)
        if self.route.job is not None:
            self.route.job[2].exception(timeout=3)
            self.route.tick()
        return self.shown()

    def shown(self, chat=-101):
        """Return the visible messages about the host by their ID."""
        messages = {}
        number = 1000
        group = self.groups.get(chat)
        already_started = group.tr("already_started") if group else None
        for method, fields in self.calls:
            number += 1
            if (fields or {}).get("chat_id") != chat:
                continue
            if (
                method == "sendMessage"
                and "reply_parameters" not in fields
                and fields.get("text") != already_started
            ):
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
        for toggles, selected in (((), 0), (("s1",), 1), (("s2", "s3"), 3)):
            with self.subTest(selected=selected):
                self.calls.clear()
                self.groups.clear()
                self.install_calls.clear()
                group_rooms_file(-101).unlink(missing_ok=True)
                found = plan(**BASE)
                number, shown = self.only(self.check(found, active=False))
                for toggle in toggles:
                    self.press(number, self.button(shown, toggle))
                    shown = self.shown()[number]
                self.assertEqual(self.chosen(shown), selected)
                expected_size = BASE["size"]
                for bit, option in ((1, UPSCALER), (2, TAGGER)):
                    if selected & bit:
                        expected_size += option.size
                self.assertIn(
                    f"Models to download: {texts.size_text(expected_size)}",
                    shown["text"],
                )
                for item in (*found.base, *UPSCALER.items, *TAGGER.items):
                    self.assertIn(item, shown["text"])
                self.assertNotIn("/secret", shown["text"])
                self.press(number, self.button(shown, "i"))
                self.finish()
                self.pending.clear()
                self.assertEqual(self.install_calls, [(found, selected)])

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
        with patch.object(Bot, "admin_status", return_value=None):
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
        self.clock += texts.OFFER_SECONDS - 1
        self.press(number, self.button(shown, "s1"))  # Using them keeps them.
        self.clock += texts.OFFER_SECONDS - 1
        self.assertIsNone(self.press(number, self.button(shown, "s1")))
        self.clock += texts.OFFER_SECONDS
        for forget in (False, True):  # The second time is after a restart.
            if forget:
                self.route.offers.clear()
                self.route.panels.clear()
            for button in self.buttons(shown):
                self.assertIn("expired", self.press(number, button))
        self.confirm("host-setup", panel=number, action="0" * 32)  # An old version's.
        self.assertIn("expired", self.methods("answerCallbackQuery")[-1]["text"])
        self.assertIsNone(self.route.job)

    def reset(self, *active):
        self.calls.clear()
        self.groups.clear()
        self.install_calls.clear()
        for state in (self.route.panels, self.route.offers, self.route.waiting):
            state.clear()
        for chat in (-101, -102, -103):
            group_rooms_file(chat).unlink(missing_ok=True)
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

    def test_the_space_is_checked_again_before_the_installation(self):
        def space(level):
            return {
                frozenset(): None,
                frozenset({"Upscaler"}): None if level in ("one", "all") else LACKS,
                frozenset({"WDTagger"}): None if level in ("one", "all") else LACKS,
                frozenset({"Upscaler", "WDTagger"}): None if level == "all" else LACKS,
            }

        with (
            patch.object(host_run, "file_lock", return_value=nullcontext()),
            patch.object(state, "COMFY_CLI", True),
        ):
            for choice, offered, now in itertools.product(
                (0, 1, 2, 3), ("all", "one"), ("base", "one", "all", "nothing")
            ):
                names = frozenset(texts.chosen_names(choice))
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
                    patch.object(host_run, "setup", side_effect=setup) as calls,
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


class LocaleTest(unittest.TestCase):
    def test_every_language_has_every_text(self):
        from collections import Counter
        from string import Formatter

        from app.translations import CATALOGS

        def placeholders(text):
            return Counter(
                field for _, field, _, _ in Formatter().parse(text) if field is not None
            )

        self.assertEqual(set(CATALOGS), {"en", "zh-Hant", "zh-Hans", "ja"})
        english = CATALOGS["en"]
        for language, catalog in CATALOGS.items():
            with self.subTest(language=language):
                self.assertEqual(catalog.keys(), english.keys())
                for key in english:
                    with self.subTest(key=key):
                        self.assertEqual(
                            placeholders(catalog[key]), placeholders(english[key])
                        )


class NewOptionTest(unittest.TestCase):
    """Groups that were active before an option was installed."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workflow = self.root / "workflow.local.json"
        self.tagger = self.root / "tagger.local.json"
        for patcher in (
            patch.object(state, "ROOMS_FILE", self.root / "rooms.json"),
            patch.object(state, "WORKFLOW", self.workflow),
            patch.object(state, "TAG_WORKFLOW", self.tagger),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_hires_works_and_stays_off_until_someone_turns_it_on(self):
        text = (ASSETS / "examples/text-to-image-hires.json").read_text()
        plain, full = json.loads(text), json.loads(text)
        fill_models(plain, checkpoint="a.safetensors")
        omit_example_hires(plain)
        fill_models(full, checkpoint="a.safetensors", upscaler="new.pth")
        edited = deepcopy(plain)
        workflow_defaults.set_widget(
            workflow_defaults.find_node(edited, "KSampler"), "steps", 7
        )
        fill_models(edited, upscaler="new.pth")
        for name, after in (("unedited", full), ("edited", edited)):
            for direct in (None, False, True):
                with self.subTest(workflow=name, direct=direct):
                    self.workflow.write_text(json.dumps(plain))
                    group_rooms_file(-101).unlink(missing_ok=True)
                    group = Bot("", -101, None, None, SimpleQueue())
                    self.assertTrue(group.initialize_generation_settings(activate=True))
                    self.assertIsNone(group.generation_settings["direct"])
                    self.assertIsNone(comfy_models.host_upscaler())
                    group.save_generation_settings(direct=direct)
                    self.workflow.write_text(json.dumps(after))
                    # The same after a restart, which reads the saved settings.
                    for group in (group, Bot("", -101, None, None, SimpleQueue())):
                        self.assertTrue(group.initialize_generation_settings())
                        self.assertEqual(group.generation_settings["direct"], direct)
                        self.assertEqual(comfy_models.host_upscaler(), "new.pth")
                        active = group.generation_workflow(42)
                        switch = workflow_canvas.hires_node(
                            active, workflow_canvas.HIRES_SWITCH
                        )
                        self.assertEqual(switch is not None, name == "unedited")
                        if switch:
                            self.assertEqual(
                                workflow_defaults.get_widget(switch, "switch"),
                                direct is True,
                            )

    def test_an_active_group_gets_its_threshold_when_it_tags(self):
        self.workflow.write_text(
            (ASSETS / "examples/text-to-image-hires.json").read_text()
        )
        group = Bot("", -101, None, None, SimpleQueue())
        self.assertTrue(group.initialize_generation_settings(activate=True))
        self.assertNotIn("tag_threshold", group.generation_settings)
        self.assertFalse(comfy_tagger.tag_workflow_configured())
        self.tagger.write_text((ASSETS / "examples/image-to-text.json").read_text())
        self.assertTrue(comfy_tagger.tag_workflow_configured())
        self.assertEqual(group.tagging_threshold(), comfy_tagger.get_threshold())

    def test_tagging_before_a_restart_says_what_to_do(self):
        failed = comfy_api.ComfyError("generation_failed")
        for answer, expected in (
            ({}, "tagger_not_loaded"),
            ({"WDTagger": {}}, "generation_failed"),
            (OSError(), "generation_failed"),
            ([], "generation_failed"),
        ):
            with (
                self.subTest(answer=answer),
                patch.object(comfy_tagger, "run_workflow", side_effect=failed),
                patch.object(comfy_api, "request_json", side_effect=[answer]),
                self.assertRaises(comfy_api.ComfyError) as raised,
            ):
                comfy_tagger.tag_image("a.png", 0.3, None)
            self.assertEqual(str(raised.exception), expected)
        with (
            patch.object(
                comfy_tagger, "run_workflow", side_effect=comfy_jobs.Cancelled
            ),
            patch_users((comfy_api, comfy_tagger), "request_json") as ask,
            self.assertRaises(comfy_jobs.Cancelled),
        ):
            comfy_tagger.tag_image("a.png", 0.3, None)
        ask.assert_not_called()
