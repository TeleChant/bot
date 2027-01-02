import html
import io
import re
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image

from tests.bot_files import agree_to_sdxl
from tests.fake_telegram import FakeTransport, ForumMessages
from tests.patches import patch_comfy_requests
from app.chat import panels, updates
from app.chat.bot import Bot
from app.chat.bot import jobs as bot_jobs
from app.comfy import api as comfy_api
from app.comfy import idle as comfy_idle
from app.comfy import models as comfy_models
from app.comfy import state
from app.comfy import tagger as comfy_tagger
from app.messaging import telegram_api
from app.paths import ASSETS
from app.workflow import content_filter
from app.workflow import prompts as workflow_prompts


class FilterReadinessTest(unittest.TestCase):
    chat = -101
    other_chat = -102
    admin = 8
    panel = 31
    api = "https://telegram.test/api"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(bot_jobs, "start_comfy"))
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        agree_to_sdxl(self.root, self.admin, 11)
        self.tagger = self.root / "tagger.json"
        self.catalog = set()
        self.admins = {(self.chat, self.admin), (self.other_chat, self.admin)}
        self.idle = comfy_idle.IdleTimer(5)
        self.executor = Mock()
        stack.enter_context(
            patch.multiple(
                state,
                DATA=self.root,
                ROOMS_FILE=self.root / "rooms.json",
                TAG_WORKFLOW=self.tagger,
                WORKFLOW=ASSETS / "examples/text-to-image-hires.json",
                OUTPUT=self.root,
                INPUT=self.root,
            )
        )
        self.requests = stack.enter_context(
            patch_comfy_requests(side_effect=self.request)
        )
        stack.enter_context(
            patch.object(
                telegram_api, "_active_transport", FakeTransport(self.requests)
            )
        )
        self.group = self.load()
        self.other = self.load(self.other_chat)
        for group in (self.group, self.other):
            group.initialized = True
            group.bot_id = 9
            group.rooms = {
                panels.SETTINGS: {"thread": 17},
                panels.TAGGER: {"thread": 27},
            }
            group.panel_messages[17, "settings"] = (self.panel,)
            group.save_generation_settings(content_filter_terms=["cat"])

    def load(self, chat=-101):
        return Bot(self.api, chat, self.idle, self.executor, SimpleQueue())

    def request(self, url, fields=None, **kwargs):
        if "/object_info/" in url:
            node = url.rsplit("/", 1)[-1]
            return {node: {"name": node}} if node in self.catalog else {}
        if url.endswith("/getChatMember"):
            authorized = (fields["chat_id"], fields["user_id"]) in self.admins
            return {"result": {"status": "administrator" if authorized else "member"}}
        return {"result": {"message_id": self.panel}}

    def forum_update(
        self, forum, group, *, action=None, text="", reply_to=None, user=None
    ):
        thread = 17
        user = user or self.admin
        if action is None:
            if text == "/settings":
                if group.current_panel(thread, "settings") == self.panel:
                    group.panel_messages.pop((thread, "settings"))
                # Command updates are delivered to the Bot independently of displayed cards.
                message = {
                    "message_id": 50,
                    "chat": {
                        "id": group.chat_id,
                        "type": "supergroup",
                        "is_forum": True,
                    },
                    "from": {"id": user},
                    "message_thread_id": thread,
                    "text": text,
                }
            else:
                message = forum.add(group.chat_id, thread, sender=user, text=text)
            if reply_to:
                message["reply_to_message"] = reply_to
            update = {"message": message}
        else:
            panel = group.current_panel(thread, "settings")
            message = forum.messages[group.chat_id, panel]
            data = f"filter:{group.chat_id:x}:{action}"
            if (
                action == "menu"
                and message["reply_markup"]["inline_keyboard"][0][0].get(
                    "callback_data"
                )
                == "menu:main"
            ):
                updates.handle_update(
                    {
                        "callback_query": {
                            "id": "settings",
                            "from": {"id": user},
                            "message": message,
                            "data": "menu:main",
                        }
                    },
                    {group.chat_id: group},
                    self.load,
                    self.api,
                    "TestBot",
                    9,
                )
            self.assertIn(
                data,
                [
                    button.get("callback_data")
                    for row in message["reply_markup"]["inline_keyboard"]
                    for button in row
                ],
            )
            update = {
                "callback_query": {
                    "id": "filter",
                    "from": {"id": user},
                    "message": message,
                    "data": data,
                }
            }
        updates.handle_update(
            update, {group.chat_id: group}, self.load, self.api, "TestBot", 9
        )
        return message

    def test_filter_cards_replace_the_whole_group_and_probe_updates_current_panel(self):
        forum = ForumMessages(self.request)
        self.requests.side_effect = forum
        group = self.group
        self.admins.add((self.chat, 11))
        group.save_generation_settings(
            content_filter_terms=[f"term {number:04}" for number in range(1200)]
        )
        self.forum_update(forum, group, text="/settings")
        self.forum_update(forum, group, action="menu")
        panel = group.current_panel(17, "settings")
        previous = set()
        for _ in range(3):
            self.forum_update(forum, group, action="show")
            cards = set(group.panel_ids(17, "filter_terms"))
            self.assertGreater(len(cards), 1)
            self.assertTrue(previous.isdisjoint(cards))
            self.assertEqual(forum.ids(self.chat, 17), {panel, *cards})
            previous = cards

        old_add = forum.add

        def fail_second_card(*args, **kwargs):
            if forum.next_id > max(cards):
                raise TimeoutError()
            return old_add(*args, **kwargs)

        with patch.object(forum, "add", side_effect=fail_second_card):
            with self.assertLogs(level="WARNING"):
                self.forum_update(forum, group, action="show")
        self.assertEqual(forum.ids(self.chat, 17), {panel, *cards})

        self.write_tagger_workflow()
        self.catalog.update(("WDTagger", "PreviewAny"))
        future = Future()
        self.executor.submit.return_value = future
        self.forum_update(forum, group, action="back")
        self.forum_update(forum, group, action="menu")
        self.forum_update(forum, group, action="image-on")
        busy_message = self.forum_update(forum, group, text=".", user=11)
        self.forum_update(forum, group, text="/settings", user=11)
        current = group.current_panel(17, "settings")
        self.assertEqual(panel, current)
        future.set_result(None)
        group.tick_filter_probe()
        self.assertTrue(group.filter_output_enabled())
        self.assertIn(
            group.tr("filter_probe_ready"), forum.messages[self.chat, current]["text"]
        )
        self.assertEqual(
            forum.ids(self.chat, 17), {current, busy_message["message_id"], *cards}
        )
        refreshed = self.forum_update(
            forum, group, text="refresh after verification", user=11
        )
        self.assertNotEqual(group.current_panel(17, "settings"), current)
        self.assertIn((self.chat, refreshed["message_id"]), forum.deleted)
        self.assertIn((self.chat, busy_message["message_id"]), forum.messages)

    def test_replaced_filter_panel_rejects_old_inputs_and_completed_probe(self):
        forum = ForumMessages(self.request)
        self.requests.side_effect = forum
        group = self.group
        self.admins.add((self.chat, 11))
        self.write_tagger_workflow()
        self.catalog.update(("WDTagger", "PreviewAny"))

        self.forum_update(forum, group, text="/settings")
        self.forum_update(forum, group, action="menu")
        self.forum_update(forum, group, action="edit")
        (old_prompt,) = group.panel_ids(17, "filter_prompts")
        original = forum.messages[self.chat, old_prompt]
        future = Future()
        self.executor.submit.return_value = future
        self.forum_update(forum, group, action="image-on")
        old_panel = group.current_panel(17, "settings")
        del forum.messages[self.chat, old_panel]

        def request(url, fields=None, **kwargs):
            if url.endswith("/editMessageText") and fields["message_id"] == old_panel:
                raise HTTPError(
                    url,
                    400,
                    "missing panel",
                    {},
                    io.BytesIO(
                        b'{"description":"Bad Request: message to edit not found"}'
                    ),
                )
            return forum(url, fields, **kwargs)

        self.requests.side_effect = request
        self.forum_update(forum, group, text="/settings", user=11)
        new_panel = group.current_panel(17, "settings")
        self.assertNotEqual(old_panel, new_panel)
        new_view = forum.messages[self.chat, new_panel].copy()
        future.set_result(None)
        group.tick_filter_probe()
        self.assertEqual(forum.messages[self.chat, new_panel], new_view)
        self.assertFalse(group.filter_output_enabled())
        rejected = self.forum_update(forum, group, text="stale rule", reply_to=original)
        self.assertEqual(group.generation_settings["content_filter_terms"], ["cat"])
        self.assertIn((self.chat, rejected["message_id"]), forum.messages)

        self.forum_update(forum, group, action="menu", user=11)
        self.forum_update(forum, group, action="edit", user=11)
        (fresh_prompt,) = group.panel_ids(17, "filter_prompts")
        self.forum_update(forum, group, action="edit")
        newer_prompt = group.panel_ids(17, "filter_prompts")[-1]
        pending = group.filter_inputs.copy()
        unrelated = self.forum_update(forum, group, text="unmatched", user=11)
        self.assertEqual(group.current_panel(17, "settings"), new_panel)
        self.assertEqual(group.filter_inputs, pending)
        self.forum_update(
            forum,
            group,
            text="new rule",
            reply_to=forum.messages[self.chat, newer_prompt],
        )
        self.forum_update(
            forum,
            group,
            text="older rule",
            reply_to=forum.messages[self.chat, fresh_prompt],
            user=11,
        )
        self.assertEqual(
            self.load().generation_settings["content_filter_terms"], ["new rule"]
        )
        self.assertEqual(group.generation_settings["content_filter_revision"], 1)
        self.executor.submit.assert_called_once()
        self.assertIn((self.chat, rejected["message_id"]), forum.messages)

        fresh_probe = Future()
        self.executor.submit.return_value = fresh_probe
        self.forum_update(forum, group, action="image-on", user=11)
        fresh_probe.set_result(None)
        group.tick_filter_probe()
        self.assertTrue(self.load().filter_output_enabled())
        self.forum_update(
            forum, group, text="refresh after the revision changed", user=11
        )
        self.assertNotEqual(group.current_panel(17, "settings"), new_panel)
        self.assertIn((self.chat, unrelated["message_id"]), forum.messages)

    def test_filter_errors_clear_on_next_input_success_restart_and_back(self):
        forum = ForumMessages(self.request)
        self.requests.side_effect = forum
        group = self.group
        self.admins.add((self.chat, 11))
        self.forum_update(forum, group, text="/settings")
        self.forum_update(forum, group, action="menu")
        self.forum_update(forum, group, action="edit")
        (prompt_id,) = group.panel_ids(17, "filter_prompts")
        prompt = forum.messages[self.chat, prompt_id]
        panel = group.current_panel(17, "settings")
        previous = set()
        for value in (",", "x" * 4100):
            reply = self.forum_update(forum, group, text=value, reply_to=prompt)
            error, reply_id = group.panel_ids(17, f"filter_error:{self.admin}")
            self.assertEqual(reply_id, reply["message_id"])
            self.assertTrue(previous.isdisjoint(forum.ids(self.chat, 17)))
            self.assertEqual(
                forum.ids(self.chat, 17), {panel, prompt_id, error, reply_id}
            )
            self.assertNotIn(
                value if len(value) > 1 else '"text"', group.rooms_file.read_text()
            )
            previous = {error, reply_id}

        self.forum_update(forum, group, text="/settings", user=11)
        current = group.current_panel(17, "settings")
        self.assertEqual(panel, current)
        self.forum_update(forum, group, text="dog", reply_to=prompt)
        self.assertEqual(group.generation_settings["content_filter_terms"], ["dog"])
        self.assertEqual(forum.ids(self.chat, 17), {current})
        self.assertIn(
            group.tr("filter_saved"), forum.messages[self.chat, current]["text"]
        )

        self.forum_update(forum, group, action="edit")
        (prompt_id,) = group.panel_ids(17, "filter_prompts")
        self.forum_update(
            forum, group, text=",", reply_to=forum.messages[self.chat, prompt_id]
        )
        restarted = self.load()
        self.forum_update(forum, restarted, action="back")
        self.assertEqual(forum.ids(self.chat, 17), {current})

        self.forum_update(forum, restarted, action="menu")
        self.forum_update(forum, restarted, action="edit")
        (prompt_id,) = restarted.panel_ids(17, "filter_prompts")
        prompt = forum.messages[self.chat, prompt_id]
        restarted.save_generation_settings(content_filter_revision=20)
        reply = self.forum_update(
            forum, restarted, text="a stale list", reply_to=prompt
        )
        error, reply_id = restarted.panel_ids(17, f"filter_error:{self.admin}")
        self.assertEqual(reply_id, reply["message_id"])
        self.assertIn(
            restarted.tr("filter_input_stale"), forum.messages[self.chat, error]["text"]
        )
        self.assertIn((self.chat, reply_id), forum.messages)
        forum.fail_send = True
        with self.assertLogs(level="WARNING"):
            undelivered = self.forum_update(
                forum, restarted, text="keep this list", reply_to=prompt
            )
        forum.fail_send = False
        self.assertEqual(
            restarted.panel_ids(17, f"filter_error:{self.admin}"),
            (None, undelivered["message_id"]),
        )
        self.assertTrue({(self.chat, error), (self.chat, reply_id)} <= forum.deleted)

        restarted = self.load()
        self.assertIn((self.chat, undelivered["message_id"]), forum.messages)
        stale = self.forum_update(
            forum, restarted, text="after reboot", reply_to=prompt
        )
        self.assertEqual(
            restarted.panel_ids(17, f"filter_error:{self.admin}")[1],
            stale["message_id"],
        )
        self.assertIn((self.chat, undelivered["message_id"]), forum.deleted)
        self.forum_update(forum, restarted, text="/settings")
        current = restarted.current_panel(17, "settings")
        self.forum_update(forum, restarted, action="menu")
        self.assertEqual(forum.ids(self.chat, 17), {current})
        self.assertEqual(restarted.panel_ids(17, f"filter_error:{self.admin}"), ())
        self.assertEqual(restarted.panel_ids(17, "filter_prompts"), ())

        untracked = forum.add(self.chat, 17, text=restarted.tr("filter_input_title"))
        ordinary = self.forum_update(
            forum, restarted, text="keep me", reply_to=untracked
        )
        self.assertEqual(len(restarted.panel_ids(17, f"filter_error:{self.admin}")), 1)
        self.forum_update(forum, restarted, action="back")
        self.assertIn((self.chat, ordinary["message_id"]), forum.messages)

        self.forum_update(forum, restarted, action="menu")
        self.forum_update(forum, restarted, action="edit")
        (prompt_id,) = restarted.panel_ids(17, "filter_prompts")
        prompt = forum.messages[self.chat, prompt_id]
        self.forum_update(forum, restarted, text="x" * 5000, reply_to=prompt)
        first = restarted.panel_ids(17, f"filter_error:{self.admin}")
        self.assertEqual(len(first), 2)

        self.forum_update(forum, restarted, text="/settings", user=11)
        self.forum_update(forum, restarted, action="menu", user=11)
        self.forum_update(forum, restarted, action="edit", user=11)
        other_id = next(
            prompt
            for prompt, pending in restarted.filter_inputs.items()
            if pending.owner == 11
        )
        self.forum_update(
            forum,
            restarted,
            text=",",
            reply_to=forum.messages[self.chat, other_id],
            user=11,
        )
        second = restarted.panel_ids(17, "filter_error:11")
        self.assertEqual(len(second), 2)
        self.assertTrue({*first, *second} <= forum.ids(self.chat, 17))
        self.forum_update(forum, restarted, action="back", user=11)
        self.assertTrue(set(first) <= forum.ids(self.chat, 17))
        self.assertTrue(set(second).isdisjoint(forum.ids(self.chat, 17)))

        self.forum_update(forum, restarted, action="menu", user=11)
        self.forum_update(forum, restarted, action="edit", user=11)
        other_id = restarted.panel_ids(17, "filter_prompts")[-1]
        self.forum_update(
            forum,
            restarted,
            text="changed by B",
            reply_to=forum.messages[self.chat, other_id],
            user=11,
        )
        self.assertTrue(set(first) <= forum.ids(self.chat, 17))
        stale_reply = self.forum_update(
            forum, restarted, text="A's correction", reply_to=prompt
        )
        stale_notice, stale_id = restarted.panel_ids(17, f"filter_error:{self.admin}")
        self.assertEqual(stale_id, stale_reply["message_id"])
        self.assertIn(
            restarted.tr("filter_input_stale"),
            forum.messages[self.chat, stale_notice]["text"],
        )
        self.assertTrue(set(first).isdisjoint(forum.ids(self.chat, 17)))

        reloaded = self.load()
        self.assertEqual(
            reloaded.panel_ids(17, f"filter_error:{self.admin}"),
            (stale_notice, stale_id),
        )
        self.forum_update(forum, reloaded, text="/settings", user=11)
        self.forum_update(forum, reloaded, action="menu", user=11)
        self.assertTrue({stale_notice, stale_id}.isdisjoint(forum.ids(self.chat, 17)))

    def write_tagger_workflow(self):
        self.tagger.write_bytes((ASSETS / "examples/image-to-text.json").read_bytes())

    def click(self, action, *, group=None, chat=None, actor=None, thread=17):
        group = group or self.group
        chat = chat or group.chat_id
        scope = f"{chat:x}:{action}"
        message = {
            "message_id": self.panel,
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "from": {"id": 9},
            "reply_markup": {
                "inline_keyboard": [[{"callback_data": f"filter:{scope}"}]]
            },
        }
        if thread is not None:
            message["message_thread_id"] = thread
        group.handle_callback(
            {
                "id": "filter",
                "from": {"id": actor or self.admin},
                "message": message,
                "data": f"filter:{scope}",
            }
        )

    def shown_cards(self, action="show", **options):
        self.requests.reset_mock()
        self.click(action, **options)
        return [
            call.args[1]
            for call in self.requests.call_args_list
            if call.args[0].endswith("/sendMessage")
        ]

    def copied(self, card):
        self.assertEqual(card["parse_mode"], "HTML")
        text = html.unescape(re.sub(r"</?pre>", "", card["text"]))
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
        return html.unescape(re.search(r"<pre>(.*)</pre>", card["text"], re.S)[1])

    def test_show_terms_requires_admin_and_matching_group(self):
        self.assertEqual(self.shown_cards(actor=99), [])
        self.assertEqual(self.shown_cards(chat=self.other_chat), [])

    def test_long_terms_continue_in_order_and_paste_back(self):
        for terms in (
            [f"term {number:04}" for number in range(1200)],
            [chr(0x20000 + number) * 9 for number in range(600)],
        ):
            with self.subTest(first=terms[0]):
                self.group.save_generation_settings(content_filter_terms=terms)
                cards = self.shown_cards()
                self.assertGreater(len(cards), 1)
                pasted = "\n".join(map(self.copied, cards))
                self.assertEqual(pasted, "\n".join(terms))
                self.assertEqual(content_filter.parse_terms(pasted), terms)
        self.group.save_generation_settings(content_filter_terms=["x" * 9000])
        self.assertEqual("".join(map(self.copied, self.shown_cards())), "x" * 9000)

    def prepare_probe(self):
        future = Future()
        self.executor.submit.return_value = future
        self.click("image-on")
        self.assertIs(self.group.filter_probe.future, future)
        return future

    def test_missing_installing_failed_and_success_keep_output_off_until_inference(
        self,
    ):
        self.click("on")
        self.assertTrue(self.group.generation_settings["content_filter_enabled"])
        self.assertFalse(self.group.filter_output_enabled())
        self.click("image-on")
        self.assertIn(
            self.group.tr("filter_requires_tagger"),
            self.requests.call_args.args[1]["text"],
        )
        self.executor.submit.assert_not_called()

        # Workflow exists during installation, but one necessary node is not registered yet.
        self.write_tagger_workflow()
        self.catalog.add("WDTagger")
        self.click("image-on")
        self.assertIn(
            self.group.tr("filter_tagger_unavailable"),
            self.requests.call_args.args[1]["text"],
        )
        self.executor.submit.assert_not_called()

        self.catalog.add("PreviewAny")
        failed = self.prepare_probe()
        self.assertIn(
            self.group.tr("filter_probe_running"),
            self.requests.call_args.args[1]["text"],
        )
        self.assertFalse(self.load().filter_output_enabled())
        self.click("image-on")
        self.executor.submit.assert_called_once()
        failed.set_exception(comfy_api.ComfyError("generation_failed"))
        self.group.tick_filter_probe()
        self.assertIn(
            self.group.tr("filter_probe_failed"),
            self.requests.call_args.args[1]["text"],
        )
        self.assertFalse(self.load().filter_output_enabled())

        passed = self.prepare_probe()
        self.executor.submit.assert_called_with(comfy_tagger.verify_tagger, 0.35)
        passed.set_result(None)
        self.group.tick_filter_probe()
        self.assertTrue(self.load().filter_output_enabled())
        self.assertFalse(self.load(self.other_chat).filter_output_enabled())
        self.click("off")
        self.assertFalse(self.load().generation_settings["content_filter_enabled"])
        self.assertTrue(self.load().filter_output_enabled())

    def test_prompt_only_blocks_without_tagger_and_output_only_checks_actual_results(
        self,
    ):
        self.click("on")
        allowed = workflow_prompts.build_workflow(
            comfy_models.load_workflow(), "lighthouse"
        )
        denied = workflow_prompts.build_workflow(comfy_models.load_workflow(), "cat")
        self.assertEqual(
            self.group.prepare_render(allowed), self.group.render_and_reply
        )
        with self.assertRaisesRegex(comfy_api.ComfyError, "filter_prompt_blocked"):
            self.group.prepare_render(denied)

        self.write_tagger_workflow()
        self.catalog.update(("WDTagger", "PreviewAny"))
        future = self.prepare_probe()
        future.set_result(None)
        self.group.tick_filter_probe()
        self.click("off")
        restarted = self.load()
        self.assertTrue(restarted.filter_output_enabled())
        job = restarted.prepare_render(denied)
        path = self.root / "first.png"
        Image.new("RGB", (16, 16)).save(path)
        progress = Mock()
        output = next(
            str(node["id"]) for node in denied["nodes"] if node["type"] == "SaveImage"
        )
        for tags in ("cat", comfy_api.ComfyError("generation_failed")):
            with (
                patch.object(
                    bot_jobs,
                    "render",
                    return_value=[
                        (
                            {"filename": path.name, "subfolder": "", "type": "output"},
                            (output, 0, 1),
                        )
                    ],
                ),
                patch.object(bot_jobs, "tag_image", side_effect=[tags]) as tagger,
                patch.object(bot_jobs, "send_photo") as photo,
            ):
                job({"reply_parameters": {"message_id": 72}}, denied, progress)
                tagger.assert_called_once_with("first.png [output]", 0.35, progress)
                photo.assert_not_called()
