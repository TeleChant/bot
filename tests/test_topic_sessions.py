import io
import json
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from tests.bot_files import agree_to_sdxl
from tests.fake_telegram import FakeTransport
from tests.patches import patch_comfy_requests
from tests.workflows import filled_example
from app.chat import panels, updates
from app.chat import photos as chat_photos
from app.chat.bot import Bot
from app.comfy import idle as comfy_idle
from app.comfy import state
from app.messaging import telegram_api, topic_sessions
from app.workflow import workflow_defaults

QUEUE_JOB = Bot.queue_job


class TemporaryTopicTest(unittest.TestCase):
    api = "https://telegram.test/bot"
    chat, other_chat = -1000000123456, -1000000123457
    source, other_source = 42, 43
    bot_id, alice, bob, member = 999, 8, 9, 10

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        agree_to_sdxl(self.root, self.alice, self.member)
        stack.enter_context(patch.object(state, "DATA", self.root))
        work = filled_example(self.root)
        stack.enter_context(patch.object(state, "ROOMS_FILE", self.root / "rooms.json"))
        stack.enter_context(patch.object(state, "WORKFLOW", work))
        stack.enter_context(patch.object(state, "TAG_WORKFLOW", Path("no-tagger.json")))
        self.clock = stack.enter_context(
            patch.object(topic_sessions.time, "time", return_value=5000)
        )
        self.network = stack.enter_context(
            patch_comfy_requests(side_effect=self.request)
        )
        stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(self.network))
        )
        self.jobs = stack.enter_context(patch.object(Bot, "queue_job"))
        self.messages = {}
        self.events = []
        self.next_message = 110
        self.next_topic = {self.chat: 401, self.other_chat: 401}
        self.manage = self.delete = True
        self.failures = {}
        self.groups = {
            chat: self.open_group(chat) for chat in (self.chat, self.other_chat)
        }
        for group in self.groups.values():
            group.initialized = True
            group.rooms = {
                panels.SETTINGS: {"thread": 17},
                panels.NEGATIVE: {"thread": 18},
            }
            group.default_negative = "ordinary negative"
            group.forced_prompts = {"negative": "private group negative"}
            group.save_rooms()

    def open_group(self, chat):
        return Bot(self.api, chat, None, None, SimpleQueue())

    def request(self, url, fields=None, **kwargs):
        method = url.rpartition("/")[2]
        self.events.append((method, fields))
        failures = self.failures.get(method, [])
        if failures and (error := failures.pop(0)) is not None:
            raise error
        if method == "getChatMember":
            if fields["user_id"] == self.bot_id:
                return {
                    "result": {
                        "status": "administrator",
                        "can_manage_topics": self.manage,
                        "can_delete_messages": self.delete,
                    }
                }
            return {
                "result": {
                    "status": (
                        "administrator"
                        if fields["user_id"] in (self.alice, self.bob)
                        else "member"
                    )
                }
            }
        if method == "createForumTopic":
            chat = fields["chat_id"]
            value = self.next_topic[chat]
            self.next_topic[chat] += 1
            return {"result": {"message_thread_id": value}}
        if method == "sendMessage":
            self.next_message += 1
            message = self.make_message(
                fields["chat_id"],
                fields["message_thread_id"],
                self.bot_id,
                self.next_message,
            )
            message["text"] = fields["text"]
            if "reply_markup" in fields:
                message["reply_markup"] = fields["reply_markup"]
            self.messages[(fields["chat_id"], self.next_message)] = message
            return {"result": {"message_id": self.next_message}}
        if method == "editMessageText":
            key = fields["chat_id"], fields["message_id"]
            self.messages[key] = {
                **self.messages[key],
                "text": fields["text"],
                "reply_markup": fields["reply_markup"],
            }
        return {"result": True}

    def make_message(self, chat, thread, user, message_id):
        return {
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "message_thread_id": thread,
            "from": {"id": user, "is_bot": user == self.bot_id},
            "message_id": message_id,
        }

    def update(self, **event):
        return updates.handle_update(
            event, self.groups, self.open_group, self.api, "TheBot", self.bot_id
        )

    def say(
        self,
        text,
        *,
        chat=chat,
        thread=source,
        user=alice,
        prompt=None,
        message_id=None,
    ):
        if message_id is None:
            self.next_message += 1
            message_id = self.next_message
        message = self.make_message(chat, thread, user, message_id)
        message["text"] = text
        if prompt is not None:
            message["reply_to_message"] = self.messages[chat, prompt]
        self.update(message=message)
        return message_id

    def start(self, *, chat=chat, thread=source, user=alice, command="/topic_settings"):
        message_id = self.say(command, chat=chat, thread=thread, user=user)
        return next(
            s
            for s in self.groups[chat].topic_sessions.sessions.values()
            if s.command == message_id
        )

    def button(self, session, action, *, chat=chat, user=alice, panel=None):
        if panel is None:
            panel = self.messages[chat, session.panel]
        scope = f":{session.workspace:x}:"
        value = next(
            data
            for row in panel["reply_markup"]["inline_keyboard"]
            for entry in row
            if scope + action in (data := entry.get("callback_data", ""))
        )
        self.update(
            callback_query={
                "id": "press",
                "from": {"id": user},
                "message": panel,
                "data": value,
            }
        )

    def deletes(self, method="deleteMessage"):
        return [fields for event, fields in self.events if event == method]

    def error(self, code, description="", retry=None):
        body = {"description": description}
        if retry is not None:
            body["parameters"] = {"retry_after": retry}
        return HTTPError(
            self.api, code, description, {}, io.BytesIO(json.dumps(body).encode())
        )

    def test_group_filter_settings_require_admin_and_preserve_both_groups_on_restart(
        self,
    ):
        group = self.groups[self.chat]
        other = self.groups[self.other_chat]
        thread = group.settings_thread()
        self.say("/settings", thread=thread)
        panel_id = group.current_panel(thread, "settings")
        self.update(
            callback_query={
                "id": "settings",
                "from": {"id": self.alice},
                "message": self.messages[self.chat, panel_id],
                "data": "menu:main",
            }
        )
        heading = self.messages[self.chat, panel_id]["text"]

        def click(action, user=self.alice):
            panel = self.messages[self.chat, panel_id]
            data = f"filter:{self.chat:x}:{action}"
            self.assertIn(
                data,
                [
                    entry.get("callback_data")
                    for row in panel["reply_markup"]["inline_keyboard"]
                    for entry in row
                ],
            )
            self.update(
                callback_query={
                    "id": "filter",
                    "from": {"id": user},
                    "message": panel,
                    "data": data,
                }
            )

        click("menu", self.member)
        self.assertEqual(self.messages[self.chat, panel_id]["text"], heading)
        click("menu")
        click("on")
        self.assertIn(
            group.tr("filter_empty"), self.messages[self.chat, panel_id]["text"]
        )
        click("edit")
        prompt = self.next_message
        self.say("bad member change", thread=thread, user=self.member, prompt=prompt)
        self.assertNotIn("content_filter_terms", group.generation_settings)
        with patch.object(group, "save_rooms", side_effect=PermissionError):
            self.say("first rule", thread=thread, prompt=prompt)
        self.assertNotIn("content_filter_terms", group.generation_settings)
        self.say(
            "# same example format\nfirst rule, 後製字樣", thread=thread, prompt=prompt
        )
        self.assertEqual(
            group.generation_settings["content_filter_terms"],
            ["first rule", "後製字樣"],
        )
        self.say("stale replacement", thread=thread, prompt=prompt)
        self.assertEqual(
            group.generation_settings["content_filter_terms"],
            ["first rule", "後製字樣"],
        )
        click("on")
        self.assertIn(
            group.tr("filter_requires_tagger"),
            self.messages[self.chat, panel_id]["text"],
        )
        restarted = self.open_group(self.chat)
        self.assertTrue(restarted.generation_settings["content_filter_enabled"])
        self.assertFalse(restarted.filter_output_enabled())
        self.assertEqual(
            self.open_group(self.chat).generation_settings["content_filter_terms"],
            ["first rule", "後製字樣"],
        )
        self.assertEqual(
            self.open_group(self.other_chat).generation_settings,
            other.generation_settings,
        )
        click("off")
        self.assertFalse(
            self.open_group(self.chat).generation_settings["content_filter_enabled"]
        )
        self.jobs.assert_not_called()

    def test_input_confirmation_and_cleanup_in_each_owners_original_panel(self):
        group = self.groups[self.chat]
        a = self.start()
        b = self.start(user=self.bob)
        self.button(a, "ask:CFG")
        a_prompt = self.next_message
        self.button(b, "menu:negative", user=self.bob)
        self.button(b, "ask:negative", user=self.bob)
        b_prompt = self.next_message
        self.say("6", thread=a.workspace, user=self.bob, prompt=a_prompt)
        self.assertEqual(self.deletes("deleteMessages"), [])
        self.assertEqual(group.topic_overrides(self.source), {})
        a_reply = self.say("6", thread=a.workspace, prompt=a_prompt)
        b_reply = self.say("-", thread=b.workspace, user=self.bob, prompt=b_prompt)
        self.assertEqual(
            group.topic_overrides(self.source), {"cfg": 6.0, "negative": ""}
        )
        for session, prompt, reply, field, value in (
            (a, a_prompt, a_reply, "cfg", 6.0),
            (b, b_prompt, b_reply, "negative", ""),
        ):
            panel = self.messages[self.chat, session.panel]
            self.assertTrue(
                panel["text"].startswith(
                    group.input_confirmation(group.topic_field_label(field), value)
                )
            )
            self.assertEqual(group.topic_overrides(session.workspace), {})
            self.assertIn(
                {"chat_id": self.chat, "message_ids": [prompt, reply]},
                self.deletes("deleteMessages"),
            )
        before = len(self.events)
        self.button(a, "ask:CFG")
        a_prompt = self.next_message
        self.failures["deleteMessages"] = [self.error(502)]
        a_reply = self.say("6", thread=a.workspace, prompt=a_prompt)
        self.assertEqual(
            [method for method, _ in self.events[before:]][-2:],
            ["editMessageText", "deleteMessages"],
        )
        self.assertTrue(
            self.messages[self.chat, a.panel]["text"].startswith(
                group.input_confirmation("CFG", 6.0) + "\n"
            )
        )
        version = group.topic_version(self.source, "cfg")
        self.say("3", thread=a.workspace, prompt=a_prompt)
        self.assertEqual(group.topic_version(self.source, "cfg"), version)
        self.assertEqual(group.topic_overrides(self.source)["cfg"], 6.0)
        self.assertEqual(
            self.deletes("deleteMessages")[-1]["message_ids"], [a_prompt, a_reply]
        )
        self.jobs.assert_not_called()

    def test_two_people_two_groups_and_queued_generation_keep_their_scopes(self):
        self.say("owl")
        queued = self.jobs.call_args.args[2]
        before = workflow_defaults.get_widget(
            workflow_defaults.find_node(queued, "KSampler"), "steps"
        )
        self.jobs.reset_mock()
        a = self.start()
        b = self.start(user=self.bob)
        other = self.start(chat=self.other_chat)
        self.assertEqual(a.workspace, other.workspace)
        a_panel = self.messages[self.chat, a.panel]
        crossed = {
            **a_panel,
            "chat": self.messages[self.other_chat, other.panel]["chat"],
        }
        self.button(a, "ask:Steps", chat=self.other_chat, panel=crossed)
        self.assertEqual(other.state, "waiting")
        self.button(a, "ask:Steps")
        a_prompt = self.next_message
        self.button(b, "menu:negative", user=self.bob)
        self.button(b, "ask:negative", user=self.bob)
        b_prompt = self.next_message
        self.say("26", thread=b.workspace, user=self.bob, prompt=a_prompt)
        self.say("28", thread=self.source, user=self.alice, prompt=a_prompt)
        self.assertEqual(self.groups[self.chat].topic_overrides(self.source), {})
        self.say("photo prompt in temporary Topic", thread=b.workspace)
        self.say("haze", thread=b.workspace, user=self.bob, prompt=b_prompt)
        self.say("39", thread=a.workspace, prompt=a_prompt)
        self.assertEqual(
            self.groups[self.chat].topic_overrides(self.source),
            {"negative": "haze", "steps": 39},
        )
        self.assertEqual(self.groups[self.chat].topic_overrides(a.workspace), {})
        self.assertEqual(self.groups[self.other_chat].topic_overrides(self.source), {})
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(queued, "KSampler"), "steps"
            ),
            before,
        )
        self.jobs.assert_not_called()
        self.say("new owl")
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(self.jobs.call_args.args[2], "KSampler"),
                "steps",
            ),
            39,
        )

    def test_member_can_open_and_close_without_becoming_an_admin(self):
        session = self.start(user=self.member)
        self.button(session, "ask:Steps", user=self.member)
        self.assertEqual(session.state, "waiting")
        self.button(session, "menu:negative", user=self.member)
        self.assertEqual(session.state, "active")
        self.button(session, "clear:negative:", user=self.member)
        self.assertEqual(self.groups[self.chat].topic_overrides(self.source), {})
        self.button(session, "close:", user=self.member)
        self.assertEqual(session.state, "closing")

    def test_saved_chat_only_topic_reopens_settings_and_restores_generation(self):
        group = self.groups[self.chat]
        group.save_topic_settings(self.source, {"negative": "kept value", "cfg": 7.0})
        group.chat_only_topics.add(self.source)
        group.save_rooms()
        self.assertEqual(group.topic_version(self.source, "chat_mode"), "0")
        self.groups[self.chat] = group = self.open_group(self.chat)
        self.assertEqual(group.chat_only_topics, {self.source})

        def say_without_running_comfy(text):
            active = self.groups[self.chat]
            active.idle = comfy_idle.IdleTimer(5)
            active.renderer = Mock(submit=Mock(return_value=Future()))
            with patch.object(Bot, "queue_job", QUEUE_JOB):
                self.say(text, user=self.member)

        say_without_running_comfy("owl while chat-only")
        self.say("/topic_settings@TheBot", user=self.member)
        self.assertFalse(self.messages)

        # Without permission to create a workspace, the administrator gets a
        # panel in the chat-only topic itself. A member can see its buttons.
        self.manage = False
        self.say("/topic_settings@TheBot")
        panel = self.messages[self.chat, self.next_message]
        [[enable_generation]] = panel["reply_markup"]["inline_keyboard"]
        before = group.rooms_file.read_bytes()
        self.update(
            callback_query={
                "id": "member-press",
                "from": {"id": self.member},
                "message": panel,
                "data": enable_generation["callback_data"],
            }
        )
        self.assertEqual(group.rooms_file.read_bytes(), before)
        for error in (self.error(503), TimeoutError("getChatMember timed out")):
            with self.subTest(error=type(error).__name__):
                self.failures["getChatMember"] = [error]
                self.update(
                    callback_query={
                        "id": "unverified-admin",
                        "from": {"id": self.alice},
                        "message": panel,
                        "data": enable_generation["callback_data"],
                    }
                )
                self.assertEqual(group.rooms_file.read_bytes(), before)
        self.assertIn(f"{group.tr('topic_chat_mode')}: {group.tr('on')}", panel["text"])
        messages = self.messages.copy()
        say_without_running_comfy("owl is still only chat")
        self.assertEqual(self.messages, messages)

        from PIL import Image, PngImagePlugin

        from tests.test_tuning import graph

        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("prompt", json.dumps(graph()))
        Image.new("RGB", (8, 8)).save(self.root / "prior.png", pnginfo=metadata)
        actions = ("again", "again4", "hires", "original", "tune")
        buttons = [
            telegram_api.button(action, f"{action}:prior.png") for action in actions
        ]
        buttons[-1]["callback_data"] = "tune:12:0:1"
        photo = {
            **self.make_message(self.chat, self.source, self.bot_id, 100),
            "photo": [{"file_id": "prior"}],
            "reply_markup": {"inline_keyboard": [buttons]},
        }
        group.transfers = Mock(submit=lambda send, *args: send(*args))
        with (
            patch.multiple(state, DATA=self.root, OUTPUT=self.root),
            patch.object(chat_photos, "upload") as upload,
        ):
            for entry in buttons:
                data = entry["callback_data"]
                with self.subTest(button=data):
                    event_count = len(self.events)
                    self.update(
                        callback_query={
                            "id": data,
                            "from": {"id": self.alice},
                            "message": photo,
                            "data": data,
                        }
                    )
                    self.assertEqual(self.events[event_count:], [])
                    self.jobs.assert_not_called()
                    upload.assert_not_called()

        self.manage = True
        session = self.start(command="/topic_settings@TheBot")
        panel = self.messages[self.chat, session.panel]
        self.assertIn(f"{group.tr('topic_chat_mode')}: {group.tr('on')}", panel["text"])
        self.assertEqual(
            [
                entry["callback_data"].split(":", 3)[3]
                for row in panel["reply_markup"]["inline_keyboard"]
                for entry in row
            ],
            ["chat_mode:off:0", "close:"],
        )
        self.button(session, "chat_mode:off:", user=self.bob)
        self.assertEqual(group.chat_only_topics, {self.source})
        self.button(session, "chat_mode:off:")
        self.assertEqual(group.chat_only_topics, set())
        self.assertNotIn(session.workspace, group.chat_only_topics)
        self.assertIn(
            f"{group.tr('topic_chat_mode')}: {group.tr('off')}",
            self.messages[self.chat, session.panel]["text"],
        )
        self.assertEqual(
            group.topic_overrides(self.source), {"negative": "kept value", "cfg": 7.0}
        )
        self.button(session, "menu:negative")
        self.button(session, "ask:negative")
        prompt = self.next_message
        reply = self.say("-", thread=session.workspace, prompt=prompt)
        self.assertEqual(
            group.topic_overrides(self.source), {"negative": "", "cfg": 7.0}
        )
        self.assertEqual(group.topic_overrides(session.workspace), {})
        self.assertEqual(self.groups[self.other_chat].topic_overrides(self.source), {})
        self.assertTrue(
            self.messages[self.chat, session.panel]["text"].startswith(
                group.input_confirmation(group.topic_field_label("negative"), "")
            )
        )
        self.assertEqual(
            self.deletes("deleteMessages"),
            [{"chat_id": self.chat, "message_ids": [prompt, reply]}],
        )
        self.jobs.assert_not_called()
        self.groups[self.chat] = self.open_group(self.chat)
        say_without_running_comfy("owl after reopening")
        progress = self.messages[self.chat, self.next_message]
        self.assertEqual(progress["text"], group.tr("received"))
        self.assertEqual(progress["message_thread_id"], self.source)

    def test_chat_mode_save_is_atomic_and_stale_panels_do_not_override_it(self):
        first = self.groups[self.chat]
        first.save_topic_settings(self.source, {"negative": "keep this"})
        alice = self.start()
        bob = self.start(user=self.bob)
        other = self.start(chat=self.other_chat)
        member = self.start(user=self.member)
        self.button(member, "chat_mode:on:", user=self.member)
        self.assertEqual(first.chat_only_topics, set())
        stale = self.messages[self.chat, alice.panel]
        foreign = {
            **stale,
            **self.make_message(
                self.other_chat, other.workspace, self.bot_id, other.panel
            ),
        }
        self.button(alice, "chat_mode:on:", chat=self.other_chat, panel=foreign)
        self.assertEqual(self.groups[self.other_chat].chat_only_topics, set())
        self.button(alice, "chat_mode:on:")
        self.assertEqual(first.chat_only_topics, {self.source})
        self.assertEqual(first.topic_overrides(self.source), {"negative": "keep this"})
        self.button(bob, "chat_mode:on:", user=self.bob)
        self.assertIn(
            first.tr("topic_settings_changed"),
            self.messages[self.chat, bob.panel]["text"],
        )

        before = first.rooms_file.read_bytes()
        previous = first.topic_version(self.source, "chat_mode")
        replace = Path.replace

        def fail_rooms(path, destination):
            if destination == first.rooms_file:
                raise PermissionError("rooms write blocked")
            return replace(path, destination)

        with patch.object(Path, "replace", fail_rooms):
            self.button(bob, "chat_mode:off:", user=self.bob)
        self.assertEqual(first.rooms_file.read_bytes(), before)
        self.assertEqual(first.chat_only_topics, {self.source})
        self.assertEqual(first.topic_version(self.source, "chat_mode"), previous)
        self.assertIn(
            first.tr("chat_save_failed"), self.messages[self.chat, bob.panel]["text"]
        )
        self.button(bob, "chat_mode:off:", user=self.bob)
        self.groups[self.chat] = first = self.open_group(self.chat)
        self.button(alice, "chat_mode:on:", panel=stale)
        self.assertEqual(first.chat_only_topics, set())
        self.assertEqual(first.topic_version(self.source, "chat_mode"), "2")
        self.assertEqual(first.topic_overrides(self.source), {"negative": "keep this"})
        self.assertEqual(self.groups[self.other_chat].chat_only_topics, set())
        self.jobs.assert_not_called()

    def test_restart_retries_only_recorded_deletions_and_preserves_active_session(self):
        self.failures["deleteMessage"] = [self.error(429, retry=60)]
        waiting = self.start()
        active = self.start(user=self.bob)
        self.button(active, "menu:negative", user=self.bob)
        self.clock.return_value += 59
        self.groups[self.chat] = self.open_group(self.chat)
        registry = self.groups[self.chat].topic_sessions
        self.events.clear()
        registry.tick()
        self.assertEqual(self.events, [])
        self.clock.return_value += 1
        registry.tick()
        self.assertEqual(
            self.deletes(), [{"chat_id": self.chat, "message_id": waiting.command}]
        )
        self.button(active, "menu:main", user=self.bob)
        self.button(active, "menu:negative", user=self.bob)
        self.failures["deleteForumTopic"] = [self.error(502)]
        self.clock.return_value += 240
        registry.tick()
        self.assertEqual(self.deletes()[-1]["message_id"], waiting.entry)
        self.assertFalse(registry.sessions[waiting.workspace].workspace_deleted)
        self.assertEqual(registry.sessions[active.workspace].state, "active")
        self.groups[self.chat] = self.open_group(self.chat)
        registry = self.groups[self.chat].topic_sessions
        self.clock.return_value += topic_sessions.RETRY_DELAY
        registry.tick()
        self.assertEqual(
            self.deletes("deleteForumTopic")[-1]["message_thread_id"], waiting.workspace
        )
        self.assertTrue(registry.sessions[waiting.workspace].workspace_deleted)
        self.assertEqual(registry.sessions[active.workspace].state, "active")
        self.button(active, "clear:negative:", user=self.bob)
        self.assertEqual(
            self.groups[self.chat].topic_overrides(self.source)["negative"], ""
        )


if __name__ == "__main__":
    unittest.main()
