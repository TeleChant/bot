import io
import itertools
import json
import logging
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch
from urllib.error import HTTPError

from PIL import Image

import bot
import covers
import telegram_api

API = "https://telegram.test/api"
GROUP, OTHER, TOPIC = -101, -102, 33
ALICE, BOB, ADMIN = 7, 8, 9
REAL_MONOTONIC = time.monotonic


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
        self.lock = threading.Lock()
        self.messages, self.next_id, self.edits, self.answers = {}, 100, [], []
        self.failures, self.on_send, self.on_edit = [], None, None
        self.button_failures = []
        self.now = 1000.0
        clock = patch.object(covers.time, "monotonic", side_effect=lambda: self.now)
        self.clock = stack.enter_context(clock)
        self.covers = covers.CoverUpdates(
            lambda *args, **kwargs: bot.telegram_request(*args, **kwargs),
            threaded=False,
        )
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
        group = bot.Bot(
            API, chat, self.idle, self.renderer, SimpleQueue(), covers=self.covers
        )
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
                    self.assertIn("cancel:", self.buttons(self.messages[progress]))
                    self.render_gate.set()
                    job.result(5)
                    self.assertEqual(self.covered(), [start ^ (changes == 1)])
                    self.assertEqual(self.edits, [])
                    self.assertNotIn(progress, self.messages)

    def test_progress_has_one_cover_button_that_matches_the_images(self):
        for start, presses in itertools.product((False, True), range(4)):
            for quick in (False, True):
                with self.subTest(start=start, presses=presses, quick=quick):
                    self.messages.clear()
                    self.groups[GROUP].generation_settings["spoiler"] = start
                    self.render_gate.clear()
                    job, progress = self.submit(count=2)
                    self.assertTrue(self.rendering.wait(5))
                    first = json.loads(json.dumps(self.messages[progress]))
                    self.assertEqual(len(self.buttons(first)), 2)
                    self.assertIn("cancel:", self.buttons(first))
                    self.assertIs(self.choice(first), start)
                    for _ in range(presses):
                        # Quick presses all come from the button as it was at first.
                        self.press(progress, message=first if quick else None)
                        if not quick:
                            self.drain()
                    self.drain()
                    switched = presses > 0 if quick else presses % 2 == 1
                    shown = self.choice(self.messages[progress])
                    self.assertIs(shown, start ^ switched)
                    self.render_gate.set()
                    job.result(5)
                    self.assertEqual(self.covered(), [shown] * 2)
        self.groups[GROUP].generation_settings["spoiler"] = False

    def test_cover_buttons_stay_beside_their_neighbours(self):
        def layout(message):
            rows = message["reply_markup"]["inline_keyboard"]
            return [[e["callback_data"].split(":")[0] for e in row] for row in rows]

        self.render_gate.clear()
        job, progress = self.submit()
        self.assertTrue(self.rendering.wait(5))
        self.assertEqual(layout(self.messages[progress]), [["cover", "cancel"]])
        self.send_gate.clear()
        self.render_gate.set()
        self.assertTrue(self.sending.wait(5))
        self.assertEqual(layout(self.messages[progress]), [["cover"]])
        self.send_gate.set()
        job.result(5)
        photo = self.photos()[0]
        for covered in (False, True, False):
            shown = self.messages[photo["message_id"]]
            self.assertEqual(layout(shown), [["original"], ["tune", "cover"]])
            entry = shown["reply_markup"]["inline_keyboard"][-1][-1]
            self.assertEqual(entry["text"], "🙈" if covered else "🙉")
            self.press(photo["message_id"])
            self.drain()

        # General has no Tune button. A very long name leaves no other button.
        long = self.root / f"{'n' * 60}.png"
        long.write_bytes(self.paths[0][0].read_bytes())
        with patch.object(bot, "upload") as upload:
            upload.return_value = {"result": {"message_id": 1}}
            for thread, path, rows in (
                (None, self.paths[0][0], [["original", "cover"]]),
                (TOPIC, self.paths[0][0], [["original"], ["tune", "cover"]]),
                (TOPIC, long, [["cover"]]),
                (None, long, [["cover"]]),
            ):
                reply = {"chat_id": GROUP}
                if thread is not None:
                    reply["message_thread_id"] = thread
                with self.subTest(thread=thread, long=path == long):
                    bot.send_photo(API, reply, path, str)
                    self.assertEqual(layout(upload.call_args.args[2]()), rows)

    def test_switching_replaces_only_the_cover_button(self):
        def entry(text, data):
            return {"text": text, "callback_data": data}

        original = entry("Original", "original:a.png")
        tune = entry("Tune", "tune:12:0:1")
        hires = entry("Hires", "hires:a.png")
        for covered in (False, True):
            now = covers.cover_button(covered, ALICE)
            after = covers.cover_button(not covered, ALICE)
            words = {**now, "text": "Show" if covered else "Hide"}
            for name, build in {
                "with tune": lambda b: [[hires, original], [tune, b]],
                "without tune": lambda b: [[hires, original, b]],
                "alone": lambda b: [[b]],
                "earlier layout": lambda b: [[hires, original], [tune], [b]],
                "in the middle": lambda b: [[original, b, tune]],
            }.items():
                for button in (now, words):
                    with self.subTest(name, covered=covered, text=button["text"]):
                        message = self.store(
                            {
                                "chat_id": GROUP,
                                "reply_markup": {"inline_keyboard": build(button)},
                            },
                            photo=[{"file_id": "a"}],
                            **({"has_media_spoiler": True} if covered else {}),
                        )
                        self.assertIsNone(self.press(message["message_id"]))
                        self.assertIs(self.told, not covered)
                        self.drain()
                        shown = self.messages[message["message_id"]]
                        self.assertEqual(
                            shown["reply_markup"]["inline_keyboard"], build(after)
                        )
                        state = shown.get("has_media_spoiler", False)
                        self.assertIs(state, not covered)

    def test_two_buttons_on_an_earlier_progress_message_still_work(self):
        for start, want in itertools.product((False, True), repeat=2):
            with self.subTest(start=start, want=want):
                self.messages.clear()
                self.groups[GROUP].generation_settings["spoiler"] = start
                self.render_gate.clear()
                job, progress = self.submit()
                self.assertTrue(self.rendering.wait(5))
                old = json.loads(json.dumps(self.messages[progress]))
                old["reply_markup"]["inline_keyboard"] = [
                    [{"text": "Cancel", "callback_data": "cancel:"}],
                    [
                        {"text": "Hide", "callback_data": "cover:on"},
                        {"text": "Show", "callback_data": "cover:off"},
                    ],
                ]
                self.messages[progress] = old
                data = f"cover:{'on' if want else 'off'}"
                query = {"id": "tap", "from": {"id": ALICE}, "message": old}
                self.answers.clear()
                self.dispatch({"callback_query": {**query, "data": data}})
                told = self.groups[GROUP].tr("cover_on" if want else "cover_off")
                self.assertEqual(self.answers, [told])
                self.drain()
                self.assertIs(self.choice(self.messages[progress]), want)
                self.render_gate.set()
                job.result(5)
                self.assertEqual(self.covered(), [want])
        self.groups[GROUP].generation_settings["spoiler"] = False

    def test_pressing_only_records_the_choice(self):
        self.submit(count=3)[0].result(5)
        for photo in self.photos():
            self.press(photo["message_id"])
        self.assertEqual(self.edits, [], "The polling thread must not edit photos")
        self.assertEqual(self.covered(), [True] * 3)
        self.assertEqual(len(self.edits), 3)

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

    def test_the_last_press_wins_across_batch_and_single_buttons(self):
        """The photo is visible before its job hands it over."""
        presses = {"batch": lambda want: self.press_batch(self.progress, want)}
        for order in itertools.product(("batch", "photo"), (False, True), repeat=3):
            steps = list(zip(order[::2], order[1::2]))
            for limited in (False, True):
                with self.subTest(steps=steps, limited=limited):
                    self.messages.clear()
                    self.render_gate.clear()
                    job, self.progress = self.submit()

                    def during_send(message):
                        for number, (kind, want) in enumerate(steps):
                            if kind == "batch":
                                presses["batch"](want)
                            else:
                                shown = json.loads(json.dumps(message))
                                button = shown["reply_markup"]["inline_keyboard"][-1][
                                    -1
                                ]
                                data = button["callback_data"].split(":")
                                data[1] = "on" if want else "off"
                                button["callback_data"] = ":".join(data)
                                self.press(message["message_id"], message=shown)
                            if number == 0:
                                if limited:
                                    self.failures = [(429, "", 6)]
                                self.drain()

                    self.on_send = during_send
                    self.render_gate.set()
                    job.result(5)
                    self.on_send = None
                    self.drain()
                    self.now += 6
                    self.assertEqual(self.covered(), [steps[-1][1]])
                    self.failures = []

    def test_a_press_during_an_edit_is_applied_after_it(self):
        self.submit()[0].result(5)
        photo = self.photos()[0]
        presses = [True, False, True, False]

        def press_again(fields):
            if presses:
                change = "on" if presses.pop(0) else "off"
                shown = json.loads(json.dumps(photo))
                button = shown["reply_markup"]["inline_keyboard"][-1][-1]
                button["callback_data"] = f"cover:{change}:{ALICE}:"
                self.press(photo["message_id"], message=shown)

        self.on_edit = press_again
        self.press(photo["message_id"])
        self.assertEqual(self.covered(), [False])

    def test_an_upload_retry_uses_the_latest_choice(self):
        real_upload = telegram_api.upload
        for transport in ("urllib", "ptb"):
            with self.subTest(transport=transport):
                self.messages.clear()
                sent = []

                def attempt(fields):
                    sent.append((fields.get("has_spoiler"), fields["reply_markup"]))
                    if len(sent) == 1:
                        raise self.error(API, 429, retry=9)
                    return {
                        "ok": True,
                        "result": self.store(
                            fields,
                            photo=[{"file_id": "a"}],
                            has_media_spoiler=bool(fields.get("has_spoiler")),
                        ),
                    }

                class Transport:
                    @staticmethod
                    def upload(api, method, fields, kind, filename, data):
                        return attempt(fields)

                def network(api, method, fields, *_):
                    return fields

                def open_url(fields, timeout):
                    return io.BytesIO(json.dumps(attempt(fields)).encode())

                self.render_gate.clear()
                job, progress = self.submit()
                with (
                    patch.object(bot, "upload", real_upload),
                    patch.object(
                        telegram_api,
                        "_active_transport",
                        Transport if transport == "ptb" else None,
                    ),
                    patch.object(telegram_api, "multipart_request", network),
                    patch.object(telegram_api, "urlopen", open_url),
                    patch.object(
                        telegram_api.time,
                        "sleep",
                        lambda _: self.press_batch(progress, True),
                    ),
                    patch.object(bot, "telegram_request", self.direct),
                    self.assertLogs(level="WARNING"),
                ):
                    self.render_gate.set()
                    job.result(5)
                self.assertEqual([state for state, _ in sent], [None, True])
                for state, markup in sent:
                    button = markup["inline_keyboard"][-1][-1]["callback_data"]
                    self.assertTrue(
                        button.startswith("cover:off" if state else "cover:on")
                    )
                self.assertEqual(self.covered(), [True])
                self.assertEqual(self.edits, [])

    def direct(self, api, method, fields=None, **kwargs):
        return self.request(f"{api}/{method}", fields, **kwargs)

    def test_press_that_arrives_after_the_job_finished_still_applies(self):
        job, progress = self.submit(count=2)
        job.result(5)
        self.submit(count=1)[0].result(5)
        self.now += 59
        self.assertIsNone(self.press_batch(progress, True))
        self.assertEqual(self.covered(), [True, True, False])
        self.now += 2
        finished = self.groups[GROUP].tr("finished")
        self.assertEqual(self.press_batch(progress, False), finished)
        self.assertEqual(self.covered(), [True, True, False])
        self.assertEqual(self.covers.photos, {}, "Ended jobs are not kept")

    def test_photo_buttons_work_in_a_topic_that_became_chat_only(self):
        self.submit()[0].result(5)
        photo = self.photos()[0]["message_id"]
        with patch.object(self.groups[GROUP], "chat_only_topics", {TOPIC}):
            denied = self.groups[GROUP].tr("cover_denied")
            self.assertEqual(self.press(photo, BOB), denied)
            self.assertIsNone(self.press(photo))
        self.assertEqual(self.covered(), [True])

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
        self.submit(sender_chat={"id": GROUP})[0].result(5)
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

    def test_a_slow_upload_does_not_undo_a_later_press(self):
        """Telegram shows the photo long before its upload returns."""
        for last in (False, True):
            with self.subTest(last=last):
                self.messages.clear()
                self.render_gate.clear()
                job, progress = self.submit()

                def during_send(message):
                    self.press_batch(progress, not last)
                    self.press_state(message, not last)
                    self.press_state(message, last)
                    self.drain()
                    self.now += 600
                    self.submit_photo_press()
                    self.drain()

                self.on_send = during_send
                self.render_gate.set()
                job.result(5)
                self.on_send = None
                self.assertEqual(self.covered(), [last])
        # Photos that no job claims are forgotten later.
        self.now += covers.UNCLAIMED_SECONDS + covers.KEEP_SECONDS
        self.groups[GROUP].forget_jobs()
        self.covers.forget_old_photos()
        self.assertEqual(self.covers.photos, {})

    def submit_photo_press(self):
        """Press another photo, which also forgets old ones."""
        photo = {
            "message_id": 9000 + int(self.now),
            "message_thread_id": TOPIC,
            "chat": {"id": GROUP, "type": "supergroup", "is_forum": True},
            "from": {"id": 42},
            "photo": [{"file_id": "other"}],
            "reply_markup": {"inline_keyboard": [[covers.cover_button(False, ALICE)]]},
        }
        with patch.object(self.covers, "add_task"):
            self.press(photo["message_id"], message=photo)

    def test_a_failure_notice_survives_server_errors(self):
        for failures, sent in ((2, 1), (3, 0)):
            with self.subTest(failures=failures), self.assertLogs(level="WARNING"):
                self.messages.clear()
                self.submit()[0].result(5)
                photo = self.photos()[0]["message_id"]
                errors = [self.error(API, 502) for _ in range(failures)]
                send = bot.telegram_request

                def broken(api, method, fields=None, **kwargs):
                    if method == "sendMessage" and errors:
                        raise errors.pop()
                    return send(api, method, fields, **kwargs)

                self.failures = [(400, "refused")]
                with patch.object(bot, "telegram_request", broken):
                    self.press(photo)
                    for _ in range(10):
                        self.drain()
                        self.now += 1
                self.assertEqual(len(self.notices()), sent)
                self.assertEqual((errors, self.covers.tasks), ([], {}))

    def test_a_rate_limit_only_delays_its_own_group(self):
        self.submit()[0].result(5)
        self.submit(chat=OTHER)[0].result(5)
        first, second = self.photos()
        self.failures = [(429, "", 30)]
        self.press(first["message_id"])
        self.drain()
        self.press(second["message_id"])
        self.assertEqual(self.covered(), [False, True])
        self.now += 29
        self.assertEqual(self.covered(), [False, True])
        self.now += 1
        self.assertEqual(self.covered(), [True, True])

    def test_groups_take_turns_when_many_photos_wait(self):
        job, progress = self.submit(count=3)
        job.result(5)
        self.submit(chat=OTHER)[0].result(5)
        other = self.photos()[-1]["message_id"]
        self.press_batch(progress, True)
        self.press(other)
        for _ in range(3):
            self.covers.step()
        self.assertIn(other, [fields["message_id"] for fields in self.edits])

    def test_late_presses_never_bring_the_cancel_button_back(self):
        self.send_gate.clear()
        job, progress = self.submit()
        self.assertTrue(self.sending.wait(5))
        _, running = self.groups[GROUP].running[progress]
        self.groups[GROUP].cancel(progress)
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

    def threaded(self):
        """Use a real worker thread and clock."""
        self.clock.side_effect = REAL_MONOTONIC
        updates = covers.CoverUpdates(lambda *a, **k: bot.telegram_request(*a, **k))
        self.addCleanup(updates.stop)
        self.covers = updates
        for group in self.groups.values():
            group.covers = updates
        return updates

    def test_stopping_finishes_accepted_changes(self):
        updates = self.threaded()
        job, progress = self.submit(count=3)
        job.result(5)
        busy = threading.Event()
        self.on_edit = lambda fields: busy.wait(0.05)
        self.failures = [(429, "", 1)]
        self.press_batch(progress, True)
        updates.stop()
        self.assertFalse(updates.worker.is_alive())
        self.assertEqual(self.states(), [True] * 3)
        self.assertEqual(self.notices(), [])

    def test_stopping_drops_what_it_cannot_finish_in_time(self):
        updates = self.threaded()
        jobs = [self.submit(chat=chat, count=3) for chat in (GROUP, OTHER)]
        for job, _ in jobs:
            job.result(5)
        self.failures = [(429, "", 600)] * 2
        with patch.object(covers, "STOP_SECONDS", 0.2), self.assertLogs() as logs:
            for photo in self.photos():
                self.press(photo["message_id"])
            started = REAL_MONOTONIC()
            updates.stop()
            self.assertLess(REAL_MONOTONIC() - started, 1)
        self.assertFalse(updates.worker.is_alive())
        self.assertIn("photo updates finished", logs.output[-1])
        self.assertEqual((updates.tasks, self.notices()), ({}, []))
        self.assertEqual(self.states(), [False] * 6)

    def test_a_failure_notice_waits_for_a_rate_limit_while_stopping(self):
        self.submit()[0].result(5)
        photo = self.photos()[0]["message_id"]
        self.failures = [(400, "Bad Request: message can't be edited")]
        limits = [(429, "", 2)] * 3
        send = bot.telegram_request

        def limited(api, method, fields=None, **kwargs):
            if method == "sendMessage" and limits:
                raise self.error(API, *limits.pop())
            return send(api, method, fields, **kwargs)

        with (
            patch.object(bot, "telegram_request", limited),
            self.assertLogs(level="WARNING"),
        ):
            self.press(photo)
            self.covers.deadline = self.now + covers.STOP_SECONDS
            for _ in range(8):
                self.drain()
                self.now += 1
        self.assertEqual(self.notices(), [self.groups[GROUP].tr("cover_failed")])

    def press_state(self, photo, covered):
        """Press a photo's button as it looked when it asked for this state."""
        shown = json.loads(json.dumps(photo))
        button = shown["reply_markup"]["inline_keyboard"][-1][-1]
        data = button["callback_data"].split(":")
        button["callback_data"] = ":".join(
            [data[0], "on" if covered else "off", *data[2:]]
        )
        return self.press(photo["message_id"], message=shown)

    def test_an_old_result_never_replaces_a_newer_press(self):
        """The photo is forgotten while its first edit is still running."""
        for source, failure in itertools.product(
            ("batch", "photo"),
            (None, (502, ""), (429, "", 1), (400, "refused"), RuntimeError("bug")),
        ):
            for during in (False, True):
                with self.subTest(source=source, failure=failure, during=during):
                    self.messages.clear()
                    job, progress = self.submit(count=2)
                    job.result(5)
                    photo, other = self.photos()
                    calls = []

                    def forget(fields):
                        calls.append(fields)
                        if len(calls) > 1:
                            return
                        self.now += covers.UNCLAIMED_SECONDS + 1
                        self.groups[GROUP].forget_jobs()
                        self.press_state(other, True)
                        if during:
                            self.press_state(photo, False)
                        if failure is not None:
                            self.failures = [failure]

                    self.on_edit = forget
                    if source == "batch":
                        self.press_batch(progress, True)
                    else:
                        self.press_state(photo, True)
                    with self.assertLogs(level="WARNING"):
                        logging.warning("Not every case logs a failure")
                        while not calls:
                            self.assertTrue(self.covers.step())
                        if not during:
                            self.press_state(photo, False)
                        for _ in range(8):
                            self.drain()
                            self.now += 1
                    self.on_edit, self.failures = None, []
                    self.assertEqual(self.states(), [False, True])
                    # A refusal that came before the next press was worth a notice.
                    refused = not during and failure == (400, "refused")
                    self.assertEqual(len(self.notices()), int(refused))
                    self.now += covers.UNCLAIMED_SECONDS + 1
                    self.covers.forget_old_photos()
                    self.assertEqual(self.covers.photos, {})

    def test_unexpected_errors_do_not_stop_other_updates(self):
        updates = self.threaded()
        self.submit(count=2)[0].result(5)
        first, second = self.photos()

        def broken(fields):
            if fields["message_id"] == first["message_id"]:
                raise RuntimeError("bug")

        self.on_edit = broken
        with (
            patch.object(covers, "RETRY_DELAY", 0.01),
            self.assertLogs(level="WARNING"),
        ):
            self.press_state(first, True)
            self.press_state(second, True)
            updates.stop()
        self.assertEqual(self.states(), [False, True])
        self.assertEqual(self.notices(), [self.groups[GROUP].tr("cover_failed")])

        # Even a failure outside the requests leaves the worker running.
        updates = self.threaded()
        self.on_edit = None
        real, broken_once = updates.edit, [True]

        def edit(photo):
            if broken_once:
                raise RuntimeError(broken_once.pop())
            return real(photo)

        with patch.object(updates, "edit", edit), self.assertLogs(level="ERROR"):
            self.press_state(first, True)
            deadline = REAL_MONOTONIC() + 5
            while broken_once and REAL_MONOTONIC() < deadline:
                time.sleep(0.001)
            self.assertTrue(updates.worker.is_alive())
            self.press_state(first, True)
            updates.stop()
        self.assertEqual(self.states(), [True, True])
        # Both failures were reported.
        self.assertEqual(self.notices(), [self.groups[GROUP].tr("cover_failed")] * 2)

    def test_an_internal_error_keeps_a_press_that_came_during_it(self):
        self.submit()[0].result(5)
        photo = self.photos()[0]
        real = self.covers.edit

        def edit(changed):
            self.covers.edit = real
            self.press_state(photo, True)
            raise RuntimeError("bug")

        self.covers.edit = edit
        with self.assertLogs(level="ERROR"):
            self.press_state(photo, False)
            self.assertTrue(self.covers.step())
        self.assertIs(self.covers.state(GROUP, photo["message_id"]), True)
        self.assertEqual((self.covered(), self.notices()), ([True], []))

    def test_a_late_second_press_that_fails_keeps_the_real_state(self):
        """The second press still carries the photo as it was before the first."""
        for start, failure in itertools.product(
            (False, True),
            ([(400, "refused")], [(429, "", 1)] * 9, [RuntimeError("bug")] * 3),
        ):
            with self.subTest(start=start, failure=failure[0]):
                self.messages.clear()
                self.groups[GROUP].generation_settings["spoiler"] = start
                self.submit()[0].result(5)
                old = json.loads(json.dumps(self.photos()[0]))
                self.press_state(old, not start)
                self.assertEqual(self.covered(), [not start])
                self.now += covers.UNCLAIMED_SECONDS + covers.KEEP_SECONDS
                self.groups[GROUP].forget_jobs()
                self.covers.forget_old_photos()
                self.assertEqual(self.covers.photos, {})
                self.failures = list(failure)
                with self.assertLogs(level="WARNING"):
                    self.press_state(old, not start)
                    for _ in range(12):
                        self.drain()
                        self.now += 1
                self.failures = []
                self.assertEqual(self.states(), [not start])
                state = self.covers.state(GROUP, old["message_id"])
                self.assertIs(state, not start)
        self.groups[GROUP].generation_settings["spoiler"] = False

    def test_an_internal_error_restores_the_real_state(self):
        self.submit()[0].result(5)
        photo = self.photos()[0]
        with (
            patch.object(self.covers, "edit", side_effect=RuntimeError("bug")),
            self.assertLogs(level="ERROR"),
        ):
            self.press_state(photo, True)
            self.assertTrue(self.covers.step())
        self.assertIs(self.covers.state(GROUP, photo["message_id"]), False)
        self.assertEqual(self.states(), [False])
        self.drain()
        self.assertEqual(self.notices(), [self.groups[GROUP].tr("cover_failed")])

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

    def test_a_handover_completes_an_unknown_state(self):
        """After a press on a photo whose upload has not returned yet."""
        for sent in (False, True):
            with self.subTest(sent=sent):
                self.messages.clear()
                self.groups[GROUP].generation_settings["spoiler"] = sent
                self.render_gate.clear()
                job, _ = self.submit()

                def refuse(message):
                    self.failures = [(502, "")]
                    self.press_state(message, not sent)
                    self.drain()

                self.on_send = refuse
                with self.assertLogs(level="WARNING"):
                    self.render_gate.set()
                    job.result(5)
                    self.on_send = None
                    self.failures = [(400, "refused")]
                    self.now += covers.RETRY_DELAY
                    self.drain()
                photo = self.photos()[0]["message_id"]
                self.assertEqual(self.states(), [sent])
                self.assertIs(self.covers.state(GROUP, photo), sent)
        self.groups[GROUP].generation_settings["spoiler"] = False

    def test_a_press_just_before_an_edit_starts_is_handled_once(self):
        """The task was already taken, but has not read what is wanted yet."""
        for start, batch, failure in itertools.product(
            (False, True), (False, True), (None, (400, "refused"))
        ):
            with self.subTest(start=start, batch=batch, failure=failure):
                self.messages.clear()
                self.edits.clear()
                self.groups[GROUP].generation_settings["spoiler"] = start
                job, progress = self.submit()
                job.result(5)
                photo = self.photos()[0]
                real = self.covers.edit

                def press(covered):
                    if batch:
                        self.press_batch(progress, covered)
                    else:
                        self.press_state(photo, covered)

                def edit(changed):
                    self.covers.edit = real
                    press(not start)
                    return real(changed)

                self.covers.edit = edit
                self.failures = [failure] if failure else []
                press(start)
                with self.assertLogs(level="WARNING"):
                    logging.warning("Not every case logs a failure")
                    self.drain()
                shown = start if failure else not start
                self.assertEqual(self.states(), [shown])
                state = self.covers.state(GROUP, photo["message_id"])
                self.assertIs(state, shown)
                self.assertEqual(len(self.edits), 1)
                self.assertEqual(len(self.notices()), int(failure is not None))
        self.groups[GROUP].generation_settings["spoiler"] = False

    def test_a_failed_press_does_not_grow_the_history(self):
        self.submit(count=2)[0].result(5)
        first, second = self.photos()
        real = self.covers.edit
        for internal in (False, True):
            with (
                self.subTest(internal=internal),
                patch.object(covers, "RECENT_PRESSES", 1),
                self.assertLogs(level="WARNING"),
            ):

                def edit(photo):
                    self.covers.edit = real
                    # Another press pushes this one out while it is running.
                    self.press_state(second, True)
                    if internal:
                        raise RuntimeError("bug")
                    self.failures = [(400, "refused")]
                    return real(photo)

                self.covers.edit = edit
                self.press_state(first, True)
                self.assertTrue(self.covers.step())
                self.assertEqual(
                    dict(self.covers.latest), {(GROUP, second["message_id"]): True}
                )
                self.drain()

    def test_the_progress_button_recovers_from_failed_updates(self):
        for failures in (
            [self.error(API, 502)] * 2,
            [self.error(API, 429, retry=5), OSError("offline"), RuntimeError("bug")],
        ):
            with self.subTest(failures=failures):
                self.messages.clear()
                self.render_gate.clear()
                job, progress = self.submit()
                self.assertTrue(self.rendering.wait(5))
                self.button_failures = list(failures)
                self.press(progress)
                for _ in range(12):
                    self.drain()
                    self.now += 1
                self.assertIs(self.choice(self.messages[progress]), True)
                self.press(progress)
                self.drain()
                self.assertIs(self.choice(self.messages[progress]), False)
                self.render_gate.set()
                job.result(5)
                self.assertEqual(self.covered(), [False])

        # If the buttons never update, each one still sets its own state.
        for start in (False, True):
            self.messages.clear()
            self.groups[GROUP].generation_settings["spoiler"] = start
            self.render_gate.clear()
            job, progress = self.submit()
            self.assertTrue(self.rendering.wait(5))
            before = self.messages[progress]["reply_markup"]
            for want in (True, True, False, False, True, not start):
                with self.subTest(start=start, want=want):
                    self.button_failures = [self.error(API, 502) for _ in range(6)]
                    self.press_batch(progress, want)
                    self.assertIs(self.told, want)
                    for _ in range(15):
                        self.drain()
                        self.now += 1
                    self.assertEqual(self.button_failures, [])
                    self.assertEqual(self.messages[progress]["reply_markup"], before)
            self.render_gate.set()
            job.result(5)
            self.assertEqual(self.covered(), [not start])
        self.groups[GROUP].generation_settings["spoiler"] = False

        # Updates end with the job, or when they never succeed.
        self.render_gate.clear()
        job, progress = self.submit()
        self.assertTrue(self.rendering.wait(5))
        self.button_failures = [self.error(API, 502) for _ in range(50)]
        self.press(progress)
        for _ in range(60):
            self.drain()
            self.now += 1
        self.assertEqual(self.covers.tasks, {})
        self.assertGreater(len(self.button_failures), 40)
        self.button_failures = []
        self.render_gate.set()
        job.result(5)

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

    def test_jobs_without_a_progress_message_are_forgotten(self):
        group = self.groups[GROUP]
        with patch.object(bot.Progress, "call", return_value=None):
            for _ in range(2):
                bot.Bot.queue_job(
                    group,
                    {"chat_id": GROUP},
                    lambda reply, argument, progress: progress.show("", final=True),
                    None,
                    spoiler=False,
                )
        self.assertEqual(len(group.running), 2)
        for future, _ in group.running.values():
            future.result(5)
        self.now += covers.KEEP_SECONDS + 1
        group.forget_jobs()
        self.assertEqual(group.running, {})

    def test_presses_return_at_once_while_edits_are_slow(self):
        updates = self.threaded()
        job, progress = self.submit(count=3)
        job.result(5)
        release = threading.Event()
        self.on_edit = lambda fields: release.wait(5)
        started = REAL_MONOTONIC()
        for covered in (True, False, True):
            self.press_batch(progress, covered)
        self.assertLess(REAL_MONOTONIC() - started, 1)
        release.set()
        updates.stop()
        self.assertEqual(self.states(), [True] * 3)

    def test_buttons_name_the_submitter(self):
        for data, owner in (
            ("cover:on:7", 7),
            ("cover:off:", None),
            ("cover:on", None),
            ("cover:on:x", None),
            ("again:7:7", None),
        ):
            with self.subTest(data=data):
                markup = {"inline_keyboard": [[{"callback_data": data}]]}
                self.assertEqual(covers.cover_owner({"reply_markup": markup}), owner)
        self.assertIsNone(covers.cover_owner({}))
        longest = covers.cover_button(True, 2**52)
        self.assertLessEqual(len(longest["callback_data"].encode()), 64)


if __name__ == "__main__":
    unittest.main()
