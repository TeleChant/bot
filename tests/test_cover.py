import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch
from urllib.error import HTTPError

from PIL import Image

import bot
import telegram_api

API = "https://telegram.test/api"
GROUP, OTHER, TOPIC = -101, -102, 33
ALICE, BOB, ADMIN = 7, 8, 9


class CoverTest(unittest.TestCase):
    """Runs real jobs on worker threads against a small Telegram model."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        workflow = Path(bot.__file__).with_name("examples") / "text-to-image-hires.json"
        self.paths = []
        for number in range(3):
            path = self.root / f"{number}.png"
            Image.new("RGB", (8, 8)).save(path)
            self.paths.append((path, None))
        self.count, self.rendering, self.render_gate = 1, *self.gate()
        self.sending, self.send_gate = self.gate()
        for name, value in {
            "ROOMS_FILE": self.root / "rooms.json",
            "WORKFLOW": workflow,
            "TAG_WORKFLOW": None,
            "OUTPUT": self.root,
            "render": self.render,
            "upload": self.upload,
            "comfy_queue": lambda: False,
        }.items():
            stack.enter_context(patch.object(bot, name, value))
        requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(patch.object(telegram_api, "_request_json", requests))
        self.naps = []
        stack.enter_context(patch.object(bot.time, "sleep", self.naps.append))
        self.lock = threading.Lock()
        self.messages, self.next_id, self.edits, self.answers = {}, 100, [], []
        self.failures, self.on_send = [], None
        self.idle = bot.IdleTimer(5)
        self.renderer = stack.enter_context(ThreadPoolExecutor(1))
        self.groups = {chat: self.open_group(chat) for chat in (GROUP, OTHER)}
        self.addCleanup(self.render_gate.set)
        self.addCleanup(self.send_gate.set)

    @staticmethod
    def gate():
        """An event that reports arrival, and one that is open unless cleared."""
        opened = threading.Event()
        opened.set()
        return threading.Event(), opened

    def open_group(self, chat):
        group = bot.Bot(API, chat, self.idle, self.renderer, SimpleQueue())
        group.initialized = True
        group.rooms = {bot.SETTINGS: {"thread": 17}}
        return group

    def render(self, workflow, progress):
        self.rendering.set()
        self.assertTrue(self.render_gate.wait(5))
        progress.check()
        return self.paths[: self.count]

    def store(self, fields, **extra):
        with self.lock:
            self.next_id += 1
            message = {
                "message_id": self.next_id,
                "chat": {
                    "id": fields["chat_id"],
                    "type": "supergroup",
                    "is_forum": True,
                },
                "message_thread_id": TOPIC,
                "from": {"id": 42, "is_bot": True},
                "reply_markup": fields.get("reply_markup"),
                **extra,
            }
            self.messages[self.next_id] = message
            return dict(message)

    def upload(self, api, method, fields, kind, name, data):
        self.assertEqual(method, "sendPhoto")
        self.sending.set()
        self.assertTrue(self.send_gate.wait(5))
        photo = [{"file_id": "small"}, {"file_id": f"file-{self.next_id}"}]
        cover = {"has_media_spoiler": True} if fields.get("has_spoiler") else {}
        message = self.store(fields, photo=photo, **cover)
        if self.on_send:
            self.on_send(message)
        return {"ok": True, "result": message}

    def request(self, url, fields=None, **kwargs):
        method = url.rpartition("/")[2]
        if method == "getChatMember":
            admin = fields["user_id"] == ADMIN
            return {"result": {"status": "administrator" if admin else "member"}}
        if method == "answerCallbackQuery":
            self.answers.append(fields.get("text"))
            return {"result": True}
        if method == "sendMessage":
            return {"result": self.store(fields, text=fields["text"])}
        with self.lock:
            message = self.messages.get(fields["message_id"])
            if method == "editMessageMedia":
                self.edits.append(fields)
                if self.failures and (failure := self.failures.pop(0)):
                    raise self.error(url, *failure)
            if message is None:
                raise self.error(url, 400, "Bad Request: message to edit not found")
            if method == "deleteMessage":
                del self.messages[fields["message_id"]]
                return {"result": True}
            before = json.dumps(message, sort_keys=True)
            if method == "editMessageMedia":
                self.assertEqual(
                    fields["media"]["media"], message["photo"][-1]["file_id"]
                )
                message.pop("has_media_spoiler", None)
                if fields["media"].get("has_spoiler"):
                    message["has_media_spoiler"] = True
            if method == "editMessageText":
                message["text"] = fields["text"]
            message["reply_markup"] = fields.get("reply_markup")
            if json.dumps(message, sort_keys=True) == before:
                raise self.error(url, 400, "Bad Request: message is not modified")
            return {"result": dict(message)}

    @staticmethod
    def error(url, code, description="", retry=1):
        body = {"description": description, "parameters": {"retry_after": retry}}
        return HTTPError(url, code, "", {}, io.BytesIO(json.dumps(body).encode()))

    def dispatch(self, update):
        bot.handle_update(update, self.groups, self.open_group, API, "TestBot", 42)

    def submit(self, *, chat=GROUP, count=1, text="a cat", **fields):
        """Queue a prompt and return its future and progress message."""
        self.count = count
        self.rendering.clear()
        self.sending.clear()
        self.dispatch(
            {
                "message": {
                    "message_id": 5,
                    "message_thread_id": TOPIC,
                    "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                    "from": {"id": ALICE},
                    "text": text,
                    **fields,
                }
            }
        )
        running = self.groups[chat].running
        return running[max(running)][0], max(running)

    @staticmethod
    def buttons(message):
        rows = (message.get("reply_markup") or {}).get("inline_keyboard", [])
        return [entry["callback_data"] for row in rows for entry in row]

    def press(self, message_id, user=ALICE, *, message=None):
        """Press the cover button and return the text shown to that person."""
        message = message or dict(self.messages[message_id])
        data = next(d for d in self.buttons(message) if d.startswith("cover:"))
        self.answers.clear()
        self.dispatch(
            {
                "callback_query": {
                    "id": "tap",
                    "from": {"id": user},
                    "message": message,
                    "data": data,
                }
            }
        )
        self.assertEqual(len(self.answers), 1)
        return self.answers[0]

    def photos(self):
        return [
            message
            for _, message in sorted(self.messages.items())
            if "photo" in message
        ]

    def covered(self):
        """Return each photo's state after checking that its button agrees."""
        states = []
        for message in self.photos():
            state = message.get("has_media_spoiler", False)
            (cover,) = [d for d in self.buttons(message) if d.startswith("cover:")]
            self.assertTrue(cover.startswith("cover:off" if state else "cover:on"))
            states.append(state)
        return states

    def test_progress_button_changes_a_queued_or_running_job(self):
        for start in (False, True):
            for changes in (1, 2):
                with self.subTest(start=start, changes=changes):
                    self.messages.clear()
                    self.groups[GROUP].generation_settings["spoiler"] = start
                    self.render_gate.clear()
                    job, progress = self.submit()
                    self.assertTrue(self.rendering.wait(5))
                    self.groups[GROUP].generation_settings["spoiler"] = not start
                    for _ in range(changes):
                        self.assertIsNone(self.press(progress))
                    self.assertIn("cancel:", self.buttons(self.messages[progress]))
                    self.render_gate.set()
                    job.result(5)
                    self.assertEqual(self.covered(), [start ^ (changes == 1)])
                    self.assertEqual(self.edits, [])
                    self.assertNotIn(progress, self.messages)

    def test_press_while_a_photo_is_being_sent_updates_it_without_resending(self):
        self.send_gate.clear()
        job, progress = self.submit(count=3)
        self.assertTrue(self.sending.wait(5))
        self.assertEqual(self.buttons(self.messages[progress]), ["cover:on"])
        self.assertIsNone(self.press(progress))
        self.send_gate.set()
        job.result(5)
        self.assertEqual(self.covered(), [True] * 3)
        self.assertEqual(len(self.edits), 1, "Only the first photo was already sent")

    def test_press_between_sent_photos_reaches_all_of_them(self):
        progress = None

        def press_after_second(message):
            if len(self.photos()) == 2:
                self.press(progress)

        self.render_gate.clear()
        job, progress = self.submit(count=3)
        self.on_send = press_after_second
        self.render_gate.set()
        job.result(5)
        self.assertEqual(self.covered(), [True] * 3)

    def test_press_that_arrives_after_the_job_finished_still_applies(self):
        job, progress = self.submit(count=2)
        stale = {
            "message_id": progress,
            "chat": {"id": GROUP, "type": "supergroup", "is_forum": True},
            "message_thread_id": TOPIC,
            "from": {"id": 42},
            "reply_markup": {"inline_keyboard": [[{"callback_data": "cover:on"}]]},
        }
        job.result(5)
        self.submit(count=1)[0].result(5)
        self.assertIsNone(self.press(progress, message=stale))
        self.assertEqual(self.covered(), [True, True, False])
        self.groups[GROUP].running.clear()
        self.assertEqual(
            self.press(progress, message=stale), self.groups[GROUP].tr("finished")
        )

    def test_photos_change_one_at_a_time_and_keep_their_other_buttons(self):
        self.submit(count=3)[0].result(5)
        first, second, third = self.photos()
        before = [d for d in self.buttons(second) if not d.startswith("cover:")]
        self.assertTrue(any(d.startswith("original:") for d in before))
        stale = json.loads(json.dumps(second))
        self.assertIsNone(self.press(second["message_id"]))
        self.assertEqual(self.covered(), [False, True, False])
        self.assertIsNone(self.press(second["message_id"], message=stale))
        self.assertEqual(self.covered(), [False, True, False])
        self.assertIsNone(self.press(third["message_id"], ADMIN))
        self.assertIsNone(self.press(second["message_id"]))
        self.assertEqual(self.covered(), [False, False, True])
        after = self.buttons(self.messages[second["message_id"]])
        self.assertEqual([d for d in after if not d.startswith("cover:")], before)
        self.assertEqual(len(self.photos()), 3)

    def test_only_the_submitter_and_admins_can_change_either_button(self):
        denied = self.groups[GROUP].tr("cover_denied")
        self.render_gate.clear()
        job, progress = self.submit()
        self.assertTrue(self.rendering.wait(5))
        self.assertEqual(self.press(progress, BOB), denied)
        self.render_gate.set()
        job.result(5)
        photo = self.photos()[0]["message_id"]
        self.assertEqual(self.press(photo, BOB), denied)
        self.assertEqual(self.covered(), [False])
        # The photo's own button names the submitter, so a restart changes nothing.
        self.groups[GROUP] = self.open_group(GROUP)
        self.assertEqual(self.press(photo, BOB), denied)
        self.assertIsNone(self.press(photo, ALICE))
        self.assertEqual(self.covered(), [True])

        self.messages.clear()
        self.submit(sender_chat={"id": GROUP})[0].result(5)
        photo = self.photos()[0]["message_id"]
        self.assertEqual(self.press(photo, ALICE), denied)
        self.assertIsNone(self.press(photo, ADMIN))
        forged = {**self.photos()[0], "from": {"id": 1234}}
        self.assertEqual(self.press(photo, ADMIN, message=forged), denied)

    def test_deleted_or_uneditable_photos_show_a_notice_and_are_not_resent(self):
        failed = self.groups[GROUP].tr("cover_failed")
        self.submit()[0].result(5)
        photo = dict(self.photos()[0])
        self.failures = [(400, "Bad Request: message can't be edited")]
        self.assertEqual(self.press(photo["message_id"]), failed)
        self.assertEqual(self.covered(), [False])
        self.messages.clear()
        self.assertEqual(self.press(photo["message_id"], message=photo), failed)
        self.assertEqual(self.photos(), [])

    def test_rate_limits_delay_changes_without_losing_them(self):
        group = self.groups[GROUP]
        self.submit()[0].result(5)
        photo = self.photos()[0]["message_id"]
        self.failures = [(429, "", 6)]
        self.assertIsNone(self.press(photo))
        self.assertEqual(self.covered(), [False])
        self.assertGreater(group.tuning.not_before, 0)
        group.tuning.not_before = 0
        group.tuning.pump()
        self.assertEqual(self.covered(), [True])

        # The worker waits when it has to correct a photo that it just sent.
        self.messages.clear()
        self.send_gate.clear()
        job, progress = self.submit()
        self.assertTrue(self.sending.wait(5))
        self.press(progress)
        self.failures = [(429, "", 6)]
        self.send_gate.set()
        job.result(5)
        self.assertEqual(self.covered(), [True])
        self.assertEqual(self.naps, [6])

    def test_worker_reports_a_change_it_could_not_apply(self):
        self.send_gate.clear()
        job, progress = self.submit()
        self.assertTrue(self.sending.wait(5))
        self.press(progress)
        self.failures = [(400, "Bad Request: message can't be edited")]
        self.send_gate.set()
        job.result(5)
        self.assertEqual(
            self.messages[progress]["text"], self.groups[GROUP].tr("cover_failed")
        )
        self.assertEqual(self.buttons(self.messages[progress]), [])
        self.assertEqual(len(self.photos()), 1)


if __name__ == "__main__":
    unittest.main()
