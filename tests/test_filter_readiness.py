import html
import re
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

from PIL import Image

from tests.fake_telegram import FakeTransport
from tests.patches import patch_comfy_requests, patch_users
from app import main as bot
from app.chat import panels
from app.comfy import api as comfy_api
from app.comfy import idle as comfy_idle
from app.comfy import jobs as comfy_jobs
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
        stack.enter_context(patch_users((bot, comfy_jobs, comfy_tagger), "start_comfy"))
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.tagger = self.root / "tagger.json"
        self.catalog = set()
        self.admins = {(self.chat, self.admin), (self.other_chat, self.admin)}
        self.idle = comfy_idle.IdleTimer(5)
        self.executor = Mock()
        stack.enter_context(
            patch.multiple(
                state,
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
            group.rooms = {panels.SETTINGS: {"thread": 17}}
            group.save_generation_settings(content_filter_terms=["cat"])

    def load(self, chat=-101):
        return bot.Bot(self.api, chat, self.idle, self.executor, SimpleQueue())

    def request(self, url, fields=None, **kwargs):
        if "/object_info/" in url:
            node = url.rsplit("/", 1)[-1]
            return {node: {"name": node}} if node in self.catalog else {}
        if url.endswith("/getChatMember"):
            authorized = (fields["chat_id"], fields["user_id"]) in self.admins
            return {"result": {"status": "administrator" if authorized else "member"}}
        return {"result": {"message_id": self.panel}}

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
                    bot,
                    "render",
                    return_value=[
                        (
                            {"filename": path.name, "subfolder": "", "type": "output"},
                            (output, 0, 1),
                        )
                    ],
                ),
                patch.object(bot, "tag_image", side_effect=[tags]) as tagger,
                patch.object(bot, "send_photo") as photo,
            ):
                job({"reply_parameters": {"message_id": 72}}, denied, progress)
                tagger.assert_called_once_with("first.png [output]", 0.35, progress)
                photo.assert_not_called()
