"""Exercise the Channel feature through the normal poll and dispatcher with fake Telegram."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch

from app.chat import updates
from app.chat.bot import Bot
from app.chat.commands import queue_commands
from app.chat.jobs_topic import queue_reference
from app.comfy import state
from app.messaging.topic_sessions import forum_message_link, private_message_link
from app.setup.telegram_setup import TelegramSetup
from app.storage.files import write_json
from app.translations import CATALOGS, translate
from tests.test_channel_access import (
    APPLICANT,
    BOT,
    CHANNEL as AUTH_CHANNEL,
    OWNER,
    FakeTelegram,
    membership,
    user,
)
from tests.test_jobs_channel import CHANNEL, ChannelSession, urls
from tests.test_jobs_topic import A, B
from tests.test_saved_jobs import error, workflow
from tests.workflows import filled_example


class IntegratedSession(ChannelSession):
    def __init__(self, root):
        super().__init__(root)
        self.authority = FakeTelegram()
        self.authority.chats[CHANNEL] = {"id": CHANNEL, "type": "channel"}
        self.authority.members[CHANNEL, BOT] = self.authority.members[
            AUTH_CHANNEL, BOT
        ].copy()
        self.authority.links[CHANNEL] = self.authority.links[AUTH_CHANNEL]
        for chat in (A, B):
            self.authority.chats[chat] = {
                "id": chat,
                "type": "supergroup",
                "is_forum": True,
            }
            self.authority.members[chat, BOT] = membership(
                BOT,
                "administrator",
                bot=True,
                can_manage_topics=True,
                can_delete_messages=True,
            )
            self.authority.members[chat, OWNER] = membership(OWNER, "creator")
            self.authority.members[chat, APPLICANT] = membership(APPLICANT, "left")
        self.subscriptions = []

    def request(self, api, method, fields, timeout=30, **kwargs):
        if (
            fields.get("chat_id") in (A, B)
            and method in ("getChat", "getChatMember")
            and not kwargs.get("background")
        ):
            return self.authority.request(method, fields, timeout=5, background=True)
        if kwargs.get("background") and method in (
            "getMe",
            "getChat",
            "getChatMember",
            "createChatInviteLink",
            "editChatInviteLink",
            "approveChatJoinRequest",
            "declineChatJoinRequest",
        ):
            return self.authority.request(
                method, fields, timeout=timeout, background=True
            )
        if method == "getUpdates" and "allowed_updates" in fields:
            self.subscriptions.append(fields["allowed_updates"])
        return super().request(api, method, fields, timeout=timeout, **kwargs)

    def private(self, **fields):
        message = self.forum.add(
            OWNER,
            None,
            sender=OWNER,
            chat={"id": OWNER, "type": "private"},
            date=1,
            **fields,
        )
        return self.update(message=message)

    def update(self, **payload):
        self.forum.next_id += 1
        return {"update_id": self.forum.next_id, **payload}

    def press(self, message, data):
        if message["chat"]["id"] == OWNER:
            message = {**message, "chat": {"id": OWNER, "type": "private"}}
        return self.update(
            callback_query={
                "id": "fixture-press",
                "from": user(OWNER),
                "message": message,
                "data": data,
            }
        )


class ChannelIntegrationTest(unittest.TestCase):
    def test_private_setup_activation_permissions_application_and_restart(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        session = IntegratedSession(root)
        session.settings(A)
        write_json(root / f"rooms.{B}.json", {"initialized": False, "language": "en"})
        write_json(root / "owner.local.json", {"owner_id": OWNER})
        write_json(
            root / "owner-language.local.json", {"owner_id": OWNER, "language": "en"}
        )
        session.members[B] = "administrator"
        template = filled_example(root)
        url = session.authority.links[CHANNEL]["invite_link"]
        gate = threading.Event()
        self.addCleanup(gate.set)
        captured = {}
        known = {}
        activate = session.send_prompt(B, 1, "/start")

        def ready_setup(setup, group, message, reply, **kwargs):
            # The fixture skips installation but keeps the real activation and completion hooks.
            setup.finish_activation(setup.request_of(group, message, reply))

        def dispatch(update, groups, *args):
            captured.update(groups)
            if update.get("message") is ordinary["message"]:
                groups[A].renderer.submit(gate.wait, 15)
            return updates.handle_update(update, groups, *args)

        def labelled(chat, text):
            return next(
                (
                    post
                    for (cid, _), post in session.forum.messages.copy().items()
                    if cid == chat
                    and post.get("text") == text
                    and post["from"]["is_bot"]
                ),
                None,
            )

        def control(chat):
            return labelled(chat, translate("en", "jobs_topic_invite"))

        def owner_entry():
            for (chat, _), post in session.forum.messages.copy().items():
                if chat != OWNER:
                    continue
                for row in post.get("reply_markup", {}).get("inline_keyboard", []):
                    for button in row:
                        if (
                            button.get("text") == translate("en", "channel_setup_entry")
                            and "callback_data" in button
                        ):
                            return post, button["callback_data"]

        def until(check):
            for _ in range(500):
                if check():
                    return
                time.sleep(0.01)
                yield []
            self.fail("Integrated poll did not reach the expected state")

        def rights(chat):
            return session.update(
                my_chat_member={
                    "chat": session.authority.chats[chat],
                    "from": user(OWNER),
                    "old_chat_member": membership(BOT, "administrator", bot=True),
                    "new_chat_member": membership(BOT, "administrator", bot=True),
                    "date": 1,
                }
            )

        def application():
            return session.update(
                chat_join_request={
                    "chat": {"id": CHANNEL, "type": "channel"},
                    "from": user(APPLICANT),
                    "invite_link": session.authority.links[CHANNEL],
                }
            )

        ordinary = session.send_prompt(A, 11, "ordinary fixture")
        photo = session.forum.add(
            B,
            12,
            photo=[{"file_id": "fixture"}],
            reply_markup={
                "inline_keyboard": [
                    [{"text": "Again", "callback_data": "again:fixture.png"}]
                ]
            },
        )
        replay = session.press(photo, "again:fixture.png")
        unrelated = session.forum.add(
            A, None, sender=7, forum_topic_created={"name": "Jobs"}
        )
        graph = workflow(800)
        graph["1"]["inputs"]["negative"] = ["4", 0]
        graph["4"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "negative fixture"},
        }

        def initial():
            yield [session.private(text="/start")]
            self.assertIsNotNone(owner_entry())
            self.assertIsNone(labelled(OWNER, translate("en", "channel_setup_offer")))
            yield [activate]
            yield from until(
                lambda: labelled(OWNER, translate("en", "channel_setup_offer"))
            )
            notice = labelled(OWNER, translate("en", "channel_setup_offer"))
            self.assertEqual(
                notice["reply_markup"]["inline_keyboard"][0][0]["url"],
                "https://t.me/fixture_bot?start=channel-setup",
            )
            yield [session.private(text="/start channel-setup")]
            confirmation = labelled(OWNER, translate("en", "channel_setup_confirm"))
            confirm = confirmation["reply_markup"]["inline_keyboard"][0][0][
                "callback_data"
            ]
            yield [session.press(confirmation, confirm)]
            keyboard = labelled(OWNER, translate("en", "channel_setup_picker"))
            request = keyboard["reply_markup"]["keyboard"][0][0]["request_chat"]
            self.assertTrue(request["chat_is_channel"])
            self.assertFalse(request["chat_has_username"])
            yield [
                session.private(
                    chat_shared={
                        "request_id": request["request_id"],
                        "chat_id": CHANNEL,
                    }
                )
            ]
            yield from until(
                lambda: labelled(OWNER, translate("en", "channel_setup_saved"))
            )
            yield [
                session.update(message=ordinary["message"]),
                session.update(callback_query=replay["callback_query"]),
            ]
            yield from until(
                lambda: len(session.posts()) == 2
                and all(map(urls, session.posts()))
                and control(A)
                and control(B)
                and all(
                    urls(session.forum.messages[post["chat"]["id"], post["message_id"]])
                    for post in (
                        session.progress_for(ordinary),
                        session.progress_for({"message": photo}),
                    )
                )
            )
            self.assertEqual([urls(control(A)), urls(control(B))], [[url], [url]])
            self.assertNotEqual(session.topics[A], unrelated["message_id"])
            self.assertIn((A, unrelated["message_id"]), session.forum.messages)
            progresses = [
                session.progress_for(ordinary),
                session.progress_for({"message": photo}),
            ]
            self.assertEqual(progresses[0]["message_id"], progresses[1]["message_id"])
            for progress, post in zip(progresses, session.posts()):
                chat, thread, number = (
                    progress["chat"]["id"],
                    progress["message_thread_id"],
                    progress["message_id"],
                )
                self.assertEqual(urls(post), [forum_message_link(chat, thread, number)])
                self.assertEqual(
                    urls(progress), [private_message_link(CHANNEL, post["message_id"])]
                )
                controls = progress["reply_markup"]["inline_keyboard"][0]
                self.assertTrue(controls[0]["callback_data"].startswith("cover:"))
                job = controls[1]["callback_data"].removeprefix("cancel:")
                self.assertEqual(post["text"].split()[-1], queue_reference(job))
                known[chat] = post["message_id"]

            session.authority.chats[CHANNEL]["username"] = "fixture_public"
            yield [rights(CHANNEL)]
            yield from until(
                lambda: not control(A)
                and not control(B)
                and not any(map(urls, progresses))
            )
            session.authority.chats[CHANNEL].pop("username")
            yield [rights(CHANNEL)]
            yield from until(
                lambda: control(A) and control(B) and all(map(urls, progresses))
            )
            self.assertEqual(
                [post["message_id"] for post in session.posts()], list(known.values())
            )

            session.authority.members[B, BOT]["status"] = "member"
            yield [rights(B)]
            yield from until(lambda: not control(B) and not urls(progresses[1]))
            self.assertEqual(urls(control(A)), [url])
            session.authority.members[B, BOT]["status"] = "administrator"
            yield [rights(B)]
            yield from until(lambda: control(B) and bool(urls(progresses[1])))
            self.assertEqual(urls(control(B)), [url])
            known[B] = session.posts()[1]["message_id"]

            for group in (A, B):
                session.authority.members[group, APPLICANT] = membership(
                    APPLICANT, "member"
                )
                previous = len(session.authority.decisions)
                yield [application()]
                yield from until(
                    lambda: len(session.authority.decisions) == previous + 1
                )
                self.assertEqual(
                    session.authority.decisions[-1][0], "approveChatJoinRequest"
                )
                session.authority.members[group, APPLICANT] = membership(
                    APPLICANT, "left"
                )
            yield [application()]
            yield from until(lambda: len(session.authority.decisions) == 3)
            self.assertEqual(
                session.authority.decisions[-1][0], "declineChatJoinRequest"
            )

            looked_up = threading.Event()

            def unavailable(method, fields):
                if method == "getChat" and fields.get("chat_id") == B:
                    looked_up.set()
                    raise error(503, "fixture lookup unavailable")

            session.authority.before = unavailable
            yield [application()]
            yield from until(looked_up.is_set)
            self.assertEqual(len(session.authority.decisions), 3)
            session.authority.before = lambda *_: None
            try:
                session.stop()
            finally:
                gate.set()
            yield []

        def resumed():
            yield from until(
                lambda: control(A) and control(B) and len(session.posts()) == 2
            )
            self.assertEqual(
                [post["message_id"] for post in session.posts()], list(known.values())
            )
            self.assertEqual([urls(control(A)), urls(control(B))], [[url], [url]])
            self.assertEqual(
                sum(
                    post.get("text") == translate("en", "channel_setup_offer")
                    for (chat, _), post in session.forum.messages.copy().items()
                    if chat == OWNER
                ),
                1,
            )
            yield []
            yield from until(lambda: len(session.receipts) == 2 and not session.posts())
            session.stop()
            yield []

        def run(steps):
            script = iter(steps)
            session.deadline = time.monotonic() + 25

            def poll(fields):
                value = next(script, None)
                return [] if value is None else value

            session.on_poll = poll
            session.poll(dispatch=dispatch)

        with (
            patch.object(state, "WORKFLOW", template),
            patch.object(state, "TAG_WORKFLOW", root / "absent-tagger.json"),
            patch.object(TelegramSetup, "begin", ready_setup),
            patch.object(Bot, "open_rooms"),
            patch.object(Bot, "image_file", return_value=root / "fixture.png"),
            patch(
                "app.chat.bot.jobs.load_graph_with_base",
                return_value=(graph, {}, False),
            ),
        ):
            try:
                run(initial())
                run(resumed())
            finally:
                gate.set()
        self.assertTrue(
            all("chat_join_request" in scope for scope in session.subscriptions)
        )

    def test_command_menu_excludes_jobs_in_both_scopes_and_all_locales(self):
        for language in CATALOGS:
            for chat in (None, A):
                commands = SimpleQueue()
                queue_commands(commands, language, chat)
                method, payload = commands.get_nowait()
                self.assertEqual(method, "setMyCommands")
                self.assertEqual(
                    payload["scope"]["type"], "chat" if chat else "all_group_chats"
                )
                self.assertEqual(
                    [entry["command"] for entry in payload["commands"]],
                    [
                        "start",
                        "topic_settings",
                        "help",
                    ],
                )
