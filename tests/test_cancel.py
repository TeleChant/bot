import io
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image

from tests.fake_telegram import FakeTransport
from tests.patches import patch_comfy_requests, patch_users
from tests.workflows import filled_example
from app.chat import panels, updates
from app.chat import photos as chat_photos
from app.chat import progress as chat_progress
from app.chat.bot import Bot
from app.chat.bot import jobs as bot_jobs
from app.chat.bot import messages as bot_messages
from app.comfy import idle as comfy_idle
from app.comfy import jobs as comfy_jobs
from app.comfy import state
from app.comfy import tagger as comfy_tagger
from app.messaging import telegram_api
from app.messaging.limits import TELEGRAM_TEXT_LIMIT
from app.workflow import canvas as workflow_canvas
from app.workflow import workflow_defaults

API = "https://telegram.test/api"
GROUP, OTHER, TOPIC = -101, -102, 33
ALICE, BOB, ADMIN = 7, 8, 9


class CancelTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(
            patch.multiple(
                state,
                DATA=root,
                OUTPUT=root,
                INPUT=root,
                ROOMS_FILE=root / "rooms.json",
                WORKFLOW=filled_example(root),
                TAG_WORKFLOW=root / "no-tagger.json",
            )
        )
        stack.enter_context(
            patch_users((bot_jobs, comfy_tagger), "start_comfy", Mock())
        )
        self.root = root
        self.admins, self.calls = {(GROUP, ADMIN), (OTHER, BOB)}, []
        self.next_id = 100
        requests = stack.enter_context(patch_comfy_requests(side_effect=self.request))
        stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(requests))
        )
        self.groups, self.pending = {}, []
        for chat in (GROUP, OTHER):
            renderer = Mock()
            renderer.submit.side_effect = self.enqueue
            group = Bot(API, chat, comfy_idle.IdleTimer(5), renderer, SimpleQueue())
            group.initialized = True
            group.rooms = {panels.SETTINGS: {"thread": 17}}
            self.groups[chat] = group

    def enqueue(self, work, *args):
        future = Future()
        self.pending.append((future, work, args))
        return future

    def run_job(self, index=0):
        future, work, args = self.pending[index]
        if future.set_running_or_notify_cancel():
            future.set_result(work(*args))

    def request(self, url, fields=None, **kwargs):
        method = url.rpartition("/")[2]
        if method == "getChatMember":
            admin = (fields["chat_id"], fields["user_id"]) in self.admins
            return {"result": {"status": "administrator" if admin else "member"}}
        if method == "getChat":
            return {"result": {"title": "Studio"}}
        if method == "job":
            return {"job": self.history}
        if method == "sendMessage" and fields.get("disable_notification"):
            self.assertEqual(kwargs["timeout"], 30)
        self.calls.append((method, fields))
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def submit(self, *, chat=GROUP, **sender):
        """Send a prompt and return its future and progress."""
        updates.handle_update(
            {
                "message": {
                    "message_id": 5,
                    "message_thread_id": TOPIC,
                    "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                    "text": "a cat",
                    **sender,
                }
            },
            self.groups,
            None,
            API,
            "TestBot",
            42,
        )
        return self.groups[chat].running[max(self.groups[chat].running)]

    def press(self, progress, user, *, chat=GROUP):
        """Press Cancel and return the text shown to that person."""
        start = len(self.calls)
        updates.handle_update(
            {
                "callback_query": {
                    "id": "tap",
                    "from": {"id": user},
                    "data": "cancel:",
                    "message": {
                        "message_id": progress.message_id,
                        "message_thread_id": TOPIC,
                        "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                        "reply_markup": progress.keyboard(),
                    },
                }
            },
            self.groups,
            None,
            API,
            "TestBot",
            42,
        )
        answers = [
            fields for name, fields in self.calls[start:] if name.startswith("answer")
        ]
        self.assertEqual(len(answers), 1)
        return answers[0].get("text")

    def test_only_the_submitter_and_current_group_admins_can_cancel(self):
        denied = self.groups[GROUP].tr("cancel_denied")
        for user, allowed in ((ALICE, True), (ADMIN, True), (BOB, False)):
            for running in (False, True):
                with self.subTest(user=user, running=running):
                    future, progress = self.submit(**{"from": {"id": ALICE}})
                    if running:
                        future.set_running_or_notify_cancel()
                    start = len(self.calls)
                    self.assertEqual(
                        self.press(progress, user), None if allowed else denied
                    )
                    self.assertEqual(
                        progress.cancelled if running else future.cancelled(), allowed
                    )
                    edits = [
                        fields["text"]
                        for name, fields in self.calls[start:]
                        if name == "editMessageText"
                    ]
                    self.assertEqual(bool(edits), allowed and not running)
                    if edits:
                        self.assertIn(self.groups[GROUP].tr("cancelled"), edits[-1])
        future, progress = self.submit(**{"from": {"id": ALICE}})
        self.admins.remove((GROUP, ADMIN))
        self.assertEqual(self.press(progress, ADMIN), denied)
        self.admins.add((GROUP, ADMIN))
        self.assertIsNone(self.press(progress, ADMIN))
        self.assertTrue(future.cancelled())

    def test_job_list_paginates_localized_status_and_keeps_fallback_ids(self):
        group = self.groups[GROUP]
        job, progress = self.submit(**{"from": {"id": ALICE}})
        job.set_running_or_notify_cancel()
        self.assertRegex(progress.job_id, r"^[0-9a-f]{32}$")
        for index in range(1, 121):
            group.running[-index] = Future(), SimpleNamespace(
                thread_id=TOPIC,
                job_id=f"{index:032x}",
                cancelled=False,
                cancel_wanted=False,
                needs_recovery=index == 1,
                observing=False,
            )
        group.running[-121] = Future(), SimpleNamespace(
            thread_id=TOPIC + 1,
            job_id="other-topic",
            cancelled=False,
            cancel_wanted=False,
            needs_recovery=False,
            observing=False,
        )
        message = {
            "message_id": 5,
            "message_thread_id": TOPIC,
            "chat": {"id": GROUP, "type": "supergroup", "is_forum": True},
            "text": "/jobs",
            "from": {"id": BOB},
        }
        for language in ("en", "ja", "zh-Hans", "zh-Hant"):
            group.language = language
            start = len(self.calls)
            updates.handle_update(
                {"message": message}, self.groups, None, API, "TestBot", 42
            )
            pages = [(method, fields) for method, fields in self.calls[start:]]
            self.assertGreater(len(pages), 1)
            lines = []
            for method, fields in pages:
                self.assertEqual(method, "sendMessage")
                self.assertEqual(
                    (fields["chat_id"], fields["message_thread_id"]), (GROUP, TOPIC)
                )
                self.assertLessEqual(len(fields["text"]), TELEGRAM_TEXT_LIMIT)
                lines.extend(fields["text"].splitlines())
            self.assertEqual(len(lines), 121)
            self.assertIn(
                f"{progress.job_id} · {group.tr('job_status_running')}", lines
            )
            self.assertIn(f"{1:032x} · {group.tr('job_status_recovery')}", lines)
            self.assertIn(f"{120:032x} · {group.tr('job_status_pending')}", lines)

    def test_running_cancellation_interrupts_only_its_render_and_reports_it(self):
        _, progress = self.submit(**{"from": {"id": ALICE}})
        process = Mock()

        def run(workflow, progress):
            progress.prompt_id, progress.process = "job", process
            self.assertIsNone(self.press(progress, ALICE))
            progress.check()
            self.fail("The cancelled render kept running")

        def cancel_job(_prompt_id):
            progress.prompt_id = progress.process = None

        with (
            patch.object(comfy_jobs, "run_workflow", side_effect=run),
            patch.object(
                chat_photos, "upload", side_effect=AssertionError("unexpected upload")
            ),
            patch.object(chat_progress, "cancel_job", side_effect=cancel_job) as cancel,
        ):
            self.run_job()
        cancel.assert_called_once_with("job")
        process.terminate.assert_called_once()
        method, fields = self.calls[-1]
        self.assertEqual(method, "editMessageText")
        self.assertEqual(fields["text"], self.groups[GROUP].tr("cancelled"))

    def render_image(self, *, different_local_image=False):
        image = {"filename": "cat.png", "subfolder": "", "type": "output"}
        self.history = {
            "status": {"status_str": "success"},
            "outputs": {"12": {"images": [image, image]}},
        }
        picture = io.BytesIO()
        Image.new("RGB", (8, 8), "blue").save(picture, "PNG")
        content = picture.getvalue()
        if different_local_image:
            old = io.BytesIO()
            Image.new("RGB", (8, 8), "red").save(old, "PNG")
            content = content.ljust(max(len(content), old.tell()), b"\0")
            (self.root / "cat.png").write_bytes(
                old.getvalue().ljust(len(content), b"\0")
            )

        def view(request, **kwargs):
            self.assertIn("/view?filename=cat.png", request)
            response = io.BytesIO(content)
            response.headers = {}
            return response

        return patch.object(comfy_jobs, "urlopen", side_effect=view)

    def test_late_cancel_stops_additional_uploads_in_the_job_topic(self):
        group = self.groups[GROUP]
        _, progress = self.submit(**{"from": {"id": ALICE}})
        self.submit(**{"from": {"id": BOB}})
        messages = [
            fields["text"] for action, fields in self.calls if action == "sendMessage"
        ]
        self.assertEqual(messages, [group.tr("received"), group.tr("waiting", count=1)])
        sent = []

        def run(workflow, progress):
            prompt = workflow_canvas.prompt_node(workflow, "positive")
            self.assertIn("a cat", workflow_defaults.get_widget(prompt, "text"))
            return {"prompt_id": "job"}

        def upload(api, method, fields, kind, name, data):
            self.assertEqual((method, kind), ("sendPhoto", "photo"))
            with Image.open(io.BytesIO(data)) as photo:
                red, _, blue = photo.getpixel((0, 0))
                self.assertGreater(blue, red)
            sent.append(fields())
            if len(sent) == 1:
                self.assertIsNone(self.press(progress, ALICE))
            return {"result": {"message_id": 500 + len(sent)}}

        with (
            self.render_image(different_local_image=True),
            patch.object(comfy_jobs, "run_workflow", side_effect=run),
            patch.object(chat_photos, "upload", side_effect=upload),
        ):
            preview = {"filename": "cat.png", "subfolder": "", "type": "temp"}
            self.history["outputs"]["preview"] = {"images": [preview]}
            self.run_job()
        self.assertEqual(
            [
                (
                    photo["chat_id"],
                    photo["message_thread_id"],
                    photo["reply_parameters"],
                )
                for photo in sent
            ],
            [(GROUP, TOPIC, {"message_id": 5})],
        )
        for photo in sent:
            actions = {
                button["callback_data"].split(":")[0]
                for row in photo["reply_markup"]["inline_keyboard"]
                for button in row
            }
            self.assertEqual(actions, {"cover"})
        self.assertTrue(
            any(
                action == "editMessageText" and fields["text"] == group.tr("uploading")
                for action, fields in self.calls
            )
        )

    def test_generation_retrieval_and_upload_failures_explain_the_problem(self):
        group = self.groups[GROUP]
        for failure, notice in (
            ("empty", "generation_failed"),
            ("invalid image", "image_retrieve_failed"),
            ("upload rejected", "telegram_failed"),
            ("some uploads rejected", "telegram_partial"),
        ):
            with self.subTest(failure=failure), self.render_image():
                self.submit(**{"from": {"id": ALICE}})
                rejected = HTTPError(API, 400, "", {}, None)
                uploads = [rejected]
                if failure == "some uploads rejected":
                    uploads.insert(0, {"result": {"message_id": 501}})
                else:
                    self.history["outputs"]["12"]["images"].pop()
                if failure == "empty":
                    self.history["outputs"] = {}
                with (
                    patch.object(
                        comfy_jobs, "run_workflow", return_value={"prompt_id": "job"}
                    ),
                    patch.object(chat_photos, "upload", side_effect=uploads) as upload,
                ):
                    if failure == "invalid image":
                        bad_image = io.BytesIO(b"invalid")
                        bad_image.headers = {}
                        with patch.object(
                            comfy_jobs, "urlopen", return_value=bad_image
                        ):
                            self.run_job(-1)
                    else:
                        self.run_job(-1)
                self.assertEqual(
                    upload.call_count, len(uploads) if "rejected" in failure else 0
                )
                edits = [
                    fields["text"]
                    for action, fields in self.calls
                    if action == "editMessageText"
                ]
                details = (
                    {"sent": 1, "total": 2} if notice == "telegram_partial" else {}
                )
                self.assertIn(group.tr(notice, **details), edits[-1])

    def test_unknown_submitters_leave_cancelling_to_admins(self):
        for sender in (
            {},
            {"from": {"id": ALICE, "is_bot": True}, "sender_chat": {"id": GROUP}},
            {"from": {"id": ALICE}, "sender_chat": {"id": -500}},
            {"from": {"id": ALICE, "is_bot": True}},
        ):
            with self.subTest(sender=sender):
                future, progress = self.submit(**sender)
                self.assertIsNotNone(self.press(progress, ALICE))
                self.assertFalse(future.cancelled())
                self.assertIsNone(self.press(progress, ADMIN))
                self.assertTrue(future.cancelled())

    def test_image_tagging_jobs_belong_to_the_person_who_sent_the_image(self):
        group = self.groups[GROUP]
        with (
            patch.object(bot_messages, "tag_workflow_configured", return_value=True),
            patch.object(group, "tagging_threshold", return_value=0.35),
        ):
            future, progress = self.submit(
                text="", photo=[{"file_id": "a"}], **{"from": {"id": ALICE}}
            )
        self.assertIsNotNone(self.press(progress, BOB))
        self.assertIsNone(self.press(progress, ALICE))
        self.assertTrue(future.cancelled())

    def test_a_photo_gets_a_copyable_tag_reply(self):
        self.history = {
            "status": {"status_str": "success", "completed": True},
            "outputs": {"3": {"text": ["cat, blue & white"]}},
        }

        def run(workflow, progress):
            name = workflow["1"]["inputs"]["image"]
            self.assertEqual((self.root / name).read_bytes(), b"downloaded photo")
            return {"prompt_id": "job"}

        with (
            patch.object(bot_messages, "tag_workflow_configured", return_value=True),
            patch.object(self.groups[GROUP], "tagging_threshold", return_value=0.35),
            patch.object(bot_jobs, "download", return_value=b"downloaded photo"),
            patch.object(comfy_tagger, "run_workflow", side_effect=run),
        ):
            self.submit(
                text="", photo=[{"file_id": "image"}], **{"from": {"id": ALICE}}
            )
            self.run_job()
        method, reply = self.calls[-2]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(reply["message_thread_id"], TOPIC)
        self.assertEqual(reply["reply_parameters"], {"message_id": 5})
        self.assertIn("<code>cat, blue &amp; white</code>", reply["text"])
        self.assertEqual(list(self.root.glob("telegram-*.png")), [])


if __name__ == "__main__":
    unittest.main()
