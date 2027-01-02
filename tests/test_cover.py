import io
import itertools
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

from tests.bot_files import agree_to_sdxl
from tests.fake_telegram import FakeTransport
from tests.patches import patch_comfy_requests
from app.chat import panels, updates
from app.chat import covers
from app.chat import photos as chat_photos
from app.chat.bot import Bot
from app.chat.bot import jobs as bot_jobs
from app.comfy import idle as comfy_idle
from app.comfy import process as comfy_process
from app.comfy import state
from app.comfy.models import load_workflow
from app.messaging import telegram_api
from app.paths import ASSETS
from app.workflow.prompts import build_workflow

API = "https://telegram.test/api"
GROUP, OTHER, TOPIC = -101, -102, 33
ALICE, BOB, ADMIN = 7, 8, 9


class CoverTest(unittest.TestCase):
    """Runs real jobs on worker threads against a small Telegram model."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        agree_to_sdxl(self.root, ALICE)
        workflow = ASSETS / "examples" / "text-to-image-hires.json"
        self.paths = []
        for number in range(3):
            path = self.root / f"{number}.png"
            Image.new("RGB", (8, 8)).save(path)
            self.paths.append((path, None))
        self.count, self.rendering, self.render_gate = 1, *self.gate()
        self.sending, self.send_gate = self.gate()
        for name, value in {
            "DATA": self.root,
            "ROOMS_FILE": self.root / "rooms.json",
            "WORKFLOW": workflow,
            "TAG_WORKFLOW": Path("no-tagger.json"),
            "OUTPUT": self.root,
        }.items():
            stack.enter_context(patch.object(state, name, value))
        for (module, name), value in {
            (bot_jobs, "render"): self.render,
            (bot_jobs, "fetch_render_image"): lambda image, progress: (
                self.root / image["filename"]
            ).read_bytes(),
            (chat_photos, "upload"): self.upload,
        }.items():
            stack.enter_context(patch.object(module, name, value))
        stack.enter_context(patch.object(comfy_process, "comfy_queue", lambda: False))
        stack.enter_context(
            patch.object(comfy_process, "use_comfy_folders", lambda: None)
        )
        requests = stack.enter_context(patch_comfy_requests(side_effect=self.request))
        stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(requests))
        )
        self.lock = threading.Lock()
        self.messages, self.next_id, self.edits, self.answers = {}, 100, [], []
        self.failures, self.on_send, self.on_edit = [], None, None
        self.button_failures = []
        self.now = 1000.0
        clock = patch.object(covers.time, "monotonic", side_effect=lambda: self.now)
        self.clock = stack.enter_context(clock)
        self.covers = covers.CoverUpdates(
            lambda *args, **kwargs: telegram_api.request(*args, **kwargs),
            threaded=False,
        )
        self.idle = comfy_idle.IdleTimer(5)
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
        group = Bot(
            API, chat, self.idle, self.renderer, SimpleQueue(), covers=self.covers
        )
        group.initialized = True
        group.rooms = {panels.SETTINGS: {"thread": 17}}
        return group

    def render(self, workflow, progress):
        self.rendering.set()
        self.assertTrue(self.render_gate.wait(5))
        progress.check()
        return [
            ({"filename": path.name, "subfolder": "", "type": "output"}, ref)
            for path, ref in self.paths[: self.count]
        ]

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
        fields = fields()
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
            progress = "disable_notification" in fields
            return {
                "result": self.store(fields, text=fields["text"], notice=not progress)
            }
        if method == "editMessageReplyMarkup" and self.button_failures:
            raise self.button_failures.pop(0)
        if method == "editMessageMedia" and self.on_edit:
            self.on_edit(fields)
        with self.lock:
            message = self.messages.get(fields["message_id"])
            if method == "editMessageMedia":
                self.edits.append(fields)
                if self.failures and (failure := self.failures.pop(0)):
                    if isinstance(failure, Exception):
                        raise failure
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
        updates.handle_update(update, self.groups, self.open_group, API, "TestBot", 42)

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

    def choice(self, message):
        """Return the state that the button on a progress message shows."""
        (row,) = message["reply_markup"]["inline_keyboard"]
        entry = row[0]
        covered = entry["text"] == "🙈"
        self.assertEqual(entry["text"], "🙈" if covered else "🙉")
        change = "off" if covered else "on"
        self.assertTrue(entry["callback_data"].startswith(f"cover:{change}"))
        return covered

    def press(self, message_id, user=ALICE, *, message=None):
        """Press the cover button and return the text shown to that person."""
        message = message or dict(self.messages[message_id])
        (data,) = [d for d in self.buttons(message) if d.startswith("cover:")]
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
        answer = self.answers[0]
        chat = message["chat"]["id"]
        scope = "cover_photo" if message.get("photo") else "cover"
        states = {
            self.groups[chat].tr(f"{scope}_{x}"): x == "on" for x in ("on", "off")
        }
        if answer in states:  # Every accepted press tells its result.
            self.told = states[answer]
            return None
        return answer

    def drain(self):
        """Run every update that is due now."""
        for _ in range(200):
            if not self.covers.step():
                return
        self.fail("The updates never finish")

    def notices(self):
        return [m["text"] for m in self.messages.values() if m.get("notice")]

    def photos(self):
        return [
            message
            for _, message in sorted(self.messages.items())
            if "photo" in message
        ]

    def covered(self):
        """Apply pending updates and return each photo's state and matching button."""
        self.drain()
        return self.states()

    def states(self):
        states = []
        for message in self.photos():
            state = message.get("has_media_spoiler", False)
            (cover,) = [d for d in self.buttons(message) if d.startswith("cover:")]
            self.assertTrue(cover.startswith("cover:off" if state else "cover:on"))
            states.append(state)
        return states

    def press_batch(self, progress, covered):
        """Press a progress button that asks for this state."""
        change = "on" if covered else "off"
        keyboard = [[{"callback_data": f"cover:{change}"}]]
        message = {
            "message_id": progress,
            "chat": {"id": GROUP, "type": "supergroup", "is_forum": True},
            "message_thread_id": TOPIC,
            "from": {"id": 42},
            "reply_markup": {"inline_keyboard": keyboard},
        }
        return self.press(progress, message=message)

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
                        self.drain()
                    self.assertTrue(
                        any(
                            value.startswith("cancel:")
                            for value in self.buttons(self.messages[progress])
                        )
                    )
                    self.render_gate.set()
                    job.result(5)
                    self.assertEqual(self.covered(), [start ^ (changes == 1)])
                    self.assertEqual(self.edits, [])
                    self.assertNotIn(progress, self.messages)

    def test_press_while_a_photo_is_being_sent_updates_it_without_resending(self):
        self.send_gate.clear()
        job, progress = self.submit(count=3)
        self.assertTrue(self.sending.wait(5))
        self.assertIs(self.choice(self.messages[progress]), False)
        self.assertNotIn("cancel:", self.buttons(self.messages[progress]))
        self.assertIsNone(self.press(progress))
        self.drain()
        self.assertIs(self.choice(self.messages[progress]), True)
        self.assertNotIn("cancel:", self.buttons(self.messages[progress]))
        self.send_gate.set()
        job.result(5)
        self.assertEqual(self.covered(), [True] * 3)
        self.assertEqual(len(self.photos()), 3)

    def direct(self, api, method, fields=None, **kwargs):
        return self.request(f"{api}/{method}", fields, **kwargs)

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
        self.assertEqual((len(self.photos()), self.notices()), (3, []))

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
        # Older admitted work may still complete without a verified submitter.
        group = self.groups[GROUP]
        group.queue_render(
            {
                "chat_id": GROUP,
                "message_thread_id": TOPIC,
                "reply_parameters": {"message_id": 5},
            },
            build_workflow(load_workflow(), "a cat"),
            fresh_prompt=True,
        )
        group.running[max(group.running)][0].result(5)
        photo = self.photos()[0]["message_id"]
        self.assertEqual(self.press(photo, ALICE), denied)
        self.assertIsNone(self.press(photo, ADMIN))
        forged = {**self.photos()[0], "from": {"id": 1234}}
        self.assertEqual(self.press(photo, ADMIN, message=forged), denied)

    def test_failed_changes_are_reported_once_and_never_resend_the_photo(self):
        failed = self.groups[GROUP].tr("cover_failed")
        refused = (400, "Bad Request: message can't be edited")
        for name, failures, wait in (
            ("refused", [refused] * 3, 0),
            ("after a rate limit", [(429, "", 6)] * 3 + [refused] * 3, 18),
            ("server errors", [(502, "")] * 9, 8),
            ("offline", [OSError("offline")] * 9, 8),
            ("always limited", [(429, "", 6)] * 60, 200),
        ):
            with self.subTest(name=name), self.assertLogs(level="WARNING"):
                self.messages.clear()
                job, progress = self.submit(count=3)
                job.result(5)
                self.failures = list(failures)
                self.assertIsNone(self.press_batch(progress, True))
                for _ in range(wait + 1):
                    self.drain()
                    self.now += 1
                self.assertEqual(self.notices(), [failed])
                self.assertEqual(self.covered(), [False] * 3)
                self.assertEqual(len(self.photos()), 3)
                self.failures = []
                self.now += 10
        photo = dict(self.photos()[0])
        self.messages.clear()
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(self.press(photo["message_id"], message=photo))
            self.drain()
        self.assertEqual((self.notices(), self.photos()), ([failed], []))

    def test_late_presses_never_bring_the_cancel_button_back(self):
        self.send_gate.clear()
        job, progress = self.submit()
        self.assertTrue(self.sending.wait(5))
        future, running = self.groups[GROUP].running[progress]
        self.groups[GROUP].cancel(future, running)
        self.assertFalse(running.cancelled)
        with running.message_lock:
            self.press(progress)
            self.assertTrue(self.covers.step())
            self.assertIs(self.choice(self.messages[progress]), False)
        self.assertNotIn("cancel:", self.buttons(self.messages[progress]))
        self.now += 1
        self.drain()
        self.assertIs(self.choice(self.messages[progress]), True)
        self.assertNotIn("cancel:", self.buttons(self.messages[progress]))
        self.send_gate.set()
        job.result(5)
        self.assertEqual(self.covered(), [True])

    def press_state(self, photo, covered):
        """Press a photo's button as it looked when it asked for this state."""
        shown = json.loads(json.dumps(photo))
        button = shown["reply_markup"]["inline_keyboard"][-1][-1]
        data = button["callback_data"].split(":")
        button["callback_data"] = ":".join(
            [data[0], "on" if covered else "off", *data[2:]]
        )
        return self.press(photo["message_id"], message=shown)

    def test_a_late_press_after_a_restart_does_not_trust_its_old_message(self):
        for start, failure in itertools.product(
            (False, True), ([(400, "refused")], [(429, "", 1)] * 9)
        ):
            with self.subTest(start=start, failure=failure[0]):
                self.messages.clear()
                self.groups[GROUP].generation_settings["spoiler"] = start
                self.submit()[0].result(5)
                old = json.loads(json.dumps(self.photos()[0]))
                self.press_state(old, not start)
                self.assertEqual(self.covered(), [not start])
                # A restart forgets everything but the messages.
                self.covers.photos.clear()
                self.covers.latest.clear()
                self.failures = list(failure)
                with self.assertLogs(level="WARNING"):
                    self.press_state(old, not start)
                    for _ in range(12):
                        self.drain()
                        self.now += 1
                self.failures = []
                self.assertEqual(self.states(), [not start])
                # Tuning then reads the state from the source image itself.
                self.assertIsNone(self.covers.state(GROUP, old["message_id"]))
        self.groups[GROUP].generation_settings["spoiler"] = False

    def test_an_inaccessible_photo_shows_a_notice(self):
        self.submit()[0].result(5)
        chat = {"id": GROUP, "type": "supergroup", "is_forum": True}
        for chat_only, thread in ((set(), None), ({99}, None), ({99}, 99), (set(), 98)):
            message = {"message_id": 9, "date": 0, "chat": chat}
            if thread is not None:
                message["message_thread_id"] = thread
            with (
                self.subTest(chat_only=chat_only, thread=thread),
                patch.object(self.groups[GROUP], "chat_only_topics", chat_only),
                patch.object(
                    self.groups[GROUP], "is_unresolved_topic", lambda topic: topic == 98
                ),
            ):
                self.answers.clear()
                self.dispatch(
                    {
                        "callback_query": {
                            "id": "tap",
                            "from": {"id": ALICE},
                            "message": message,
                            "data": f"cover:on:{ALICE}:",
                        }
                    }
                )
                failed = self.groups[GROUP].tr("cover_failed")
                self.assertEqual(self.answers, [failed])
        self.drain()
        self.assertEqual((self.edits, len(self.photos())), ([], 1))


if __name__ == "__main__":
    unittest.main()
