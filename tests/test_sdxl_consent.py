"""Exercise image admission through real dispatch with synthetic workflows."""

import hashlib
import io
import json
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image, PngImagePlugin

from app.chat import sdxl_consent, updates
from app.chat.bot import Bot
from app.chat.bot import jobs as bot_jobs
from app.chat.saved_jobs import SavedJobs
from app.comfy import state
from app.messaging import telegram_api
from app.setup.assets import CHECKPOINT
from app.translations import LANGUAGES
from app.workflow.workflow_defaults import fill_models, find_node, get_widget
from tests.fake_telegram import FakeTransport, ForumMessages
from tests.workflows import filled_example


class SdxlConsentTest(unittest.TestCase):
    chat, other_chat = -101, -102
    thread = 15
    alice, bob = 51, 52
    api = "https://telegram.test/bot"
    bot_id = 9

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.template = filled_example(self.root)
        self.host_checkpoint(CHECKPOINT.name)
        self.tag_template = self.root / "tags.json"
        self.store = sdxl_consent.SdxlConsent(self.root / "agreement.json")
        self.jobs = SavedJobs(self.root / "jobs")
        self.renderer = Mock()
        self.renderer.submit.side_effect = lambda *args, **kwargs: Future()
        self.forum = ForumMessages(self.fallback)
        self.uploads, self.answers = [], []
        self.unknown_upload = False
        self.next_query = 0
        stack.enter_context(
            patch.multiple(
                state,
                DATA=self.root,
                WORKFLOW=self.template,
                TAG_WORKFLOW=self.tag_template,
                OUTPUT=self.root,
                ROOMS_FILE=self.root / "rooms.json",
            )
        )
        stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(self.forum))
        )
        self.start = stack.enter_context(patch.object(bot_jobs, "start_comfy"))
        self.groups = {chat: self.group(chat) for chat in (self.chat, self.other_chat)}

    def host_checkpoint(self, name):
        template = json.loads(self.template.read_bytes())
        fill_models(template, checkpoint=name, missing=(CHECKPOINT.name,))
        self.template.write_text(json.dumps(template), encoding="utf-8")

    def group(self, chat):
        idle = SimpleNamespace(pending_render=lambda: 0, jobs=[])
        group = Bot(
            self.api, chat, idle, self.renderer, SimpleQueue(), sdxl_consent=self.store
        )
        group.initialized = True
        group.language = "en"
        group.saved_jobs = self.jobs
        return group

    def fallback(self, url, fields, **options):
        if url.endswith("/getChat"):
            return {"result": {"title": "Fixture group"}}
        if url.endswith("/sendDocument"):
            kind, filename, content = options["file"]
            self.assertEqual((kind, filename), ("document", "LICENSE.md"))
            self.assertEqual(len(content), 14109)
            self.assertEqual(
                hashlib.sha256(content).hexdigest(),
                "19b6998b569b53ac1fc2158a8a3202c8699a9a4605b47075715d9c96be7fb6d0",
            )
            notice = self.forum.add(
                fields["chat_id"],
                fields["message_thread_id"],
                date=1,
                document={
                    "file_name": filename,
                    "file_size": len(content),
                    "file_unique_id": "fixture-license",
                },
                reply_to_message=self.forum.messages[
                    (fields["chat_id"], fields["reply_parameters"]["message_id"])
                ],
                **{
                    name: fields[name]
                    for name in ("caption", "reply_markup", "reply_parameters")
                },
            )
            self.uploads.append(notice)
            if self.unknown_upload:
                raise TimeoutError
            return {"result": notice.copy()}
        if url.endswith("/answerCallbackQuery"):
            self.answers.append(fields.get("text"))
            return {"result": True}
        self.fail(f"Unexpected request to {url}")

    def dispatch(self, **update):
        updates.handle_update(
            update, self.groups, self.group, self.api, "TestBot", self.bot_id
        )

    def prompt(self, user=alice, chat=chat, **fields):
        message = self.forum.add(
            chat, self.thread, sender=user, text="synthetic fixture", **fields
        )
        self.dispatch(message=message)
        return message

    def press(self, message, user=alice, *, data=None, bot=False):
        self.next_query += 1
        if data is None:
            data = message["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.dispatch(
            callback_query={
                "id": str(self.next_query),
                "message": message,
                "from": {"id": user, "is_bot": bot},
                "data": data,
            }
        )

    def test_notice_identity_persistence_and_restart(self):
        for language in LANGUAGES:
            self.groups[self.chat].language = language
            original = self.prompt()
            notice = self.uploads[-1]
            self.assertEqual(
                notice["caption"], self.groups[self.chat].tr("sdxl_agreement")
            )
            self.assertEqual(notice["message_thread_id"], self.thread)
            self.assertEqual(notice["chat"], original["chat"])
            self.assertEqual(
                notice["reply_parameters"]["message_id"], original["message_id"]
            )
            self.assertEqual(original["from"]["id"], self.alice)
            self.dispatch(message=original)
            self.assertIs(self.uploads[-1], notice)
        self.assertEqual(len(self.uploads), len(LANGUAGES))
        denied = (
            ({**notice, "message_id": notice["message_id"] + 1}, self.alice),
            ({**notice, "message_thread_id": self.thread + 1}, self.alice),
            ({**notice, "chat": {**notice["chat"], "id": self.other_chat}}, self.alice),
            ({**notice, "forward_origin": {"type": "user"}}, self.alice),
            ({**notice, "from": {"id": self.bob, "is_bot": True}}, self.alice),
            ({**notice, "date": 0}, self.alice),
            ({**notice, "document": None}, self.alice),
            (
                {
                    **notice,
                    "document": {**notice["document"], "file_unique_id": "different"},
                },
                self.alice,
            ),
            ({**notice, "reply_to_message": None}, self.alice),
            (
                {
                    **notice,
                    "reply_to_message": {
                        **original,
                        "message_id": original["message_id"] + 1,
                    },
                },
                self.alice,
            ),
            (notice, self.bob),
        )
        for message, user in denied:
            self.press(message, user)
        self.press(notice, bot=True)
        self.assertFalse(self.store.path.exists())
        self.assertEqual(self.forum.deleted, set())
        self.renderer.submit.assert_not_called()
        self.assertEqual(list(self.jobs.read()), [])
        self.start.assert_not_called()

        with patch.object(sdxl_consent, "write_json", side_effect=PermissionError):
            self.press(notice)
        self.assertEqual(
            self.answers[-1], self.groups[self.chat].tr("sdxl_agreement_retry")
        )
        self.assertEqual(self.forum.deleted, set())
        self.press(notice)
        self.press(notice)
        self.assertEqual(
            json.loads(self.store.path.read_bytes()),
            {sdxl_consent.TERMS_DIGEST: [self.alice]},
        )
        self.assertEqual(self.forum.deleted, {(self.chat, notice["message_id"])})
        self.assertIn((self.chat, original["message_id"]), self.forum.messages)
        self.renderer.submit.assert_not_called()

        self.store = sdxl_consent.SdxlConsent(self.store.path)
        self.groups = {chat: self.group(chat) for chat in self.groups}
        self.press(self.uploads[0])
        self.assertEqual(
            self.answers[-1], self.groups[self.chat].tr("sdxl_notice_stale")
        )
        self.prompt(chat=self.other_chat)
        self.prompt(user=self.bob, chat=self.other_chat)
        self.prompt(sender_chat={"id": self.chat})
        self.assertEqual(self.renderer.submit.call_count, 1)
        self.assertEqual(len(list(self.jobs.read())), 1)
        self.assertEqual(len(self.uploads), len(LANGUAGES) + 1)

    def test_saved_agreement_retries_cleanup_only_for_the_same_requester_and_notice(
        self,
    ):
        calls = []
        persisted = []
        send = sdxl_consent.request
        for index, outcome in enumerate(("deleted", "already_absent", "exhausted")):
            with self.subTest(outcome=outcome):
                owner = self.alice + 10 + index
                persisted.append(owner)
                original = self.prompt(owner)
                notice = self.uploads[-1]
                target = (self.chat, notice["message_id"])
                calls.clear()

                def request(api, method, fields, **kwargs):
                    if method == "deleteMessage":
                        calls.append((fields["chat_id"], fields["message_id"]))
                        self.assertEqual(
                            json.loads(self.store.path.read_bytes()),
                            {sdxl_consent.TERMS_DIGEST: persisted},
                        )
                        if len(calls) == 1 or outcome == "exhausted":
                            raise TimeoutError
                        if outcome == "already_absent":
                            raise HTTPError(
                                api,
                                400,
                                "",
                                {},
                                io.BytesIO(
                                    b'{"description":"Bad Request: message to delete not found"}'
                                ),
                            )
                    return send(api, method, fields, **kwargs)

                with (
                    patch.object(sdxl_consent, "request", side_effect=request),
                    patch.object(
                        sdxl_consent, "write_json", wraps=sdxl_consent.write_json
                    ) as save,
                ):
                    self.press(notice, owner)
                    self.assertIn(target, self.forum.messages)
                    self.assertEqual(calls, [target])
                    self.press(notice, self.bob)
                    self.press(
                        {**notice, "message_id": notice["message_id"] + 1}, owner
                    )
                    self.press({**notice, "message_thread_id": self.thread + 1}, owner)
                    self.press({**notice, "forward_origin": {"type": "user"}}, owner)
                    self.assertEqual(calls, [target])
                    if outcome == "already_absent":
                        del self.forum.messages[target]
                    for _ in range(sdxl_consent.MAX_DELETE_ATTEMPTS + 1):
                        self.press(notice, owner)
                    save.assert_called_once()

                attempts = (
                    sdxl_consent.MAX_DELETE_ATTEMPTS if outcome == "exhausted" else 2
                )
                self.assertEqual(calls, [target] * attempts)
                self.assertEqual(target in self.forum.messages, outcome == "exhausted")
                self.assertEqual(
                    self.answers[-1], self.groups[self.chat].tr("sdxl_notice_stale")
                )
                self.assertIn((self.chat, original["message_id"]), self.forum.messages)
        self.assertEqual(len(self.uploads), 3)
        self.renderer.submit.assert_not_called()
        self.assertEqual(list(self.jobs.read()), [])

    def test_unknown_upload_requires_original_document_and_never_submits(self):
        image = self.image_buttons()
        self.unknown_upload = True
        self.press(image)
        self.assertEqual(len(self.uploads), 1)
        notice = self.uploads[-1]
        for changes in (
            {"date": None},
            {"date": 0},
            {"message_thread_id": self.thread + 1},
            {"chat": {**notice["chat"], "id": self.other_chat}},
            {"reply_to_message": None},
            {"reply_to_message": {**image, "message_id": image["message_id"] + 1}},
            {
                "reply_to_message": {
                    **image,
                    "chat": {**image["chat"], "id": self.other_chat},
                }
            },
            {"reply_to_message": {**image, "message_thread_id": self.thread + 1}},
            {"document": None},
            {"document": {**notice["document"], "file_size": 1}},
            {"document": {**notice["document"], "file_name": "copy.md"}},
            {"from": {"id": self.bob, "is_bot": True}},
            {"sender_chat": notice["chat"]},
            {"forward_origin": {"type": "user"}},
            {"via_bot": notice["from"]},
        ):
            with self.subTest(changes=changes):
                self.press({**notice, **changes})
                self.assertFalse(self.store.path.exists())
        data = notice["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.press(
            {
                **notice,
                "reply_markup": {
                    "inline_keyboard": [[telegram_api.button("Fake", data + "0")]]
                },
            }
        )
        self.press(notice, user=self.bob)
        self.assertFalse(self.store.path.exists())
        self.assertEqual(self.forum.deleted, set())
        with patch.object(sdxl_consent, "write_json", side_effect=PermissionError):
            self.press(notice)
        self.assertFalse(self.store.path.exists())
        self.press(image)
        self.assertEqual(len(self.uploads), 1)
        self.press({**notice, "message_id": notice["message_id"] + 1})
        self.press({**notice, "document": None})
        self.press(
            {
                **notice,
                "document": {**notice["document"], "file_unique_id": "different"},
            }
        )
        self.press({**notice, "reply_to_message": None})
        self.assertFalse(self.store.path.exists())
        self.press(notice)
        self.press(notice)
        self.assertEqual(self.forum.deleted, {(self.chat, notice["message_id"])})
        self.assertIn((self.chat, image["message_id"]), self.forum.messages)
        self.renderer.submit.assert_not_called()
        self.press(image)
        self.renderer.submit.assert_called_once()
        self.assertEqual(len(self.uploads), 1)

    def test_an_unknown_undelivered_notice_allows_one_explicit_retry(self):
        image = self.image_buttons()
        with patch.object(sdxl_consent, "upload", side_effect=TimeoutError) as upload:
            self.press(image)
        upload.assert_called_once()
        self.assertEqual(self.uploads, [])
        self.press(image)
        self.press(image)
        self.assertEqual(len(self.uploads), 1)
        self.assertFalse(self.store.path.exists())
        self.renderer.submit.assert_not_called()
        self.press(self.uploads[0])
        self.assertTrue(self.store.path.exists())
        self.assertNotIn(
            (self.chat, self.uploads[0]["message_id"]), self.forum.messages
        )
        self.assertIn((self.chat, image["message_id"]), self.forum.messages)

    def test_retry_after_unknown_delivery_has_only_one_valid_notice(self):
        image = self.image_buttons()
        self.unknown_upload = True
        self.press(image)
        first = self.uploads[-1]
        self.press(image)
        self.press(image)
        self.assertEqual(len(self.uploads), 2)
        second = self.uploads[-1]
        self.press(first)
        self.press(second, user=self.bob)
        self.assertFalse(self.store.path.exists())
        self.assertEqual(self.forum.deleted, set())
        self.press(second)
        self.assertEqual(self.forum.deleted, {(self.chat, second["message_id"])})
        self.assertIn((self.chat, image["message_id"]), self.forum.messages)
        self.renderer.submit.assert_not_called()

    def test_definitely_unsent_replacement_keeps_first_unknown_notice_valid(self):
        image = self.image_buttons()
        self.unknown_upload = True
        self.press(image)
        first = self.uploads[-1]
        with patch.object(
            sdxl_consent, "upload", side_effect=sdxl_consent.RequestNotSent
        ) as upload:
            self.press(image)
            self.press(image)
        upload.assert_called_once()
        self.press(first)
        self.assertEqual(self.forum.deleted, {(self.chat, first["message_id"])})
        self.assertIn((self.chat, image["message_id"]), self.forum.messages)
        self.renderer.submit.assert_not_called()

    def test_corrupt_store_fails_closed(self):
        self.store.path.write_text("broken", encoding="utf-8")
        self.prompt()
        self.press(self.uploads[-1])
        self.assertEqual(
            self.answers[-1], self.groups[self.chat].tr("sdxl_agreement_retry")
        )
        self.renderer.submit.assert_not_called()
        self.assertEqual(self.store.path.read_text(encoding="utf-8"), "broken")

    def image_buttons(self, *, with_canvas=True):
        path = self.root / "sample.png"
        fixture = Path(__file__).with_name("fixtures") / "stock-sdxl.png"
        # The fixture contains a synthetic PNG with a public CLI preview of the stock graph.
        with Image.open(fixture) as stock:
            metadata = PngImagePlugin.PngInfo()
            metadata.add_text("prompt", stock.info["prompt"])
            if with_canvas:
                metadata.add_text("workflow", stock.info["workflow"])
            stock.save(path, pnginfo=metadata)
        lookup = patch.object(Bot, "image_file", return_value=path)
        lookup.start()
        self.addCleanup(lookup.stop)
        return self.forum.add(
            self.chat,
            self.thread,
            photo=[{"file_id": "fixture"}],
            reply_markup={
                "inline_keyboard": [
                    [
                        telegram_api.button(action, f"{action}:sample.png")
                        for action in ("again", "again4", "hires")
                    ]
                ]
            },
        )

    def test_stock_image_actions_block_once_and_retry_after_agreement(self):
        image = self.image_buttons()
        for action in ("again4", "again", "hires"):
            self.press(image, data=f"{action}:sample.png")
        self.renderer.submit.assert_not_called()
        self.assertEqual(list(self.jobs.read()), [])
        [notice] = self.uploads
        self.press(notice)
        self.renderer.submit.assert_not_called()
        self.assertEqual(self.forum.deleted, {(self.chat, notice["message_id"])})
        self.assertIn((self.chat, image["message_id"]), self.forum.messages)
        self.press(image, data="again4:sample.png")
        self.assertEqual(self.renderer.submit.call_count, 4)
        self.press(image, data="again:sample.png")
        self.press(image, data="hires:sample.png")
        self.assertEqual(self.renderer.submit.call_count, 6)
        self.assertEqual(len(self.uploads), 1)
        self.start.assert_not_called()

    def test_api_only_png_keeps_original_behavior(self):
        image = self.image_buttons(with_canvas=False)
        self.press(image, data="again4:sample.png")
        self.assertEqual(self.renderer.submit.call_count, 4)
        self.assertEqual(self.uploads, [])

    def test_shipped_workflow_with_other_checkpoint_needs_no_agreement(self):
        self.groups[self.chat].generation_settings["ckpt_name"] = "other.safetensors"
        self.prompt()
        self.renderer.submit.assert_called_once()
        queued = self.renderer.submit.call_args.args[2]
        self.assertEqual(
            get_widget(find_node(queued, "CheckpointLoaderSimple"), "ckpt_name"),
            "other.safetensors",
        )
        self.assertEqual(self.uploads, [])

    def test_custom_template_uses_original_behavior_even_with_builtin_checkpoint(self):
        workflow = json.loads(self.template.read_bytes())
        find_node(workflow, "VAEDecode")["type"] = "CustomDecode"
        self.template.write_text(json.dumps(workflow), encoding="utf-8")
        self.prompt()
        self.renderer.submit.assert_called_once()
        self.assertEqual(self.uploads, [])
