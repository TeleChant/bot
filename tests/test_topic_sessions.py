import io
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from urllib.error import HTTPError
from unittest.mock import patch

import bot
import telegram_api
from tests.fake_telegram import FakeTransport
from tests.workflows import filled_example
import topic_sessions


class TemporaryTopicTest(unittest.TestCase):
    api = "https://telegram.test/bot"
    chat, other_chat = -1000000123456, -1000000123457
    source, other_source = 42, 43
    bot_id, alice, bob, member = 999, 8, 9, 10

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        work = filled_example(self.root)
        stack.enter_context(patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"))
        stack.enter_context(patch.object(bot, "WORKFLOW", work))
        stack.enter_context(patch.object(bot, "TAG_WORKFLOW", Path("no-tagger.json")))
        self.clock = stack.enter_context(
            patch.object(topic_sessions.time, "time", return_value=5000)
        )
        self.network = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(self.network))
        )
        self.jobs = stack.enter_context(patch.object(bot.Bot, "queue_job"))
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
            group.rooms = {bot.SETTINGS: {"thread": 17}, bot.NEGATIVE: {"thread": 18}}
            group.default_negative = "ordinary negative"
            group.forced_prompts = {"negative": "private group negative"}
            group.save_rooms()

    def open_group(self, chat):
        return bot.Bot(self.api, chat, None, None, SimpleQueue())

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
        return bot.handle_update(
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
        panel_id = self.next_message
        heading, keyboard = group.settings_view()
        self.messages[self.chat, panel_id] = {
            **self.make_message(self.chat, self.source, self.bot_id, panel_id),
            "text": heading,
            "reply_markup": {"inline_keyboard": keyboard},
        }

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
        self.say("bad member change", user=self.member, prompt=prompt)
        self.assertNotIn("content_filter_terms", group.generation_settings)
        with patch.object(group, "save_rooms", side_effect=PermissionError):
            self.say("first rule", prompt=prompt)
        self.assertNotIn("content_filter_terms", group.generation_settings)
        self.say("# same example format\nfirst rule, 後製字樣", prompt=prompt)
        self.assertEqual(
            group.generation_settings["content_filter_terms"],
            ["first rule", "後製字樣"],
        )
        self.say("stale replacement", prompt=prompt)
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

    def test_topic_input_retries_publication_without_saving_twice(self):
        group = self.groups[self.chat]
        session = self.start()
        self.button(session, "ask:CFG")
        prompt = self.next_message
        old_panel = self.messages[self.chat, session.panel]
        with patch.object(group.topic_sessions, "record_activity", return_value=False):
            self.say("6", thread=session.workspace, prompt=prompt)
        self.assertEqual(self.events[-1][1]["text"], group.tr("topic_input_retry"))
        with patch.object(group, "save_rooms", side_effect=PermissionError):
            self.say("6", thread=session.workspace, prompt=prompt)
        self.assertEqual(self.events[-1][1]["text"], group.tr("settings_save_failed"))
        self.assertEqual(group.topic_overrides(self.source), {})

        self.failures["editMessageText"] = [
            self.error(502),
            self.error(400, "Bad Request: message to edit not found"),
        ]
        self.say("6", thread=session.workspace, prompt=prompt)
        self.assertEqual(group.topic_overrides(self.source)["cfg"], 6.0)
        self.assertEqual(
            self.events[-1][1]["text"], group.tr("topic_input_panel_retry")
        )
        self.assertEqual(self.messages[self.chat, session.panel], old_panel)
        self.assertEqual(self.deletes("deleteMessages"), [])
        version = group.topic_version(self.source, "cfg")
        self.say("4", thread=session.workspace, prompt=prompt)
        self.assertEqual(group.topic_overrides(self.source)["cfg"], 6.0)
        reply = self.say("6", thread=session.workspace, prompt=prompt)
        self.assertEqual(group.topic_version(self.source, "cfg"), version)
        self.assertEqual(
            self.deletes("deleteMessages"),
            [{"chat_id": self.chat, "message_ids": [prompt, reply]}],
        )
        self.jobs.assert_not_called()

    def test_topic_input_429_does_not_replay_old_field_after_other_admin_saves(self):
        group = self.groups[self.chat]
        a = self.start()
        self.button(a, "ask:CFG")
        a_prompt = self.next_message
        self.failures["editMessageText"] = [self.error(429, retry=60)]
        with patch.object(bot.time, "monotonic", return_value=100) as now:
            self.say("6", thread=a.workspace, prompt=a_prompt)
            self.assertEqual(self.deletes("deleteMessages"), [])
            b = self.start(user=self.bob)
            self.button(b, "ask:CFG", user=self.bob)
            b_prompt = self.next_message
            b_reply = self.say("7", thread=b.workspace, user=self.bob, prompt=b_prompt)
            self.assertEqual(group.topic_overrides(self.source)["cfg"], 7.0)
            self.assertEqual(self.deletes("deleteMessages"), [])
            now.return_value += 60
            group.tuning.pump()
        self.assertEqual(
            self.deletes("deleteMessages"),
            [{"chat_id": self.chat, "message_ids": [b_prompt, b_reply]}],
        )
        self.assertEqual(group.topic_overrides(self.source)["cfg"], 7.0)
        self.jobs.assert_not_called()

    def test_gateway_retry_confirms_an_edit_telegram_already_applied(self):
        group = self.groups[self.chat]
        session = self.start()
        self.button(session, "ask:CFG")
        prompt = self.next_message
        edits = []

        def ambiguous_edit(url, fields=None, **kwargs):
            if url.endswith("/editMessageText"):
                edits.append(fields)
                if len(edits) == 1:
                    self.request(url, fields, **kwargs)
                    raise self.error(502)
                self.assertEqual(edits[0], fields)
                raise self.error(400, "Bad Request: message is not modified")
            return self.request(url, fields, **kwargs)

        with patch.object(self.network, "side_effect", ambiguous_edit):
            reply = self.say("6", thread=session.workspace, prompt=prompt)
        self.assertEqual(len(edits), 2)
        self.assertEqual(group.topic_overrides(self.source)["cfg"], 6.0)
        self.assertEqual(
            self.deletes("deleteMessages"),
            [{"chat_id": self.chat, "message_ids": [prompt, reply]}],
        )
        self.jobs.assert_not_called()

    def test_addressed_open_orders_deliveries_and_first_valid_action(self):
        self.say("/topic_settings@OtherBot")
        self.assertEqual(self.events, [])
        session = self.start(command="/topic_settings@THEBOT")
        original_entry = session.entry
        self.assertEqual(
            [method for method, _ in self.events],
            [
                "getChatMember",
                "createForumTopic",
                "sendMessage",
                "sendMessage",
                "deleteMessage",
            ],
        )
        panel, jump = self.events[2][1], self.events[3][1]
        self.assertEqual(panel["message_thread_id"], session.workspace)
        self.assertEqual(jump["message_thread_id"], self.source)
        self.assertEqual(jump["reply_parameters"]["message_id"], session.command)
        self.assertEqual(
            jump["reply_markup"]["inline_keyboard"][0][0]["url"],
            f"https://t.me/c/123456/{session.workspace}",
        )
        self.assertEqual(
            self.deletes(), [{"chat_id": self.chat, "message_id": session.command}]
        )

        self.button(session, "menu:negative", user=self.bob)
        self.assertEqual(session.state, "waiting")
        self.clock.return_value += 120
        self.button(session, "menu:negative")
        self.assertEqual(session.state, "active")
        self.assertEqual(
            session.deadline, self.clock.return_value + topic_sessions.IDLE_WINDOW
        )
        self.assertEqual(
            self.deletes()[-1], {"chat_id": self.chat, "message_id": original_entry}
        )
        fields = self.messages[self.chat, session.panel]
        self.assertIn("ordinary negative", fields["text"])
        self.assertNotIn("private group negative", str(fields))
        self.assertIn("copy_text", str(fields))
        self.clock.return_value += topic_sessions.IDLE_WINDOW - 1
        self.groups[self.chat].topic_sessions.tick()
        self.assertEqual(self.deletes("deleteForumTopic"), [])

    def test_waiting_expiry_and_close_grace_with_queued_updates(self):
        opened = self.start(user=self.alice)
        use = self.start(user=self.bob)
        self.button(use, "menu:negative", user=self.bob)
        self.clock.return_value += 299
        self.button(use, "menu:main", user=self.bob)
        self.groups[self.chat].topic_sessions.tick()
        self.assertEqual(self.deletes("deleteForumTopic"), [])
        self.clock.return_value += 1
        self.button(opened, "menu:negative")  # expired even before the next sweep
        self.assertEqual(opened.state, "waiting")
        self.groups[self.chat].topic_sessions.tick()
        self.assertEqual(
            self.deletes("deleteForumTopic"),
            [{"chat_id": self.chat, "message_thread_id": opened.workspace}],
        )
        self.assertEqual(use.state, "active")
        self.say("queued on a deleted Topic", thread=opened.workspace)

        self.button(use, "menu:negative", user=self.bob)
        stale = self.messages[self.chat, use.panel]
        self.button(use, "close:", user=self.bob)
        self.assertEqual(use.state, "closing")
        returned = self.messages[self.chat, use.panel]["reply_markup"][
            "inline_keyboard"
        ][0][0]
        self.assertEqual(returned["url"], f"https://t.me/c/123456/{self.source}")
        self.button(use, "clear:negative:", user=self.bob, panel=stale)
        self.say(
            "ordinary text that must never render", thread=use.workspace, user=self.bob
        )
        self.jobs.assert_not_called()
        self.assertEqual(self.groups[self.chat].topic_overrides(self.source), {})
        self.clock.return_value += 29
        self.groups[self.chat].topic_sessions.tick()
        self.assertEqual(len(self.deletes("deleteForumTopic")), 1)
        self.clock.return_value += 1
        self.groups[self.chat].topic_sessions.tick()
        self.assertEqual(
            self.deletes("deleteForumTopic")[-1]["message_thread_id"], use.workspace
        )

    def test_two_people_two_groups_and_queued_generation_keep_their_scopes(self):
        self.say("owl")
        queued = self.jobs.call_args.args[2]
        before = bot.get_widget(bot.find_node(queued, "KSampler"), "steps")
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
            bot.get_widget(bot.find_node(queued, "KSampler"), "steps"), before
        )
        self.jobs.assert_not_called()
        self.say("new owl")
        self.assertEqual(
            bot.get_widget(
                bot.find_node(self.jobs.call_args.args[2], "KSampler"), "steps"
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

        self.say("owl while chat-only")
        self.say("/topic_settings@TheBot", user=self.member)
        self.assertEqual(group.topic_sessions.sessions, {})
        self.jobs.assert_not_called()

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
        self.assertEqual(self.groups[self.chat].chat_only_topics, set())
        self.say("owl after reopening")
        self.jobs.assert_called_once()
        self.assertEqual(self.jobs.call_args.args[0]["message_thread_id"], self.source)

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

    def test_chat_only_admin_can_use_legal_in_place_fallback(self):
        first = self.groups[self.chat]
        first.chat_only_topics.add(self.source)
        first.save_topic_settings(self.source, {"cfg": 8.0})
        first.save_rooms()
        self.delete = False
        self.say("/topic_settings")
        panel_id = self.next_message
        self.assertEqual(
            self.messages[self.chat, panel_id]["message_thread_id"], self.source
        )

        def click(action, user=self.alice, panel=None):
            panel = panel or self.messages[self.chat, panel_id]
            data = next(
                entry["callback_data"]
                for row in panel["reply_markup"]["inline_keyboard"]
                for entry in row
                if action in entry.get("callback_data", "")
            )
            self.update(
                callback_query={
                    "id": "fallback",
                    "from": {"id": user},
                    "message": panel,
                    "data": data,
                }
            )

        keyboard = self.messages[self.chat, panel_id]["reply_markup"]["inline_keyboard"]
        self.assertEqual(
            [
                [entry["callback_data"].split(":", 3)[3] for entry in row]
                for row in keyboard
            ],
            [["chat_mode:off:0"]],
        )
        click(":chat_mode:off:", user=self.member)
        self.assertEqual(first.chat_only_topics, {self.source})
        click(":chat_mode:off:")
        self.assertEqual(first.chat_only_topics, set())
        self.assertEqual(first.topic_overrides(self.source), {"cfg": 8.0})
        click(":ask:CFG:")
        prompt = self.next_message
        self.say("11", user=self.bob, prompt=prompt)
        self.assertEqual(first.topic_overrides(self.source), {"cfg": 8.0})
        self.assertEqual(self.deletes("deleteMessages"), [])
        reply = self.say("6", prompt=prompt)
        self.assertEqual(first.topic_overrides(self.source), {"cfg": 6.0})
        self.assertEqual(self.groups[self.other_chat].topic_overrides(self.source), {})
        self.assertTrue(
            self.messages[self.chat, panel_id]["text"].startswith(
                first.input_confirmation("CFG", 6.0)
            )
        )
        self.assertEqual(
            self.deletes("deleteMessages"),
            [{"chat_id": self.chat, "message_ids": [prompt, reply]}],
        )
        self.say("19", prompt=prompt)
        self.assertEqual(first.topic_overrides(self.source), {"cfg": 6.0})
        click(":ask:CFG:")
        stale_prompt = self.next_message
        stale_panel = self.messages[self.chat, panel_id]
        click(":chat_mode:on:")
        click(":ask:CFG:", panel=stale_panel)
        self.assertEqual(self.next_message, stale_prompt)
        self.say("19", prompt=stale_prompt)
        self.assertEqual(first.chat_only_topics, {self.source})
        self.assertEqual(first.topic_overrides(self.source), {"cfg": 6.0})
        self.assertEqual(len(self.deletes("deleteMessages")), 1)
        keyboard = self.messages[self.chat, panel_id]["reply_markup"]["inline_keyboard"]
        self.assertEqual(
            [
                [entry["callback_data"].split(":", 3)[3] for entry in row]
                for row in keyboard
            ],
            [["chat_mode:off:2"]],
        )
        self.jobs.assert_not_called()

    def test_chat_mode_redirects_stale_generation_controls_from_another_admin(self):
        group = self.groups[self.chat]
        kept = {"cfg": 8.0, "negative": "kept negative"}
        group.save_topic_settings(self.source, kept)
        alice = self.start()
        bob = self.start(user=self.bob)
        other = self.start(chat=self.other_chat)
        main = self.messages[self.chat, bob.panel]
        self.button(bob, "ask:CFG:", user=self.bob)
        prompt = self.next_message
        self.button(bob, "menu:negative", user=self.bob)
        negative = self.messages[self.chat, bob.panel]
        self.button(bob, "menu:inherit", user=self.bob, panel=main)
        inherit = self.messages[self.chat, bob.panel]
        self.button(alice, "chat_mode:on:")
        simple = group.topic_settings_view(self.source, workspace=alice.workspace)
        self.assertEqual(
            self.messages[self.chat, alice.panel]["reply_markup"],
            simple["reply_markup"],
        )

        saved = group.rooms_file.read_bytes()
        for old, action in (
            (main, "ask:CFG:"),
            (negative, "clear:negative:"),
            (inherit, "inherit:all:"),
        ):
            self.button(bob, action, user=self.bob, panel=old)
            self.assertEqual(
                self.messages[self.chat, bob.panel]["reply_markup"],
                group.topic_settings_view(self.source, workspace=bob.workspace)[
                    "reply_markup"
                ],
            )
        self.say("3", thread=bob.workspace, user=self.bob, prompt=prompt)
        self.assertEqual(group.rooms_file.read_bytes(), saved)
        self.assertEqual(group.topic_overrides(self.source), kept)
        self.assertEqual(self.deletes("deleteMessages"), [])
        self.assertNotIn(self.source, self.groups[self.other_chat].chat_only_topics)
        self.assertIn(
            "menu:negative",
            str(self.messages[self.other_chat, other.panel]["reply_markup"]),
        )
        self.button(bob, "chat_mode:off:", user=self.bob)
        self.assertIn(
            "menu:negative", str(self.messages[self.chat, bob.panel]["reply_markup"])
        )
        self.assertEqual(group.topic_overrides(self.source), kept)
        self.jobs.assert_not_called()

    def test_workspace_routes_only_its_setting_controls(self):
        group = self.groups[self.chat]
        group.chat_only_topics.add(self.other_source)
        group.save_rooms()
        original = group.rooms_file.read_bytes()
        session = self.start()
        before = len(self.events)
        with (
            patch.object(bot, "TAG_WORKFLOW", bot.WORKFLOW),
            patch.object(group, "handle_image") as image_action,
        ):
            for text in (
                "a cat",
                "/topic_settings",
                "/start",
            ):
                self.say(text, thread=session.workspace)
            photo = self.make_message(self.chat, session.workspace, self.alice, 701)
            self.update(message={**photo, "photo": [{"file_id": "image"}]})
            self.update(
                message={
                    **photo,
                    "document": {"file_id": "image", "mime_type": "image/png"},
                }
            )
            for action in ("again", "again4", "hires", "original"):
                data = action + ":output.png"
                self.update(
                    callback_query={
                        "id": "image",
                        "from": {"id": self.alice},
                        "data": data,
                        "message": {
                            **photo,
                            "reply_markup": {
                                "inline_keyboard": [[{"callback_data": data}]]
                            },
                        },
                    }
                )
            image_action.assert_not_called()
            data = f"t:{self.chat:x}:{session.workspace:x}:chat_mode:on:0"
            self.update(
                callback_query={
                    "id": "mode",
                    "from": {"id": self.alice},
                    "data": data,
                    "message": {
                        **photo,
                        "reply_markup": {
                            "inline_keyboard": [[{"callback_data": data}]]
                        },
                    },
                }
            )
        self.jobs.assert_not_called()
        self.assertEqual(group.chat_only_topics, {self.other_source})
        self.assertEqual(group.rooms_file.read_bytes(), original)
        self.assertEqual(session.state, "waiting")
        self.assertTrue(
            all(method == "answerCallbackQuery" for method, _ in self.events[before:])
        )

    def test_repeat_replaces_only_successful_new_same_owner_and_source(self):
        first = self.start()
        self.say("/topic_settings", message_id=first.command)
        self.assertEqual(len(self.groups[self.chat].topic_sessions.sessions), 1)
        other_source = self.start(thread=self.other_source)
        other_user = self.start(user=self.bob)
        self.failures["sendMessage"] = [self.error(500)]
        failed_command = self.say("/topic_settings")
        self.assertNotIn(
            failed_command, [fields["message_id"] for fields in self.deletes()]
        )
        self.assertEqual(first.state, "waiting")
        replacement = self.start()
        self.assertEqual(replacement.state, "waiting")
        self.assertEqual(first.state, "closing")
        self.assertEqual(other_source.state, "waiting")
        self.assertEqual(other_user.state, "waiting")

    def test_missing_permissions_or_failed_delivery_falls_back_without_deleting_command(
        self,
    ):
        for manage, delete in ((False, True), (True, False)):
            self.manage, self.delete = manage, delete
            self.events.clear()
            command = self.say("/topic_settings")
            self.assertEqual(
                [method for method, _ in self.events[:2]],
                ["getChatMember", "sendMessage"],
            )
            self.assertEqual(
                self.events[1][1]["reply_parameters"]["message_id"], command
            )
            self.assertEqual(self.events[1][1]["message_thread_id"], self.source)
            self.assertNotIn(
                command, [fields["message_id"] for fields in self.deletes()]
            )
        self.manage, self.delete = True, True
        self.failures["createForumTopic"] = [self.error(403)]
        self.events.clear()
        command = self.say("/topic_settings")
        self.assertNotIn(command, [fields["message_id"] for fields in self.deletes()])
        self.assertEqual(self.deletes("deleteForumTopic"), [])
        self.failures["sendMessage"] = [None, self.error(503)]
        self.events.clear()
        command = self.say("/topic_settings")
        self.assertNotIn(command, [fields["message_id"] for fields in self.deletes()])
        self.assertEqual(len(self.deletes("deleteForumTopic")), 1)
        last_send = next(
            fields
            for method, fields in reversed(self.events)
            if method == "sendMessage"
        )
        self.assertEqual(last_send["reply_parameters"]["message_id"], command)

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

    def test_restart_does_not_delete_command_when_opening_was_incomplete(self):
        registry = self.groups[self.chat].topic_sessions
        partial = topic_sessions.TopicSession(
            self.source, 499, self.alice, 77, panel=78
        )
        registry.sessions[partial.workspace] = partial
        self.assertTrue(registry.save())
        self.groups[self.chat] = self.open_group(self.chat)
        self.groups[self.chat].topic_sessions.tick()
        self.assertEqual(self.deletes(), [])
        self.assertEqual(
            self.deletes("deleteForumTopic"),
            [{"chat_id": self.chat, "message_thread_id": 499}],
        )

    def test_return_link_retry_keeps_the_workspace_locked_until_grace_ends(self):
        session = self.start()
        self.button(session, "menu:negative")
        stale = self.messages[self.chat, session.panel]
        self.failures["editMessageText"] = [self.error(429, retry=60)]
        self.button(session, "close:")
        self.assertEqual(session.state, "returning")
        self.button(session, "clear:negative:", panel=stale)
        self.assertEqual(self.groups[self.chat].topic_overrides(self.source), {})
        self.clock.return_value += 59
        self.groups[self.chat] = self.open_group(self.chat)
        registry = self.groups[self.chat].topic_sessions
        registry.tick()
        self.assertEqual(registry.sessions[session.workspace].state, "returning")
        self.assertEqual(self.deletes("deleteForumTopic"), [])
        self.clock.return_value += 1
        registry.tick()
        self.assertEqual(registry.sessions[session.workspace].state, "closing")
        self.assertEqual(self.deletes("deleteForumTopic"), [])
        self.assertIn(
            "url",
            self.messages[self.chat, session.panel]["reply_markup"]["inline_keyboard"][
                0
            ][0],
        )
        self.clock.return_value += topic_sessions.RETURN_WINDOW
        registry.tick()
        self.assertEqual(
            self.deletes("deleteForumTopic")[-1]["message_thread_id"], session.workspace
        )

    def test_unwritable_ledger_keeps_user_command_and_removes_only_created_topic(self):
        with patch.object(Path, "replace", side_effect=PermissionError):
            command = self.say("/topic_settings")
        self.assertNotIn(command, [fields["message_id"] for fields in self.deletes()])
        self.assertEqual(
            self.deletes("deleteForumTopic"),
            [{"chat_id": self.chat, "message_thread_id": 401}],
        )
        fallback = next(
            fields
            for method, fields in reversed(self.events)
            if method == "sendMessage"
        )
        self.assertEqual(fallback["message_thread_id"], self.source)
        self.assertEqual(fallback["reply_parameters"]["message_id"], command)

    def test_restart_reloads_ledger_after_first_read_fails(self):
        session = self.start()
        self.button(session, "menu:negative")
        path = self.groups[self.chat].topic_sessions.path
        read_text = Path.read_text
        read_failed = False

        def fail_first(file, *args, **kwargs):
            nonlocal read_failed
            if file == path and not read_failed:
                read_failed = True
                raise PermissionError("temporary read failure")
            return read_text(file, *args, **kwargs)

        with patch.object(Path, "read_text", fail_first):
            self.groups[self.chat] = self.open_group(self.chat)
            registry = self.groups[self.chat].topic_sessions
            self.assertFalse(registry.available)
            registry.tick()
        self.assertTrue(registry.available)
        self.assertEqual(registry.sessions[session.workspace].state, "active")
        self.say("must not generate", thread=session.workspace)
        self.jobs.assert_not_called()
        self.button(session, "clear:negative:")
        self.assertEqual(
            self.groups[self.chat].topic_overrides(self.source), {"negative": ""}
        )

    def test_unreadable_ledger_blocks_unidentified_topic_routes_in_only_its_group(self):
        session = self.start()
        path = self.groups[self.chat].topic_sessions.path
        read_text = Path.read_text

        def forbid_ledger(file, *args, **kwargs):
            if file == path:
                raise PermissionError("ledger unavailable")
            return read_text(file, *args, **kwargs)

        self.events.clear()
        with (
            patch.object(Path, "read_text", forbid_ledger),
            patch.object(bot, "TAG_WORKFLOW", bot.WORKFLOW),
        ):
            self.groups[self.chat] = self.open_group(self.chat)
            group = self.groups[self.chat]
            with patch.object(group, "handle_image") as image_action:
                for thread in (session.workspace, self.source):
                    self.say("owl", thread=thread)
                    photo = self.make_message(self.chat, thread, self.alice, 701)
                    self.update(message={**photo, "photo": [{"file_id": "image"}]})
                    self.update(
                        callback_query={
                            "id": "photo",
                            "from": {"id": self.alice},
                            "data": "hires:output.png",
                            "message": {
                                **photo,
                                "reply_markup": {
                                    "inline_keyboard": [
                                        [{"callback_data": "hires:output.png"}]
                                    ]
                                },
                            },
                        }
                    )
                image_action.assert_not_called()
            self.jobs.assert_not_called()
            self.say("other group can still render", chat=self.other_chat)
            self.assertEqual(self.jobs.call_args.args[0]["chat_id"], self.other_chat)
            self.assertEqual(self.deletes(), [])
            self.assertEqual(self.deletes("deleteForumTopic"), [])
            self.assertFalse(group.topic_sessions.available)
        self.clock.return_value += topic_sessions.RETRY_DELAY
        group.topic_sessions.tick()
        self.assertIn(session.workspace, group.topic_sessions.sessions)

    def test_valid_settings_activity_renews_only_its_own_idle_deadline(self):
        alice = self.start()
        bob = self.start(user=self.bob)
        self.button(alice, "menu:negative")
        self.button(bob, "menu:negative", user=self.bob)
        bob_deadline = bob.deadline
        stale = self.messages[self.chat, alice.panel]

        self.clock.return_value += 60
        self.button(alice, "clear:negative:")
        renewed = self.clock.return_value + topic_sessions.IDLE_WINDOW
        self.assertEqual(alice.deadline, renewed)
        self.assertEqual(bob.deadline, bob_deadline)

        self.clock.return_value += 40
        self.button(alice, "clear:negative:", panel=stale)
        self.button(alice, "ask:negative", panel=stale)
        self.button(alice, "ask:negative", user=self.bob)
        bad_menu = f"s:{self.chat:x}:{alice.workspace:x}:menu:nonexistent"
        panel = {
            **self.messages[self.chat, alice.panel],
            "reply_markup": {"inline_keyboard": [[{"callback_data": bad_menu}]]},
        }
        self.button(alice, "menu:nonexistent", panel=panel)
        self.say("ordinary text", thread=alice.workspace)
        self.assertEqual(alice.deadline, renewed)
        self.assertEqual(bob.deadline, bob_deadline)
        self.jobs.assert_not_called()

        self.button(alice, "menu:main")
        self.button(alice, "ask:Steps")
        prompt = self.next_message
        renewed = alice.deadline
        self.clock.return_value += 30
        self.say("151", thread=alice.workspace, prompt=prompt)
        self.say("42", thread=alice.workspace, user=self.bob, prompt=prompt)
        self.say("42", thread=self.source, prompt=prompt)
        self.assertEqual(alice.deadline, renewed)
        self.say("42", thread=alice.workspace, prompt=prompt)
        renewed = self.clock.return_value + topic_sessions.IDLE_WINDOW
        self.assertEqual(alice.deadline, renewed)
        self.assertEqual(bob.deadline, bob_deadline)

        self.clock.return_value = bob_deadline
        self.groups[self.chat] = self.open_group(self.chat)
        group = self.groups[self.chat]
        registry = group.topic_sessions
        registry.tick()
        self.assertEqual(
            self.deletes("deleteForumTopic"),
            [{"chat_id": self.chat, "message_thread_id": bob.workspace}],
        )
        self.assertEqual(registry.sessions[alice.workspace].deadline, renewed)
        before = group.rooms_file.read_bytes()
        self.clock.return_value = renewed
        self.button(alice, "direct:on:")
        registry.tick()
        self.assertEqual(
            self.deletes("deleteForumTopic")[-1]["message_thread_id"], alice.workspace
        )
        self.assertEqual(group.rooms_file.read_bytes(), before)
        self.assertEqual(
            group.topic_overrides(self.source), {"negative": "", "steps": 42}
        )

    def test_idle_expiration_during_input_authorization_prevents_write(self):
        session = self.start()
        self.button(session, "ask:Steps")
        prompt = self.next_message
        group = self.groups[self.chat]
        before = group.rooms_file.read_bytes()
        deadline = session.deadline
        self.clock.return_value = deadline - 1
        original_request = self.request

        def slow_authorization(url, fields=None, **kwargs):
            if url.endswith("/getChatMember"):
                self.clock.return_value += 2
            return original_request(url, fields, **kwargs)

        self.network.side_effect = slow_authorization
        self.say("38", thread=session.workspace, prompt=prompt)
        self.assertEqual(group.rooms_file.read_bytes(), before)
        self.assertEqual(session.deadline, deadline)
        group.topic_sessions.tick()
        self.assertTrue(session.workspace_deleted)
        self.jobs.assert_not_called()


if __name__ == "__main__":
    unittest.main()
