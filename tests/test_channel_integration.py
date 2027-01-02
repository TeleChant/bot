"""Exercise the Channel feature through the normal poll and dispatcher with fake Telegram."""

import io
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from queue import SimpleQueue
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import Mock
from unittest.mock import patch

from app.chat import updates
from app.chat.bot import Bot
from app.chat.channel_access import ChannelAccess
from app.chat.channel_runtime import ChannelRuntime
from app.chat.commands import queue_commands
from app.chat.panels import STATUS
from app.chat.jobs_topic import (
    Card,
    JobsTopics,
    RetryDisplay,
    queue_reference,
    read_index,
)
from app.comfy import state
from app.messaging.errors import RequestNotSent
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
    link,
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
        self.offer_attempts = 0

    def request(self, api, method, fields, timeout=30, **kwargs):
        if method == "sendMessage" and fields.get("text") == translate(
            "en", "channel_setup_offer"
        ):
            self.offer_attempts += 1
            if self.offer_attempts == 1:
                raise RequestNotSent("fixture: definitely not sent")
            result = super().request(api, method, fields, timeout=timeout, **kwargs)
            if self.offer_attempts == 2:
                raise TimeoutError("fixture: accepted with a lost response")
            return result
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
    def test_rate_limited_offer_waits_until_saved_deadline_across_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            now = 100
            attempts = []

            def request(api, method, fields, **_):
                self.assertEqual(method, "sendMessage")
                attempts.append(now)
                if len(attempts) == 1:
                    raise HTTPError(
                        api,
                        429,
                        "Too Many Requests",
                        {},
                        io.BytesIO(
                            b'{"description":"Too Many Requests","parameters":{"retry_after":17}}'
                        ),
                    )
                return {"result": {"message_id": 123}}

            def submit(work, *args):
                future = Future()
                future.set_result(work(*args))
                return future

            def runtime():
                return ChannelRuntime(
                    "https://telegram.test",
                    Path(folder),
                    request,
                    {"id": BOT, "username": "fixture_bot"},
                    {},
                    SimpleNamespace(
                        owner=OWNER,
                        is_owner=lambda actor: actor == OWNER,
                        languages=SimpleNamespace(selected=lambda _: "en"),
                    ),
                    Mock(),
                    Mock(),
                    Mock(),
                    SimpleNamespace(submit=submit),
                )

            with (
                patch("app.chat.channel_runtime.time", side_effect=lambda: now),
                patch("app.chat.channel_runtime.monotonic", side_effect=lambda: now),
            ):
                initial = runtime()
                initial.tick()
                self.assertEqual(attempts, [])
                initial.offer()
                initial.tick()
                self.assertTrue(initial.pending_offer.exists())
                self.assertFalse(initial.offer_record.exists())
                now = 110
                restarted = runtime()
                restarted.tick()
                restarted.tick()
                now = 116
                restarted.tick()
                self.assertEqual(attempts, [100])
                now = 117
                restarted.tick()
                self.assertEqual(attempts, [100, 117])
                self.assertFalse(restarted.pending_offer.exists())
                runtime().tick()
                self.assertEqual(attempts, [100, 117])

    def test_offer_pending_only_from_activation_and_definite_failure_retries_on_restart(
        self,
    ):
        with tempfile.TemporaryDirectory() as folder:
            notices = []
            fail = True

            def request(api, method, fields, **_):
                self.assertEqual(method, "sendMessage")
                notices.append(fields)
                if fail:
                    raise RequestNotSent
                return {"result": {"message_id": 123}}

            def submit(work, *args):
                future = Future()
                future.set_result(work(*args))
                return future

            def runtime():
                return ChannelRuntime(
                    "https://telegram.test",
                    Path(folder),
                    request,
                    {"id": BOT, "username": "fixture_bot"},
                    {
                        A: SimpleNamespace(initialized=True),
                        B: SimpleNamespace(initialized=True),
                    },
                    SimpleNamespace(
                        owner=OWNER,
                        is_owner=lambda actor: actor == OWNER,
                        languages=SimpleNamespace(selected=lambda _: "en"),
                    ),
                    Mock(),
                    Mock(),
                    Mock(),
                    SimpleNamespace(submit=submit),
                )

            initial = runtime()
            initial.tick()
            self.assertEqual(notices, [])
            initial.offer()
            initial.tick()
            self.assertTrue(initial.pending_offer.is_file())
            self.assertFalse(initial.offer_record.exists())
            fail = False
            restarted = runtime()
            restarted.tick()
            self.assertEqual(notices[0], notices[1])
            self.assertEqual(len(notices), 2)
            runtime().tick()
            self.assertEqual(len(notices), 2)

    def seed_status(self, session, chat, *, initialized=True, thread=None):
        post = session.forum.add(chat, thread, text=translate("en", "offline"))
        number = post["message_id"]
        write_json(
            session.root / f"rooms.{chat}.json",
            {
                "initialized": initialized,
                "language": "en",
                "rooms": {STATUS: {"thread": thread}},
                "panel_messages": [[thread, "status", [number]]],
            },
        )
        return post

    def test_private_setup_activation_permissions_application_and_restart(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        session = IntegratedSession(root)
        panels = {
            A: self.seed_status(session, A),
            B: self.seed_status(session, B, initialized=False),
        }
        legacy_status = session.forum.add(A, 13, text="legacy status")
        rooms = root / f"rooms.{A}.json"
        saved = json.loads(rooms.read_text())
        saved["panel_messages"].append([13, "status", [legacy_status["message_id"]]])
        write_json(rooms, saved)
        write_json(root / "owner.local.json", {"owner_id": OWNER})
        write_json(
            root / "owner-language.local.json", {"owner_id": OWNER, "language": "en"}
        )
        session.members[B] = "administrator"
        template = filled_example(root)
        url = session.authority.links[CHANNEL]["invite_link"]
        gate = threading.Event()
        self.addCleanup(gate.set)
        known = {}
        reconciled = set()
        activate = session.send_prompt(B, 1, "/start")
        reconcile = JobsTopics.reconcile

        def observe(topics, group, index):
            chat = group.chat_id
            with topics.changed:
                numbers = {
                    (chat, card.progress.message_id)
                    for card in topics.cards.get(chat, {}).values()
                }
            reconcile(topics, group, index)
            reconciled.update(numbers)

        def ready_setup(setup, group, message, reply, **kwargs):
            # The fixture skips installation but keeps the real activation and completion hooks.
            setup.finish_activation(setup.request_of(group, message, reply))

        def dispatch(update, groups, *args):
            if update.get("message") is legacy[0]["message"]:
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

        def panel(chat):
            return session.forum.messages[chat, panels[chat]["message_id"]]

        def control(chat):
            post = panel(chat)
            return post if urls(post) else None

        host_keyboard = [
            [
                {"text": translate("en", "power_on"), "callback_data": "power:on"},
                {"text": translate("en", "power_off"), "callback_data": "power:off"},
            ],
            [{"text": translate("en", "refresh"), "callback_data": "power:refresh"}],
        ]
        powers = []
        handle_power = Bot.handle_power

        def power(group, value):
            powers.append((group.chat_id, value))
            if value == "refresh":
                handle_power(group, value)

        def cancel(progress):
            button = progress["reply_markup"]["inline_keyboard"][0][1]
            self.assertTrue(button["callback_data"].startswith("cancel:"))
            return session.press(progress, button["callback_data"])

        def group_sends():
            return session.creates.count(("sendMessage", A)) + session.creates.count(
                ("sendMessage", B)
            )

        def assert_panel_links():
            for chat in (A, B):
                post = panel(chat)
                self.assertNotIn("message_thread_id", post)
                self.assertEqual(
                    post["reply_markup"]["inline_keyboard"],
                    [
                        *host_keyboard,
                        [{"text": translate("en", "jobs_topic_apply"), "url": url}],
                    ],
                )
                self.assertFalse(session.posts(chat))
            self.assertFalse(urls(legacy_status))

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

        legacy = [session.send_prompt(chat, 11, "before binding") for chat in (A, B)]
        ordinary = session.send_prompt(A, 11, "ordinary fixture")
        without_destination = session.send_prompt(A, 11, "destination unavailable")
        without_source = session.send_prompt(B, 12, "source unavailable")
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
        session.topics[A] = 970
        old_invitation = session.forum.add(A, 970, text="legacy invitation")
        unrelated_history = session.forum.add(A, 970, sender=7, text="history")
        write_json(
            root / f"jobs-topic.{A}.local.json",
            {
                "chat_id": A,
                "thread": 970,
                "jobs": {},
                "invitation": old_invitation["message_id"],
            },
        )
        graph = workflow(800)
        graph["1"]["inputs"]["negative"] = ["4", 0]
        graph["4"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "negative fixture"},
        }

        def initial():
            nonlocal url
            yield [session.private(text="/start")]
            self.assertIsNotNone(owner_entry())
            self.assertIsNone(labelled(OWNER, translate("en", "channel_setup_offer")))
            yield [activate]
            panels[B] = max(
                (
                    post
                    for (chat, _), post in session.forum.messages.copy().items()
                    if chat == B
                    and any(
                        button.get("callback_data") == "power:refresh"
                        for row in post.get("reply_markup", {}).get(
                            "inline_keyboard", []
                        )
                        for button in row
                    )
                ),
                key=lambda post: post["message_id"],
                default=panels[B],
            )
            yield from until(
                lambda: labelled(OWNER, translate("en", "channel_setup_offer"))
            )
            notice = labelled(OWNER, translate("en", "channel_setup_offer"))
            self.assertEqual(
                notice["reply_markup"]["inline_keyboard"][0][0]["url"],
                "https://t.me/fixture_bot?start=channel-setup",
            )
            yield [session.update(message=job["message"]) for job in legacy]
            yield from until(
                lambda: len(session.posts(A)) == 1
                and len(session.posts(B)) == 2
                and urls(session.posts(A)[0])
                and urls(session.posts(B)[-1])
            )
            self.assertEqual(
                session.texts(B)[0], translate("en", "jobs_topic_wait", count=1)
            )
            self.assertFalse(session.posts())
            self.assertIn((A, old_invitation["message_id"]), session.forum.deleted)
            self.assertIn((A, unrelated_history["message_id"]), session.forum.messages)
            legacy_posts = {chat: session.posts(chat) for chat in (A, B)}
            sends_before_binding = group_sends()
            self.assertFalse(control(A) or control(B))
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
            yield from until(
                lambda: control(A)
                and control(B)
                and len(session.posts()) == 2
                and all(map(urls, session.posts()))
                and all(urls(session.progress_for(job)) for job in legacy)
            )
            for chat in (A, B):
                self.assertEqual(session.posts(chat), legacy_posts[chat])
            self.assertEqual(group_sends(), sends_before_binding)
            yield [cancel(session.progress_for(job)) for job in legacy]
            yield from until(
                lambda: not session.posts()
                and all(
                    (chat, post["message_id"]) in session.forum.deleted
                    for chat, posts in legacy_posts.items()
                    for post in posts
                )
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
            assert_panel_links()
            self.assertEqual(group_sends(), sends_before_binding)
            non_owner = session.press(panel(A), "power:off")
            non_owner["callback_query"]["from"] = user(APPLICANT)
            refresh = session.press(panel(B), "power:refresh")
            refresh["callback_query"]["from"] = user(APPLICANT)
            yield [
                non_owner,
                session.press(panel(A), "power:on"),
                session.press(panel(A), "power:off"),
                refresh,
            ]
            self.assertEqual(powers, [(A, "on"), (A, "off"), (B, "refresh")])
            self.assertIn(
                translate("en", "power_owner_only"),
                [
                    fields.get("text")
                    for method, fields in session.requests
                    if method == "answerCallbackQuery"
                ],
            )
            assert_panel_links()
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

            status_texts = [panel(chat)["text"] for chat in (A, B)]
            session.authority.chats[CHANNEL]["username"] = "fixture_public"
            yield [rights(CHANNEL)]
            yield from until(
                lambda: not control(A)
                and not control(B)
                and not any(map(urls, progresses))
            )
            self.assertEqual([panel(chat)["text"] for chat in (A, B)], status_texts)
            for chat in (A, B):
                self.assertEqual(
                    panel(chat)["reply_markup"]["inline_keyboard"], host_keyboard
                )
            sends = group_sends()
            yield [session.update(message=without_destination["message"])]
            pending = session.progress_for(without_destination)
            yield from until(lambda: (A, pending["message_id"]) in reconciled)
            self.assertEqual(group_sends(), sends)
            self.assertFalse(session.posts(A) or session.posts(B))
            yield [cancel(pending)]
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
            sends = group_sends()
            yield [session.update(message=without_source["message"])]
            pending = session.progress_for(without_source)
            yield from until(lambda: (B, pending["message_id"]) in reconciled)
            self.assertEqual(group_sends(), sends)
            self.assertFalse(session.posts(B))
            yield [cancel(pending)]
            session.authority.members[B, BOT]["status"] = "administrator"
            yield [rights(B)]
            yield from until(lambda: control(B) and bool(urls(progresses[1])))
            self.assertEqual(urls(control(B)), [url])
            known[B] = session.posts()[1]["message_id"]

            retired_application = application()
            retired_url = url
            url = "https://t.me/+rotated_in_owner_picker"

            def revoked(method, fields):
                if (
                    method == "editChatInviteLink"
                    and fields["invite_link"] == retired_url
                ):
                    raise error(400, "Bad Request: INVITE_HASH_INVALID")

            session.authority.links[CHANNEL] = link(url)
            session.authority.before = revoked
            yield [session.private(text="/start channel-setup")]
            confirmation = labelled(OWNER, translate("en", "channel_setup_confirm"))
            confirm = confirmation["reply_markup"]["inline_keyboard"][0][0][
                "callback_data"
            ]
            yield [session.press(confirmation, confirm)]
            keyboard = labelled(OWNER, translate("en", "channel_setup_picker"))
            request = keyboard["reply_markup"]["keyboard"][0][0]["request_chat"]
            yield [
                session.private(
                    chat_shared={
                        "request_id": request["request_id"],
                        "chat_id": CHANNEL,
                    }
                )
            ]
            yield from until(
                lambda: all(
                    control(chat) and urls(control(chat)) == [url] for chat in (A, B)
                )
            )
            yield [retired_application]
            self.assertEqual(session.authority.decisions, [])
            session.authority.before = lambda *_: None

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
            assert_panel_links()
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
            assert_panel_links()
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
            patch.object(Bot, "handle_power", power),
            patch("app.chat.bot.panels.comfy_queue", return_value=None),
            patch.object(state, "desktop_mode", return_value=False),
            patch.object(JobsTopics, "reconcile", observe),
            patch("app.chat.channel_runtime.OFFER_RETRY_INTERVAL", 0.05),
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
        self.assertEqual(session.offer_attempts, 2)

    def test_replay_uses_persisted_binding_before_destination_verifies(self):
        for mode in ("bound", "absent", "unreadable"):
            bound = mode != "absent"
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                session = IntegratedSession(root)
                write_json(root / "owner.local.json", {"owner_id": OWNER})
                if bound:
                    access = ChannelAccess(
                        root,
                        BOT,
                        session.authority.request,
                        lambda actor: actor == OWNER,
                    )
                    self.assertIsNotNone(access.bind(OWNER, CHANNEL))
                if mode == "bound":
                    session.authority.chats[CHANNEL]["username"] = "fixture_unavailable"
                read = Path.read_text
                failed_reads = []
                readable = threading.Event()

                def read_binding(path, *args, **kwargs):
                    if (
                        mode == "unreadable"
                        and path.name == f"channel-binding.{BOT}.local.json"
                        and not readable.is_set()
                    ):
                        failed_reads.append(path)
                        raise PermissionError("fixture binding temporarily unreadable")
                    return read(path, *args, **kwargs)

                for chat in (A, B):
                    session.settings(chat)
                    progress = session.forum.add(chat, 11)
                    session.seed(progress["message_id"], group=chat).save(
                        progress_id=progress["message_id"]
                    )
                session.topics[A] = 970
                write_json(
                    root / f"jobs-topic.{A}.local.json",
                    {"chat_id": A, "thread": 970, "jobs": {}},
                )
                prompt = session.send_prompt(A, 11, "queue after binding recovery")
                gate = threading.Event()

                def dispatch(update, groups, *args):
                    if update is prompt:
                        groups[A].renderer.submit(gate.wait, 10)
                    return updates.handle_update(update, groups, *args)

                session.on_render = lambda _: gate.wait(10)
                checked = {chat: threading.Event() for chat in (A, B)}
                reconcile = JobsTopics.reconcile

                def observe(topics, group, index):
                    reconcile(topics, group, index)
                    checked[group.chat_id].set()

                def steps():
                    for event in checked.values():
                        self.assertTrue(event.wait(5))
                    self.assertFalse(session.posts())
                    if bound:
                        self.assertEqual(session.creates, [])
                        self.assertFalse(session.posts(A) or session.posts(B))
                    else:
                        for chat in (A, B):
                            self.assertEqual(len(session.posts(chat)), 1)
                            self.assertTrue(urls(session.posts(chat)[0]))
                    if mode == "unreadable":
                        for _ in range(200):
                            self.assertEqual(session.creates, [])
                            self.assertFalse(
                                session.posts(A) or session.posts(B) or session.posts()
                            )
                            if len(failed_reads) >= 3:
                                break
                            time.sleep(0.01)
                            yield []
                        self.assertGreaterEqual(len(failed_reads), 3)
                        readable.set()
                        yield [prompt]
                        progress = session.progress_for(prompt)
                        expected = forum_message_link(A, 11, progress["message_id"])
                        for _ in range(500):
                            if any(
                                urls(post) == [expected] for post in session.posts()
                            ):
                                break
                            time.sleep(0.01)
                            yield []
                        self.assertIn(
                            [expected], [urls(post) for post in session.posts()]
                        )
                        self.assertFalse(session.posts(A) or session.posts(B))
                        self.assertTrue(
                            all(chat == CHANNEL for _, chat in session.creates)
                        )
                    session.stop()
                    gate.set()
                    yield []

                script = steps()
                session.on_poll = lambda fields: next(script, [])
                template = filled_example(root)
                try:
                    with (
                        patch.object(state, "WORKFLOW", template),
                        patch.object(
                            state, "TAG_WORKFLOW", root / "absent-tagger.json"
                        ),
                        patch.object(JobsTopics, "reconcile", observe),
                        patch.object(Path, "read_text", read_binding),
                        patch("app.chat.channel_runtime.REFRESH_INTERVAL", 0.05),
                    ):
                        session.poll(dispatch=dispatch)
                finally:
                    gate.set()

    def test_first_publication_in_flight_at_binding(self):
        for binding_during in ("send", "unknown send", "edit"):
            with (
                self.subTest(binding_during=binding_during),
                tempfile.TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                session = IntegratedSession(root)
                session.topics[A] = 970
                access = ChannelAccess(
                    root, BOT, session.authority.request, lambda actor: actor == OWNER
                )
                topics = JobsTopics(
                    "https://telegram.test",
                    root,
                    session.request,
                    current_binding=lambda: access.binding,
                )
                group = SimpleNamespace(
                    chat_id=A,
                    topic_names={},
                    tr=lambda key, **fields: translate("en", key, **fields),
                )
                job_id = "a" * 32
                progress = SimpleNamespace(
                    thread_id=11, message_id=700, display_missing_id=None
                )
                topics.cards[A] = {job_id: Card(progress, "fixture text", True, 0)}
                index = {"chat_id": A, "thread": 970, "jobs": {}}
                populated = []

                def activate_during_request(method, fields):
                    if method == "sendMessage" and binding_during != "edit":
                        result = session.forum(
                            "https://telegram.test/sendMessage", fields
                        )
                        self.assertIsNotNone(access.bind(OWNER, CHANNEL))
                        if binding_during == "unknown send":
                            raise TimeoutError
                        return result
                    if method == "editMessageText" and binding_during == "edit":
                        self.assertEqual(session.texts(A), ["Jobs"])
                        self.assertIsNotNone(access.bind(OWNER, CHANNEL))
                        result = session.forum(
                            "https://telegram.test/editMessageText", fields
                        )
                        populated.append(fields["message_id"])
                        return result

                session.topic_request = activate_during_request
                if binding_during == "unknown send":
                    with self.assertRaises(TimeoutError):
                        topics.reconcile(group, index)
                else:
                    topics.reconcile(group, index)
                if binding_during == "edit":
                    self.assertEqual(len(populated), 1)
                    self.assertEqual(session.forum.deleted, {(A, populated[0])})
                    self.assertFalse(session.posts(A))
                else:
                    self.assertEqual(session.texts(A), ["Jobs"])
                    self.assertFalse(urls(session.posts(A)[0]))
                topics.reconcile(group, index)
                topics.cards[A].clear()
                topics.reconcile(group, index)
                self.assertEqual(session.creates, [("sendMessage", A)])
                self.assertEqual(
                    session.texts(A),
                    ["Jobs"] if binding_during == "unknown send" else [],
                )
                self.assertEqual(read_index(topics.path(A), A)["jobs"], {})

    def test_retried_first_publication_is_retired_after_restart(self):
        for field, rate_limited in (
            ("card", False),
            ("card", True),
            ("notice", False),
            ("notice", True),
        ):
            with (
                self.subTest(field=field, rate_limited=rate_limited),
                tempfile.TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                session = IntegratedSession(root)
                session.topics[A] = 970
                access = ChannelAccess(
                    root, BOT, session.authority.request, lambda actor: actor == OWNER
                )
                group = SimpleNamespace(
                    chat_id=A,
                    topic_names={},
                    tr=lambda key, **fields: translate("en", key, **fields),
                )

                def worker(access):
                    topics = JobsTopics(
                        "https://telegram.test",
                        root,
                        session.request,
                        current_binding=lambda: access.binding_state,
                    )
                    progress = SimpleNamespace(
                        thread_id=11, message_id=700, display_missing_id=None
                    )
                    topics.cards[A] = {
                        "b" * 32: Card(progress, "older fixture", True, 0),
                        "a"
                        * 32: Card(
                            progress, "new fixture", True, int(field == "notice")
                        ),
                    }
                    return topics

                old = session.forum.add(A, 970, text="older fixture")["message_id"]
                unknown = session.forum.add(A, 970, sender=7, text="unrelated")[
                    "message_id"
                ]
                topics = worker(access)
                index = {
                    "chat_id": A,
                    "thread": 970,
                    "jobs": {
                        "b"
                        * 32: {"card": old, "notice": None, "wait": 0, "waiting": True},
                    },
                }
                attempts = []

                def lose_edit(method, fields):
                    post = fields.get("message_id")
                    if method == "editMessageText" and post != old:
                        attempts.append(post)
                        if rate_limited and len(attempts) == 1:
                            raise error(429, "fixture rate limit")
                        self.assertIsNotNone(access.bind(OWNER, CHANNEL))
                        return session.forum(
                            "https://telegram.test/editMessageText", fields
                        )
                    if method == "deleteMessage":
                        raise error(503, "fixture delete failure")

                session.topic_request = lose_edit
                edits = 2 if rate_limited else 1
                for _ in range(edits):
                    with self.assertRaises(RetryDisplay):
                        topics.reconcile(group, index)
                self.assertEqual(attempts, [attempts[0]] * edits)
                persisted = read_index(topics.path(A), A)
                self.assertEqual(
                    persisted["jobs"]["a" * 32]["unpublished"], {field: attempts[0]}
                )
                session.topic_request = lambda *_: None
                restarted = worker(
                    ChannelAccess(
                        root,
                        BOT,
                        session.authority.request,
                        lambda actor: actor == OWNER,
                    )
                )
                restarted.reconcile(group, persisted)
                self.assertEqual(session.forum.deleted, {(A, attempts[0])})
                self.assertNotIn(
                    "unpublished", read_index(topics.path(A), A)["jobs"]["a" * 32]
                )
                restarted.cards[A].clear()
                restarted.reconcile(group, persisted)
                self.assertEqual(session.forum.deleted, {(A, attempts[0]), (A, old)})
                self.assertEqual(session.forum.ids(A, 970), {unknown})

    def test_confirmed_neutral_id_must_be_saved_before_first_edit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            session = IntegratedSession(root)
            session.topics[A] = 970
            topics = JobsTopics("https://telegram.test", root, session.request)
            group = SimpleNamespace(
                chat_id=A,
                topic_names={},
                tr=lambda key, **fields: translate("en", key, **fields),
            )
            job_id = "a" * 32
            progress = SimpleNamespace(
                thread_id=11, message_id=700, display_missing_id=None
            )
            topics.cards[A] = {job_id: Card(progress, "fixture text", True, 0)}
            index = {"chat_id": A, "thread": 970, "jobs": {}}
            persist = topics.persist

            def fail_after_send(saved):
                if saved["jobs"][job_id].get("unpublished"):
                    raise PermissionError("fixture index cannot save yet")
                persist(saved)

            with patch.object(topics, "persist", side_effect=fail_after_send):
                with self.assertRaises(PermissionError):
                    topics.reconcile(group, index)
            self.assertEqual(session.texts(A), ["Jobs"])
            self.assertEqual(read_index(topics.path(A), A)["jobs"][job_id]["card"], 0)
            topics.reconcile(group, index)
            self.assertTrue(urls(session.posts(A)[0]))
            self.assertEqual(session.creates, [("sendMessage", A)])
            self.assertNotIn(
                "unpublished", read_index(topics.path(A), A)["jobs"][job_id]
            )

    def test_binding_committed_after_topic_intent_skips_creation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            session = IntegratedSession(root)
            access = ChannelAccess(
                root, BOT, session.authority.request, lambda actor: actor == OWNER
            )
            topics = JobsTopics(
                "https://telegram.test",
                root,
                session.request,
                current_binding=lambda: access.binding_state,
            )
            index = {"chat_id": A, "thread": None, "jobs": {}}
            persist = topics.persist

            def bind_after_intent(saved):
                persist(saved)
                if saved["thread"] == 0:
                    self.assertIsNotNone(access.bind(OWNER, CHANNEL))

            with patch.object(topics, "persist", side_effect=bind_after_intent):
                topics.create(
                    index, index, "thread", "createForumTopic", {"name": "Jobs"}
                )
            self.assertEqual(session.creates, [])
            self.assertIsNone(read_index(topics.path(A), A)["thread"])

    def test_general_invitation_recovers_from_uncertain_edits_and_replacements(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            session = IntegratedSession(root)
            panels = {chat: self.seed_status(session, chat) for chat in (A, B)}
            ids = {chat: post["message_id"] for chat, post in panels.items()}
            calls = []
            lose = set()
            unchanged = set()
            now = 100
            old = "https://t.me/+old_fixture"
            new = "https://t.me/+rotated_fixture"

            def request(api, method, fields, timeout, **kwargs):
                chat = fields.get("chat_id")
                if method in ("sendMessage", "editMessageText"):
                    calls.append((method, chat, fields.get("message_id")))
                if method == "sendMessage":
                    self.assertFalse(urls(fields))
                response = session.request(
                    api, method, fields, timeout=timeout, **kwargs
                )
                if (chat, method) in lose:
                    lose.remove((chat, method))
                    raise TimeoutError("fixture accepted with a lost response")
                if (chat, method) in unchanged:
                    unchanged.remove((chat, method))
                    raise error(400, "Bad Request: message is not modified")
                return response

            with (
                patch.object(state, "ROOMS_FILE", root / "rooms.json"),
                patch(
                    "app.messaging.telegram_api._active_transport",
                    SimpleNamespace(request=request),
                ),
                patch("app.chat.bot.panels.comfy_queue", return_value=False),
                patch("app.chat.bot.panels.time.monotonic", side_effect=lambda: now),
                patch.object(state, "desktop_mode", return_value=False),
            ):
                groups = {
                    chat: Bot(
                        "https://telegram.test",
                        chat,
                        session.idle,
                        Mock(),
                        SimpleQueue(),
                    )
                    for chat in (A, B)
                }
                topics = JobsTopics(
                    "https://telegram.test",
                    root,
                    session.request,
                    current_binding=lambda: object(),
                )
                for group in groups.values():
                    group.jobs_topics = topics

                def links(chat):
                    return [
                        (number, url)
                        for (cid, number), message in session.forum.messages.items()
                        if chat == cid
                        for url in urls(message)
                    ]

                def desired(url, *chats):
                    topics.set_channel_invitation(url, (groups[chat] for chat in chats))

                group = groups[A]
                group.refresh_status()
                desired(old, A, B)
                groups[B].refresh_status()
                lose.add((A, "editMessageText"))
                with self.assertRaises(TimeoutError):
                    group.refresh_status()
                self.assertEqual(links(A), [(ids[A], old)])
                desired(old, B)
                group.refresh_status()
                self.assertEqual(links(A), [])
                self.assertEqual(links(B), [(ids[B], old)])
                desired(old, A, B)
                group.refresh_status()
                desired(old, B)
                lose.add((A, "editMessageText"))
                with self.assertRaises(TimeoutError):
                    group.refresh_status()
                desired(old, A, B)
                group.refresh_status()
                self.assertEqual(links(A), [(ids[A], old)])
                unchanged.add((A, "editMessageText"))
                group.status_snapshot = None
                group.refresh_status()
                before = len(calls)
                group.refresh_status()
                self.assertEqual(len(calls), before)

                desired(new, A, B)
                lose.add((A, "editMessageText"))
                with self.assertRaises(TimeoutError):
                    group.refresh_status()
                self.assertEqual(links(A), [(ids[A], new)])
                desired(old, A, B)
                group.refresh_status()
                self.assertEqual(links(A), [(ids[A], old)])
                self.assertEqual(links(B), [(ids[B], old)])

                lose.add((A, "sendMessage"))
                group.show_status()
                desired(new, A, B)
                group.refresh_status()
                self.assertEqual(links(A), [(ids[A], new)])
                groups[B].refresh_status()
                self.assertEqual(links(B), [(ids[B], new)])

                # A known deletion must trigger recovery, with no invite on a send.
                session.forum.messages.pop((A, ids[A]))
                desired(old, A, B)
                group.refresh_status()
                persisted = (root / f"rooms.{A}.json").read_text()
                with patch.object(group, "save_rooms", side_effect=PermissionError):
                    group.refresh_status()
                self.assertEqual(links(A), [])
                self.assertEqual((root / f"rooms.{A}.json").read_text(), persisted)
                self.assertEqual(group.current_panel(None, "status"), ids[A])
                before = len(calls)
                group.refresh_status()
                self.assertEqual(len(calls), before)
                now += 31
                lose.add((A, "sendMessage"))
                group.refresh_status()
                self.assertEqual(links(A), [])
                before = len(calls)
                group.refresh_status()
                self.assertEqual(len(calls), before)
                now += 31
                group.refresh_status()

                replacement = group.current_panel(None, "status")
                self.assertNotEqual(replacement, ids[A])
                self.assertEqual(links(A), [(replacement, old)])
                saved = json.loads((root / f"rooms.{A}.json").read_text())
                self.assertIn([None, "status", [replacement]], saved["panel_messages"])
                self.assertEqual(links(B), [(ids[B], new)])
                keyboard = session.forum.messages[A, replacement]["reply_markup"][
                    "inline_keyboard"
                ]
                self.assertEqual(
                    [
                        [button.get("callback_data") for button in row]
                        for row in keyboard[:-1]
                    ],
                    [["power:on", "power:off"], ["power:refresh"]],
                )
                self.assertNotIn(
                    "message_thread_id", session.forum.messages[A, replacement]
                )
                session.forum.messages.pop((B, ids[B]))
                groups[B].record_panel(None, "status", ())
                groups[B].refresh_status()
                second = groups[B].current_panel(None, "status")
                self.assertNotIn(second, (None, ids[B]))
                self.assertEqual(links(B), [(second, old)])
                self.assertEqual(links(A), [(replacement, old)])

                # Only a verified General panel is periodically checked when unchanged.
                desired(old, A)
                groups[B].refresh_status()
                self.assertEqual(links(B), [])
                now += 31
                lose.add((A, "editMessageText"))
                with self.assertRaises(TimeoutError):
                    group.refresh_status()
                before = len(calls)
                group.refresh_status()
                groups[B].refresh_status()
                self.assertEqual(len(calls), before)

                # Deletion leaves the desired text, keyboard and URL unchanged.
                session.forum.messages.pop((A, replacement))
                now += 31
                group.refresh_status()
                self.assertEqual(calls[before:], [("editMessageText", A, replacement)])
                before = len(calls)
                for _ in range(3):
                    lose.add((A, "sendMessage"))
                    group.refresh_status()
                    self.assertNotIn((A, "sendMessage"), lose)
                    group.refresh_status()
                    self.assertEqual(links(A), [])
                    now += 31
                for _ in range(4):
                    group.refresh_status()
                    now += 31
                self.assertEqual(calls[before:], [("sendMessage", A, None)] * 3)
                self.assertEqual(group.current_panel(None, "status"), replacement)

                message = session.send_prompt(A, None, "host status")["message"]
                group.handle_message(message, None)
                self.assertEqual(links(A), [])
                manual = group.current_panel(None, "status")
                self.assertNotIn(manual, (None, replacement))
                group.refresh_status()
                self.assertEqual(links(A), [(manual, old)])
                saved = json.loads((root / f"rooms.{A}.json").read_text())
                self.assertIn([None, "status", [manual]], saved["panel_messages"])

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

    def test_status_panel_uses_existing_application_label_in_all_locales(self):
        url = "https://t.me/+locale_fixture"
        labels = {
            "en": "Join queue channel",
            "zh-Hant": "加入共用佇列頻道",
            "zh-Hans": "加入共享队列频道",
            "ja": "共有キューチャンネルに参加",
        }
        for language in CATALOGS:
            with self.subTest(language=language):
                group = SimpleNamespace(
                    status_view=lambda **_: ("Fixture status", [[]]),
                    jobs_topics=SimpleNamespace(invitation_for=lambda _: url),
                    tr=lambda key: translate(language, key),
                )
                self.assertEqual(
                    Bot.status_panel_view(group, None),
                    (
                        "Fixture status",
                        [
                            [],
                            [
                                {
                                    "text": labels[language],
                                    "url": url,
                                }
                            ],
                        ],
                    ),
                )
                self.assertEqual(
                    Bot.status_panel_view(group, 11), ("Fixture status", [[]])
                )

    def test_owner_repairs_exhausted_channel_post_without_creating_jobs_topic(
        self,
    ):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        s = IntegratedSession(root)
        panel = self.seed_status(s, A)
        self.seed_status(s, B, thread=13)
        write_json(root / "owner.local.json", {"owner_id": OWNER})
        write_json(
            root / "owner-language.local.json", {"owner_id": OWNER, "language": "en"}
        )
        access = ChannelAccess(
            root, BOT, s.authority.request, lambda actor: actor == OWNER
        )
        binding = access.bind(OWNER, CHANNEL)
        self.assertIsNotNone(binding)
        record = s.seed(91, group=A)
        progress = s.forum.add(A, 11)
        record.save(progress_id=progress["message_id"])
        job_id = record.path.stem.partition("-")[2]
        s.topics[B] = 970
        unknown = s.forum.add(B, 970, text="Jobs")
        write_json(
            root / f"jobs-topic.{B}.local.json",
            {"chat_id": B, "thread": 970, "jobs": {}, "invitation": -1},
        )
        write_json(
            root / f"jobs-channel.{BOT}.{CHANNEL}.local.json",
            {"bot_id": BOT, "chat_id": CHANNEL, "sources": {str(A): {job_id: -1}}},
        )
        render_gate = threading.Event()
        s.on_render = lambda _: render_gate.wait(10)
        self.addCleanup(render_gate.set)
        template = filled_example(root)

        def invitation():
            return urls(s.forum.messages[A, panel["message_id"]]) == [
                binding.invite_link
            ]

        def channel_links():
            return [links for post in s.posts() if (links := urls(post))]

        def until(check):
            for _ in range(500):
                if check():
                    return
                time.sleep(0.01)
                yield []
            self.fail("Repair did not converge")

        def steps():
            yield [s.private(text="/start")]
            owner_menu = next(
                post
                for (chat, _), post in s.forum.messages.copy().items()
                if chat == OWNER
                and "Repair shared queue posts" in str(post.get("reply_markup"))
            )
            repair = next(
                button["callback_data"]
                for row in owner_menu["reply_markup"]["inline_keyboard"]
                for button in row
                if button["text"] == "Repair shared queue posts"
            )
            yield from until(invitation)
            self.assertFalse(s.posts())
            yield [s.press(owner_menu, repair)]
            expected = [[forum_message_link(A, 11, progress["message_id"])]]
            yield from until(lambda: invitation() and channel_links() == expected)
            render_gate.set()
            yield from until(lambda: s.receipts and not s.posts())
            self.assertNotIn(A, s.topics)
            self.assertEqual(s.posts(B), [unknown])
            self.assertEqual(
                read_index(root / f"jobs-topic.{B}.local.json", B)["invitation"], -1
            )
            self.assertFalse(
                urls(
                    next(
                        post
                        for (chat, _), post in s.forum.messages.items()
                        if chat == B and post.get("message_thread_id") == 13
                    )
                )
            )
            s.stop()
            yield []

        script = steps()
        s.on_poll = lambda fields: next(script, [])
        try:
            with (
                patch.object(state, "WORKFLOW", template),
                patch.object(state, "TAG_WORKFLOW", root / "absent-tagger.json"),
                patch("app.chat.channel_runtime.REFRESH_INTERVAL", 0.05),
            ):
                s.poll(dispatch=updates.handle_update)
        finally:
            render_gate.set()
