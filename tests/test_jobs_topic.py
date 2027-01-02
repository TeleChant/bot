"""Exercise the Jobs topic through fake Telegram polling and synthetic renders."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app import main
from app.chat import updates
from app.chat.bot.rooms import Rooms
from app.chat.jobs_topic import JobsTopics, display_text
from app.chat.shared_prompts import SharedPrompts
from app.comfy import state
from app.messaging.errors import RequestNotSent
from app.messaging.topic_sessions import forum_message_link
from app.translations import CATALOGS, translate
from app.workflow.canvas import prompt_node
from app.workflow.workflow_defaults import get_widget
from tests.fake_telegram import ForumMessages
from tests.test_saved_jobs import Session, error, wait_for, workflow
from tests.workflows import filled_example

A, B = -1000000000101, -1000000000102


class ForumSession(Session):
    def __init__(self, root):
        super().__init__(root)
        self.forum = ForumMessages(self.fallback)
        self.topics = {}
        self.creates = []
        self.topic_request = lambda *_: None
        self.generated = []

    def fallback(self, url, fields, **kwargs):
        return super().request("", url.rsplit("/", 1)[-1], fields, **kwargs)

    def request(self, api, method, fields, timeout=30, **kwargs):
        chat = fields.get("chat_id")
        if kwargs.get("background") and method in (
            "createForumTopic",
            "sendMessage",
            "editMessageText",
            "deleteMessage",
        ):
            if method in ("createForumTopic", "sendMessage"):
                self.creates.append((method, chat))
            result = self.topic_request(method, fields)
            if result is not None:
                return result
        if method == "createForumTopic":
            self.forum.next_id += 1
            self.topics[chat] = self.forum.next_id
            return {"result": {"message_thread_id": self.topics[chat]}}
        if method == "sendMessage" and fields.get("parse_mode") == "HTML":
            return super().request(api, method, fields, timeout, **kwargs)
        if (
            method in ("editMessageText", "editMessageReplyMarkup")
            and (chat, fields["message_id"]) not in self.forum.messages
        ):
            raise error(400, "message to edit not found")
        if (
            method == "deleteMessage"
            and (chat, fields["message_id"]) not in self.forum.messages
        ):
            raise error(400, "message to delete not found")
        return self.forum(f"{api}/{method}", fields, timeout=timeout, **kwargs)

    def render(self, graph, progress):
        if "nodes" in graph:
            self.generated.append(
                tuple(
                    get_widget(prompt_node(graph, side), "text")
                    for side in ("positive", "negative")
                )
            )
            graph = workflow(
                progress.saved.data["reply"]["reply_parameters"]["message_id"]
            )
        return super().render(graph, progress)

    def posts(self, chat):
        thread = self.topics.get(chat)
        messages = self.forum.messages.copy()
        return (
            [
                post
                for (group, _), post in sorted(messages.items())
                if group == chat
                and post.get("message_thread_id") == thread
                and post["from"]["is_bot"]
            ]
            if thread is not None
            else []
        )

    def texts(self, chat):
        return [post["text"] for post in self.posts(chat)]

    def send_prompt(self, chat, thread, text, /, **extra):
        message = self.forum.add(chat, thread, sender=7, text=text, date=1, **extra)
        return {"update_id": message["message_id"], "message": message}

    def progress_for(self, update):
        message = update["message"]
        return next(
            post
            for post in self.forum.messages.copy().values()
            if post.get("reply_parameters", {}).get("message_id")
            == message["message_id"]
            and "cancel:" in str(post.get("reply_markup"))
        )


class JobsTopicTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.session = ForumSession(self.root)
        self.session.settings(A)
        self.session.settings(B)
        self.workflow = filled_example(self.root)

    def poll(self, steps, dispatch=None):
        script = iter(steps)

        def on_poll(fields):
            answers = next(script, None)
            if answers is None:
                return self.session.finish(fields)
            return answers

        self.session.on_poll = on_poll
        with (
            patch.object(state, "WORKFLOW", self.workflow),
            patch.object(state, "TAG_WORKFLOW", self.root / "absent-tagger.json"),
        ):
            self.session.poll(dispatch=dispatch)

    def index_path(self, chat):
        return self.root / f"jobs-topic.{chat}.local.json"

    def index(self, chat):
        return json.loads(self.index_path(chat).read_text())

    def poll_with_invitation(self, steps, url, chats, dispatch=None):
        start = JobsTopics.start

        def factory(*args, **kwargs):
            self.topics = JobsTopics(*args)
            return self.topics

        def start_with_invitation(topics, groups):
            groups = tuple(groups)
            topics.set_channel_invitation(
                url, (group for group in groups if group.chat_id in chats)
            )
            start(topics, groups)

        with (
            patch.object(main, "JobsTopics", factory),
            patch.object(main.ChannelRuntime, "tick", lambda self: None),
            patch.object(JobsTopics, "start", start_with_invitation),
        ):
            self.poll(steps, dispatch)

    def test_shared_invitation_uses_known_topic_and_waits_for_new_groups_first_job(
        self,
    ):
        s = self.session
        initial, changed = (
            "https://t.me/+initial_fixture",
            "https://t.me/+changed_fixture",
        )
        s.topics[A] = 970
        self.index_path(A).write_text(
            json.dumps({"chat_id": A, "thread": 970, "jobs": {}})
        )
        foreign = s.forum.add(
            B,
            None,
            sender=7,
            forum_topic_created={"name": translate("en", "jobs_topic_name")},
        )
        unrelated = s.forum.add(B, foreign["message_id"], sender=7, text="unrelated")
        release = threading.Event()
        active_groups = {}
        prompt = s.send_prompt(B, 11, "first after activation")
        settings = self.root / f"rooms.{B}.json"
        settings.write_text(json.dumps({"initialized": False, "language": "ja"}))

        def dispatch(update, groups, *args):
            if update is prompt:
                groups[B].initialized = True
                active_groups.update(groups)
                self.topics.set_channel_invitation(initial, (groups[A], groups[B]))
                groups[B].renderer.submit(release.wait, 15)
            return updates.handle_update(update, groups, *args)

        def invite(chat):
            return next(
                (
                    post
                    for post in s.posts(chat)
                    if post["text"]
                    in (
                        translate("en", "jobs_topic_invite"),
                        translate("ja", "jobs_topic_invite"),
                    )
                ),
                None,
            )

        def current_url(chat):
            post = invite(chat)
            return post and post["reply_markup"]["inline_keyboard"][0][0]["url"]

        def steps():
            wait_for(lambda: current_url(A) == initial)
            first = invite(A)["message_id"]
            self.assertEqual(s.creates, [("sendMessage", A)])
            self.assertNotIn(B, s.topics)
            yield [prompt]
            wait_for(lambda: current_url(B) == initial)
            second = invite(B)["message_id"]
            self.assertNotEqual(s.topics[B], foreign["message_id"])
            wait_for(lambda: any(post["message_id"] != second for post in s.posts(B)))
            card = next(post for post in s.posts(B) if post["message_id"] != second)
            creates = list(s.creates)
            self.topics.set_channel_invitation(changed, active_groups.values())
            wait_for(lambda: all(current_url(chat) == changed for chat in (A, B)))
            self.assertEqual(s.creates, creates)
            self.assertEqual(
                [invite(A)["message_id"], invite(B)["message_id"]], [first, second]
            )
            self.assertEqual(
                invite(B)["reply_markup"]["inline_keyboard"],
                [
                    [
                        {
                            "text": translate("ja", "jobs_topic_apply"),
                            "url": changed,
                        }
                    ]
                ],
            )
            self.assertTrue(invite(B)["link_preview_options"]["is_disabled"])
            s.forum.messages.pop((A, first))
            self.topics.set_channel_invitation(changed, active_groups.values())
            wait_for(lambda: current_url(A) == changed)
            self.assertNotEqual(invite(A)["message_id"], first)
            self.topics.set_channel_invitation(changed, [active_groups[A]])
            wait_for(lambda: invite(B) is None)
            self.assertIn((B, card["message_id"]), s.forum.messages)
            self.assertEqual(len(s.posts(A)), 1)
            self.topics.set_channel_invitation(None)
            wait_for(lambda: not s.posts(A) and "invitation" not in self.index(A))
            release.set()
            wait_for(lambda: len(s.receipts) == 1 and not s.posts(B))
            self.assertEqual(
                s.forum.messages[B, unrelated["message_id"]]["text"], "unrelated"
            )
            self.assertEqual(s.forum.messages[B, foreign["message_id"]], foreign)

        try:
            self.poll_with_invitation(steps(), initial, {A, B}, dispatch)
        finally:
            release.set()

    def test_uncertain_invitation_survives_restart_and_slow_setup_keeps_delivery_live(
        self,
    ):
        s = self.session
        url = "https://t.me/+synthetic_invite"
        s.topics[A] = 970
        self.index_path(A).write_text(
            json.dumps({"chat_id": A, "thread": 970, "jobs": {}})
        )
        prompt = s.send_prompt(B, 12, "deliver without topic creation")
        attempted, release, denied, resumed = (threading.Event() for _ in range(4))

        def telegram(method, fields):
            if method == "sendMessage" and fields["chat_id"] == A:
                s.forum("https://telegram.test/sendMessage", fields)
                attempted.set()
                release.wait(15)
                raise TimeoutError
            if method == "createForumTopic" and fields["chat_id"] == B:
                denied.set()
                raise error(403, "not enough rights to manage topics")

        def initial():
            self.assertTrue(attempted.wait(5))
            yield [prompt]
            wait_for(lambda: len(s.receipts) == 1)
            self.assertFalse(release.is_set())
            release.set()
            self.assertTrue(denied.wait(5))
            self.assertIn(self.index(A)["invitation"], (0, -1))
            self.assertNotIn(B, s.topics)
            s.stop()
            yield []

        def restored():
            wait_for(lambda: self.index(A)["invitation"] == -1)
            wait_for(lambda: s.creates.count(("sendMessage", A)) == 2)
            s.stop()
            yield []

        def exhausted():
            self.assertTrue(resumed.wait(5))
            self.assertEqual(s.creates.count(("sendMessage", A)), 2)
            self.assertEqual(self.index(A)["invitation"], -1)
            self.assertEqual(s.texts(A), [translate("en", "jobs_topic_name")] * 2)
            self.assertEqual(
                s.posts(A)[0].get("reply_markup", {"inline_keyboard": []}),
                {
                    "inline_keyboard": [],
                },
            )
            s.stop()
            yield []

        reconcile = JobsTopics.reconcile_invitation

        def observe(worker, group, index):
            reconcile(worker, group, index)
            if group.chat_id == A:
                resumed.set()

        s.topic_request = telegram
        try:
            self.poll_with_invitation(initial(), url, {A, B})
            with patch.object(JobsTopics, "reconcile_invitation", observe):
                self.poll_with_invitation(
                    restored(), "https://t.me/+rotated_fixture", {A, B}
                )
                resumed.clear()
                self.poll_with_invitation(exhausted(), url, {A, B})
        finally:
            release.set()

    def test_verified_idle_group_creates_topic_and_recovers_saved_invitation(self):
        s = self.session
        url = "https://t.me/+idle_fixture"
        edit_attempted = threading.Event()
        foreign = s.forum.add(A, None, sender=7, forum_topic_created={"name": "Jobs"})

        def lose_then_confirm(method, fields):
            if method == "sendMessage" and not any(s.posts(A)):
                if s.creates.count(("sendMessage", A)) == 1:
                    raise RequestNotSent
                if s.creates.count(("sendMessage", A)) == 2:
                    raise TimeoutError
            if method == "editMessageText":
                edit_attempted.set()
                raise TimeoutError

        def stop_before_edit():
            self.assertTrue(edit_attempted.wait(6))
            self.assertNotEqual(s.topics[A], foreign["message_id"])
            self.assertNotIn(B, s.topics)
            self.assertEqual(s.creates.count(("sendMessage", A)), 3)
            self.assertEqual(s.posts(A)[0]["message_id"], self.index(A)["invitation"])
            s.stop()
            yield []

        def recover():
            wait_for(
                lambda: s.posts(A)[0]["text"] == translate("en", "jobs_topic_invite")
            )
            self.assertEqual(s.creates.count(("sendMessage", A)), 3)
            self.assertEqual(s.posts(A)[0]["message_id"], self.index(A)["invitation"])
            self.assertIn((A, foreign["message_id"]), s.forum.messages)
            self.assertFalse(s.renders)
            s.stop()
            yield []

        s.topic_request = lose_then_confirm
        with patch("app.chat.jobs_topic.RETRY_DELAYS", (0, 0.03, 0.03)):
            self.poll_with_invitation(stop_before_edit(), url, {A})
        s.topic_request = lambda *_: None
        self.poll_with_invitation(recover(), url, {A})

    def cancel_update(self, update):
        s = self.session
        message = s.progress_for(update)
        s.forum.next_id += 1
        return {
            "update_id": s.forum.next_id,
            "callback_query": {
                "id": "fixture-cancel",
                "from": {"id": 7},
                "message": message,
                "data": message["reply_markup"]["inline_keyboard"][0][-1][
                    "callback_data"
                ],
            },
        }

    def set_prompt_canaries(self, shared="host-shared-canary"):
        settings = self.root / f"rooms.{A}.json"
        data = json.loads(settings.read_text())
        data.update(
            chat_id=A,
            forced_prompts={"positive": "group-forced-canary"},
            default_negative="default-negative-canary",
            topic_names={"11": "Synthetic source"},
        )
        settings.write_text(json.dumps(data))
        SharedPrompts(self.root / "forced-prompts.local.json").save_forced_prompts(
            {"positive": shared}
        )

    def test_interleaving_frozen_notices_cancel_render_and_delivery(self):
        self.set_prompt_canaries()
        s = self.session
        started, first, middle, sending, foreign_tail = (
            threading.Event() for _ in range(5)
        )
        public = 'A1 <b>portrait</b>, "/fixture/group/photo.png", clouds'
        jobs = [
            s.send_prompt(chat, topic, prompt)
            for chat, topic, prompt in (
                (A, 11, public),
                (B, 11, "B1 landscape"),
                (A, 12, "A2 watercolor"),
                (B, 12, "B2 charcoal"),
                (B, 13, "B3 ink"),
                (A, 13, "A3 drawing"),
            )
        ]
        a1, b1, a2, _, _, a3 = jobs
        notice = lambda count: translate("en", "jobs_topic_wait", count=count)
        group_ref = {}

        def dispatch(update, groups, *args):
            group_ref.update(groups)
            group = groups[A]
            handled = updates.handle_update(update, groups, *args)
            if update is b1:
                group.renderer.submit(middle.wait, 6)
            if update is a2:
                group.renderer.submit(foreign_tail.wait, 6)
            return handled

        def render(number):
            if number == a1["message"]["message_id"]:
                started.set()
                self.assertTrue(first.wait(20))

        def upload(number, _):
            if number == a2["message"]["message_id"]:
                sending.wait(6)

        s.on_render, s.on_upload = render, upload

        def steps():
            self.assertEqual(s.creates, [])
            yield [a1]
            self.assertTrue(started.wait(8))
            yield jobs[1:]
            expected = [
                f"Job from Synthetic source\n\n{public}",
                notice(1),
                "Job from Topic #12\n\nA2 watercolor",
                notice(2),
                "Job from Topic #13\n\nA3 drawing",
            ]
            wait_for(lambda: s.texts(A) == expected)
            wait_for(
                lambda: s.texts(B)
                == [
                    notice(1),
                    "Job from Topic #11\n\nB1 landscape",
                    notice(1),
                    "Job from Topic #12\n\nB2 charcoal",
                    "Job from Topic #13\n\nB3 ink",
                ]
            )
            self.assertEqual(s.renders, [a1["message"]["message_id"]])
            self.assertEqual(self.index(A)["chat_id"], A)
            self.assertNotIn(str(B), self.index_path(A).read_text())
            self.assertNotIn("portrait", self.index_path(A).read_text())
            self.assertNotIn("B1 landscape", "\n".join(s.texts(A)))
            self.assertNotIn("A1", "\n".join(s.texts(B)))
            direct = next(s.store.read())
            self.assertEqual(direct.data["display_prompt"], public)
            card = s.posts(A)[0]
            self.assertNotIn("parse_mode", card)
            original = s.progress_for(a1)
            self.assertEqual(
                card["reply_markup"]["inline_keyboard"][0][0]["url"],
                forum_message_link(A, 11, original["message_id"]),
            )
            s.forum.messages.pop((A, original["message_id"]))
            active = group_ref[A].running[original["message_id"]][1]
            active.show("Fixture progress changed")
            wait_for(
                lambda: s.posts(A)[0]["text"].endswith("Progress link unavailable")
            )
            self.assertEqual(s.posts(A)[0]["message_id"], card["message_id"])
            shadow = s.send_prompt(A, s.topics[A], "must never generate")
            original = s.progress_for(a3)
            cancel = {
                "update_id": shadow["update_id"] + 1,
                "callback_query": {
                    "id": "cancel",
                    "from": {"id": 7},
                    "message": original,
                    "data": original["reply_markup"]["inline_keyboard"][0][-1][
                        "callback_data"
                    ],
                },
            }
            yield [shadow, cancel]
            wait_for(lambda: len(s.posts(A)) == 3)
            self.assertNotIn(notice(2), s.texts(A))
            first.set()
            wait_for(
                lambda: any(r[0] == b1["message"]["message_id"] for r in s.receipts)
            )
            wait_for(lambda: s.texts(A) == expected[1:3])
            middle.set()
            wait_for(lambda: len(s.posts(A)) == 1)
            self.assertIn("A2 watercolor", s.texts(A)[0])
            self.assertFalse(
                any(r[0] == a2["message"]["message_id"] for r in s.receipts)
            )
            sending.set()
            wait_for(lambda: not s.posts(A))
            self.assertTrue(s.posts(B))
            foreign_tail.set()
            wait_for(lambda: not s.posts(B))
            self.assertEqual(len(s.renders), 5)

        try:
            self.poll(steps(), dispatch)
        finally:
            first.set()
            middle.set()
            sending.set()
            foreign_tail.set()

    def test_cancel_keeps_only_the_acquired_slot_until_renderer_release(self):
        s = self.session
        third = B - 1
        s.settings(third)
        acquired, release, between_jobs, continue_queue = (
            threading.Event() for _ in range(4)
        )
        groups = {}
        started = JobsTopics.started

        def dispatch(update, current, *args):
            groups.update(current)
            return updates.handle_update(update, current, *args)

        def pause_display_start(worker, progress):
            if progress.chat_id == A:
                acquired.set()
                self.assertTrue(release.wait(8))
            started(worker, progress)

        def hold_renderer_between_jobs():
            between_jobs.set()
            self.assertTrue(continue_queue.wait(8))

        def steps():
            active = s.send_prompt(A, 11, "cancel with renderer")
            yield [active]
            self.assertTrue(acquired.wait(5))
            wait_for(lambda: s.posts(A))
            group = groups[A]
            original = s.progress_for(active)
            future, progress = group.running[original["message_id"]]
            self.assertTrue(future.running())
            self.assertIs(group.delivery.render_progress, progress)
            group.renderer.submit(hold_renderer_between_jobs)
            yield [self.cancel_update(active)]
            wait_for(lambda: not s.posts(A))

            queued = s.send_prompt(B, 11, "cancel before renderer")
            yield [queued]
            wait_for(
                lambda: s.texts(B)
                == [
                    translate("en", "jobs_topic_wait", count=1),
                    "Job from Topic #11\n\ncancel before renderer",
                ]
            )
            self.assertIs(group.delivery.render_progress, progress)
            self.assertFalse(s.renders)
            queued_progress = s.progress_for(queued)
            queued_future, _ = groups[B].running[queued_progress["message_id"]]
            self.assertFalse(queued_future.running())
            yield [self.cancel_update(queued)]
            wait_for(lambda: not s.posts(B))
            self.assertTrue(queued_future.cancelled())

            release.set()
            self.assertTrue(between_jobs.wait(5))
            self.assertIsNone(group.delivery.render_progress)
            survivor = s.send_prompt(third, 11, "deliver after release")
            yield [survivor]
            wait_for(
                lambda: s.texts(third)
                == ["Job from Topic #11\n\ndeliver after release"]
            )
            self.assertEqual(next(iter(self.index(third)["jobs"].values()))["wait"], 0)
            continue_queue.set()
            wait_for(lambda: len(s.receipts) == 1 and not s.posts(third))
            number = survivor["message"]["message_id"]
            self.assertEqual(s.renders, [number])
            self.assertEqual([receipt[0] for receipt in s.receipts], [number])
            self.assertFalse(s.posts(A) or s.posts(B))

        try:
            with patch.object(JobsTopics, "started", pause_display_start):
                self.poll(steps(), dispatch)
        finally:
            release.set()
            continue_queue.set()

    def test_source_names_are_scoped_to_the_group_and_thread(self):
        s = self.session
        settings = self.root / f"rooms.{A}.json"
        data = json.loads(settings.read_text())
        data.update(
            chat_id=B,
            topic_names={"11": "foreign saved title"},
            rooms={"foreign saved room": {"thread": 12}},
        )
        settings.write_text(json.dumps(data))
        settings_b = self.root / f"rooms.{B}.json"
        data_b = json.loads(settings_b.read_text())
        data_b["topic_names"] = {"11": "unscoped saved title"}
        settings_b.write_text(json.dumps(data_b))
        release = threading.Event()
        s.on_render = lambda _: release.wait(8)

        def source(chat, thread, name):
            return {
                "chat": {"id": chat},
                "message_id": thread,
                "message_thread_id": thread,
                "forum_topic_created": {"name": name},
            }

        jobs = [
            s.send_prompt(A, 11, "settings title"),
            s.send_prompt(A, 12, "settings room"),
            s.send_prompt(
                A, 13, "cross chat", reply_to_message=source(B, 13, "foreign reply")
            ),
            s.send_prompt(
                A,
                14,
                "cross topic",
                reply_to_message={
                    **source(A, 13, "other thread"),
                    "message_thread_id": 14,
                },
            ),
            s.send_prompt(
                A, 15, "same topic", reply_to_message=source(A, 15, "Local / title")
            ),
            s.send_prompt(
                A,
                16,
                "missing group",
                reply_to_message={**source(A, 16, "unscoped reply"), "chat": {}},
            ),
            s.send_prompt(B, 11, "second group"),
        ]

        def steps():
            yield jobs
            wait_for(
                lambda: s.texts(A)
                == [
                    "Job from Topic #11\n\nsettings title",
                    "Job from Topic #12\n\nsettings room",
                    "Job from Topic #13\n\ncross chat",
                    "Job from Topic #14\n\ncross topic",
                    "Job from Local / title\n\nsame topic",
                    "Job from Topic #16\n\nmissing group",
                ]
            )
            wait_for(lambda: "Job from Topic #11\n\nsecond group" in s.texts(B))
            self.assertEqual(
                json.loads(settings.read_text())["topic_names"], {"15": "Local / title"}
            )
            release.set()
            wait_for(
                lambda: len(s.receipts) == len(jobs) and not (s.posts(A) or s.posts(B))
            )

        try:
            self.poll(steps())
        finally:
            release.set()

    def test_source_rename_refreshes_the_active_card_in_place(self):
        self.set_prompt_canaries()
        s = self.session
        prompt = "synthetic portrait"
        job = s.send_prompt(A, 11, prompt)
        number = job["message"]["message_id"]
        controls = [
            s.send_prompt(A, 12, "", forum_topic_edited={"name": "Other thread"}),
            s.send_prompt(B, 11, "", forum_topic_edited={"name": "Other group"}),
        ]
        renamed = s.send_prompt(
            A, 11, "", forum_topic_edited={"name": "Renamed source"}
        )
        unsaved = s.send_prompt(
            A, 11, "", forum_topic_edited={"name": "Unsaved source"}
        )
        started, release = threading.Event(), threading.Event()

        def render(_):
            started.set()
            self.assertTrue(release.wait(20))

        s.on_render = render

        def steps():
            yield [job]
            self.assertTrue(started.wait(8))
            original_text = f"Job from Synthetic source\n\n{prompt}"
            wait_for(lambda: s.texts(A) == [original_text])
            (card,) = s.posts(A)
            card_id = card["message_id"]
            progress_id = s.progress_for(job)["message_id"]
            keyboard = card["reply_markup"]
            link = keyboard["inline_keyboard"][0][0]["url"]
            self.assertEqual(link, forum_message_link(A, 11, progress_id))

            def check_card(source):
                (current,) = s.posts(A)
                self.assertEqual(current["text"], f"Job from {source}\n\n{prompt}")
                self.assertEqual(current["message_id"], card_id)
                self.assertEqual(current["reply_markup"], keyboard)
                self.assertFalse(s.receipts)
                self.assertNotIn(B, s.topics)

            yield controls
            check_card("Synthetic source")
            yield [renamed]
            wait_for(lambda: s.texts(A) == [f"Job from Renamed source\n\n{prompt}"])
            check_card("Renamed source")
            settings = self.root / f"rooms.{A}.json"
            self.assertEqual(
                json.loads(settings.read_text())["topic_names"]["11"], "Renamed source"
            )

            with (
                patch.object(Rooms, "save_rooms", side_effect=OSError),
                self.assertLogs(level="WARNING"),
            ):
                yield [unsaved]
                wait_for(lambda: s.texts(A) == [f"Job from Unsaved source\n\n{prompt}"])
            check_card("Unsaved source")
            self.assertEqual(
                json.loads(settings.read_text())["topic_names"]["11"], "Renamed source"
            )

            release.set()
            wait_for(lambda: s.receipts and not s.posts(A))
            self.assertEqual(s.receipts, [(number, 0, A, 11, False)])
            self.assertIn((A, card_id), s.forum.deleted)
            self.assertEqual(s.creates, [("createForumTopic", A), ("sendMessage", A)])

        try:
            self.poll(steps())
        finally:
            release.set()

    def test_verified_group_text_and_progress_survive_restart(self):
        s = self.session
        original = "<b>肖像</b>於2027/01/01夜景，16/9, f/1.8, 1/125 s, /fixture/group/photo.png"
        self.set_prompt_canaries(shared=original)
        direct = s.send_prompt(A, 11, original)
        host_only = s.send_prompt(A, 11, "synthetic landscape")
        private = s.send_prompt(7, None, original, chat={"id": 7, "type": "private"})
        foreign = s.send_prompt(B, 11, original)
        forwarded = s.send_prompt(
            A,
            11,
            original,
            forward_origin={
                "type": "channel",
                "chat": foreign["message"]["chat"],
                "message_id": foreign["message"]["message_id"],
            },
        )
        unverified = [
            forwarded,
            s.send_prompt(A, 11, original, forward_origin={"type": "hidden_user"}),
            s.send_prompt(A, 11, original, is_automatic_forward=True),
            s.send_prompt(A, 11, original, via_bot={"id": 42, "is_bot": True}),
            s.send_prompt(A, 11, original, is_from_offline=True),
            s.send_prompt(A, 11, original, sender_chat={"id": A}),
            s.send_prompt(A, 11, original, **{"from": {"id": 42, "is_bot": True}}),
            s.send_prompt(A, 11, original, **{"from": {"id": 7}}),
            s.send_prompt(A, 11, original, **{"from": None}),
        ]
        accepted = [direct, host_only, *unverified]
        expected = [original, "synthetic landscape", *([None] * len(unverified))]
        progress_ids = {}
        release = threading.Event()

        def dispatch(update, groups, *args):
            if update is direct:
                groups[A].renderer.submit(
                    wait_for, lambda: release.is_set() or s.delivery.stop_requested()
                )
            return updates.handle_update(update, groups, *args)

        def assert_display():
            heading = "Job from Synthetic source"
            wait_for(
                lambda: s.texts(A)
                == [heading + (f"\n\n{text}" if text else "") for text in expected]
            )
            self.assertFalse(s.posts(B) or s.posts(7))
            records = list(s.store.read())
            self.assertEqual(len(records), len(accepted))
            for update, preview, record, card in zip(
                accepted, expected, records, s.posts(A)
            ):
                if preview is None:
                    self.assertNotIn("display_prompt", record.data)
                else:
                    self.assertEqual(record.data["display_prompt"], preview)
                message_id = update["message"]["message_id"]
                self.assertEqual(
                    record.data["reply"],
                    {
                        "chat_id": A,
                        "message_thread_id": 11,
                        "reply_parameters": {"message_id": message_id},
                    },
                )
                self.assertEqual(record.data["progress_id"], progress_ids[message_id])
                self.assertEqual(
                    card["reply_markup"]["inline_keyboard"],
                    [
                        [
                            {
                                "text": translate("en", "jobs_topic_progress"),
                                "url": forum_message_link(
                                    A, 11, progress_ids[message_id]
                                ),
                            }
                        ]
                    ],
                )
                self.assertNotIn("parse_mode", card)

        def steps():
            yield [direct, host_only, private, *unverified]
            for update in accepted:
                progress_ids[update["message"]["message_id"]] = s.progress_for(update)[
                    "message_id"
                ]
            assert_display()
            s.stop()
            release.set()
            yield []

        try:
            self.poll(steps(), dispatch)
        finally:
            release.set()

        def restart():
            assert_display()
            yield []
            wait_for(lambda: len(s.receipts) == len(accepted) and not s.posts(A))

        self.poll(restart())
        self.assertEqual(s.renders, [job["message"]["message_id"] for job in accepted])
        self.assertIn(original, s.generated[1][0])
        self.assertIn("synthetic landscape", s.generated[1][0])
        self.assertIn("default-negative-canary", s.generated[0][1])

    def test_photo_tagging_keeps_its_source_and_progress_link(self):
        s = self.session
        s.settings(A, tag_threshold=0.45)
        message = s.forum.add(
            A,
            11,
            sender=7,
            date=1,
            caption="photo caption /fixture/portrait.png",
            photo=[{"file_id": "synthetic-photo"}],
        )
        update = {"update_id": message["message_id"], "message": message}
        release = threading.Event()

        def dispatch(update, groups, *args):
            groups[A].renderer.submit(release.wait, 6)
            return updates.handle_update(update, groups, *args)

        def steps():
            yield [update]
            wait_for(lambda: s.texts(A) == ["Job from Topic #11"])
            (record,) = s.store.read()
            self.assertEqual(record.data["kind"], "tags")
            self.assertNotIn("display_prompt", record.data)
            progress = s.progress_for(update)
            self.assertEqual(
                s.posts(A)[0]["reply_markup"]["inline_keyboard"][0][0]["url"],
                forum_message_link(A, 11, progress["message_id"]),
            )
            release.set()
            wait_for(lambda: s.receipts and not s.posts(A))
            self.assertEqual(
                s.receipts, [(message["message_id"], "tags", A, 11, False)]
            )

        try:
            with patch(
                "app.chat.bot.messages.tag_workflow_configured", return_value=True
            ):
                self.poll(steps(), dispatch)
        finally:
            release.set()

    def test_restore_repairs_a_missing_card_suffix_and_relinks_progress(self):
        s = self.session
        records = [
            s.seed(21, group=A, display_prompt="first prompt"),
            s.seed(22, group=A, thread=12),
            s.seed(23, group=A, thread=13, display_prompt={"malformed": "never show"}),
            s.seed(24, group=A, thread=14, display_prompt="foreign reply text"),
        ]
        foreign_reply = records[-1].data["reply"]
        foreign_reply["reply_parameters"]["chat_id"] = B
        records[-1].save(reply=foreign_reply)
        s.topics[A] = 970
        progress = [
            s.forum.add(A, record.data["reply"]["message_thread_id"], date=1)[
                "message_id"
            ]
            for record in records
        ]
        for record, number in zip(records, progress):
            record.save(progress_id=number)
        s.forum.messages.pop((A, progress[0]))
        first = s.forum.add(A, 970, text="old display")["message_id"]
        notice = s.forum.add(A, 970, text="old notice")["message_id"]
        old = [first] + [
            s.forum.add(A, 970, text="old display")["message_id"] for _ in records[1:]
        ]
        s.forum.messages.pop((A, old[1]))
        unrelated = s.forum.add(A, 970, sender=7, text="leave this alone")["message_id"]
        stale = s.forum.add(A, 970, text="stale")["message_id"]
        ids = [record.path.stem.split("-", 1)[1] for record in records]
        jobs = {
            job_id: {"card": post, "notice": None, "wait": 0, "waiting": True}
            for job_id, post in zip(ids, old)
        }
        jobs[ids[1]].update(notice=notice, wait=4)
        jobs["a" * 32] = {"card": stale, "notice": None, "wait": 0, "waiting": True}
        self.index_path(A).write_text(
            json.dumps({"chat_id": A, "thread": 970, "jobs": jobs})
        )

        def steps():
            # #187 holds the renderer until the initial poll completes.
            def repaired():
                index = self.index(A)
                return (
                    set(index["jobs"]) == set(ids)
                    and all(index["jobs"][job]["card"] for job in ids)
                    and s.texts(A)
                    == [
                        "Job from Topic #11\n\nfirst prompt",
                        translate("en", "jobs_topic_wait", count=4),
                        "Job from Topic #12",
                        "Job from Topic #13",
                        "Job from Topic #14",
                    ]
                )

            wait_for(repaired)
            current = self.index(A)["jobs"]
            self.assertEqual(current[ids[0]]["card"], old[0])
            self.assertEqual(current[ids[1]]["notice"], notice)
            self.assertGreater(current[ids[2]]["card"], current[ids[1]]["card"])
            self.assertIn((A, old[2]), s.forum.deleted)
            self.assertIn((A, stale), s.forum.deleted)
            self.assertNotIn((A, unrelated), s.forum.deleted)
            self.assertIn((A, unrelated), s.forum.messages)
            replacement = next(s.store.read()).data["progress_id"]
            self.assertNotEqual(replacement, progress[0])
            self.assertEqual(
                s.posts(A)[0]["reply_markup"]["inline_keyboard"][0][0]["url"],
                forum_message_link(A, 11, replacement),
            )
            self.assertFalse(
                any(method == "createForumTopic" for method, _ in s.creates)
            )
            s.stop()
            yield []

        self.poll(steps())
        self.assertEqual(
            [record.path for record in s.store.read()], [r.path for r in records]
        )
        self.assertTrue(self.index(A)["jobs"][ids[1]]["waiting"])
        self.assertEqual(self.index(A)["jobs"][ids[1]]["notice"], notice)
        self.assertFalse(s.renders)

    def test_partial_index_restart_restores_order_and_preserves_the_known_prefix(self):
        s = self.session
        s.topics[A] = 970
        prompts = ["known prefix", "missing first", "known second"]
        ids = []
        for number, prompt in enumerate(prompts, 21):
            saved = s.seed(number, group=A, display_prompt=prompt)
            progress = s.forum.add(A, 11, date=1)
            saved.save(progress_id=progress["message_id"])
            ids.append(saved.path.stem.partition("-")[2])
        prefix, notice, last = [
            s.forum.add(A, 970, text=text)["message_id"]
            for text in ("old prefix", "old notice", "old last")
        ]
        jobs = {
            ids[2]: {"card": last, "notice": notice, "wait": 4, "waiting": True},
            ids[0]: {"card": prefix, "notice": None, "wait": 0, "waiting": True},
        }
        self.index_path(A).write_text(
            json.dumps({"chat_id": A, "thread": 970, "jobs": jobs})
        )
        expected = [
            "Job from Topic #11\n\nknown prefix",
            "Job from Topic #11\n\nmissing first",
            translate("en", "jobs_topic_wait", count=4),
            "Job from Topic #11\n\nknown second",
        ]

        def repair():
            wait_for(lambda: s.texts(A) == expected)
            s.stop()
            yield []

        self.poll(repair())
        before = self.index(A)["jobs"]
        self.assertEqual(before[ids[0]]["card"], prefix)
        self.assertEqual(before[ids[2]]["wait"], 4)
        self.assertTrue(before[ids[2]]["waiting"])
        self.assertTrue({(A, notice), (A, last)} <= s.forum.deleted)
        self.assertEqual(s.creates, [("sendMessage", A)] * 3)
        self.assertFalse(s.renders)

        reconciled = threading.Event()
        reconcile = JobsTopics.reconcile

        def observe_restart(worker, group, index):
            reconcile(worker, group, index)
            if group.chat_id == A:
                reconciled.set()

        def restart():
            wait_for(reconciled.is_set)
            self.assertEqual(s.texts(A), expected)
            self.assertEqual(self.index(A)["jobs"], before)
            self.assertEqual(
                [post["message_id"] for post in s.posts(A)],
                [
                    prefix,
                    before[ids[1]]["card"],
                    before[ids[2]]["notice"],
                    before[ids[2]]["card"],
                ],
            )
            yield []
            wait_for(lambda: len(s.receipts) == 3 and not s.posts(A))

        with patch.object(JobsTopics, "reconcile", observe_restart):
            self.poll(restart())
        self.assertEqual(s.creates, [("sendMessage", A)] * 3)
        self.assertEqual(s.renders, [21, 22, 23])
        self.assertEqual([receipt[0] for receipt in s.receipts], [21, 22, 23])

    def test_restored_queue_without_counts_only_counts_toward_new_admissions(self):
        s = self.session
        for number, chat in ((21, A), (22, B)):
            record = s.seed(number, group=chat)
            progress = s.forum.add(chat, 11, date=1)
            record.save(progress_id=progress["message_id"])
        new = s.send_prompt(A, 12, "new synthetic prompt")
        started, release = threading.Event(), threading.Event()

        def render(number):
            if number == 21:
                started.set()
                self.assertTrue(release.wait(20))

        s.on_render = render

        def steps():
            for chat in (A, B):
                wait_for(lambda: s.texts(chat) == ["Job from Topic #11"])
                entry = next(iter(self.index(chat)["jobs"].values()))
                self.assertTrue(entry["waiting"])
                self.assertEqual(entry["wait"], 0)
                self.assertIsNone(entry["notice"])
            yield []
            self.assertTrue(started.wait(8))
            yield [new]
            wait_for(
                lambda: s.texts(A)
                == [
                    "Job from Topic #11",
                    translate("en", "jobs_topic_wait", count=1),
                    "Job from Topic #12\n\nnew synthetic prompt",
                ]
            )
            self.assertEqual(s.texts(B), ["Job from Topic #11"])
            self.assertEqual(s.renders, [21])
            release.set()
            wait_for(lambda: len(s.receipts) == 3 and not (s.posts(A) or s.posts(B)))

        try:
            self.poll(steps())
        finally:
            release.set()

    def test_startup_scrubs_a_known_aged_message_without_creating_a_topic(self):
        s = self.session
        s.topics[A] = 970
        notice = s.forum.add(
            A,
            970,
            text="stale fixture count",
            reply_markup={
                "inline_keyboard": [
                    [{"text": "stale", "url": "https://t.me/c/101/11/12"}]
                ]
            },
        )["message_id"]
        self.index_path(A).write_text(
            json.dumps(
                {
                    "chat_id": A,
                    "thread": 970,
                    "jobs": {
                        "a"
                        * 32: {
                            "card": None,
                            "notice": notice,
                            "wait": 4,
                            "waiting": True,
                        },
                    },
                }
            )
        )

        def reject_delete(action, fields):
            if action == "deleteMessage" and fields["message_id"] == notice:
                raise error(400, "message can't be deleted for everyone")

        s.topic_request = reject_delete

        def steps():
            wait_for(lambda: not self.index(A)["jobs"])
            self.assertEqual(s.texts(A), ["Jobs"])
            self.assertEqual(s.posts(A)[0]["reply_markup"], {"inline_keyboard": []})
            self.assertEqual(s.creates, [])
            s.stop()
            yield []

        self.poll(steps())

    def test_unknown_creates_are_not_repeated_after_restart(self):
        for method in ("createForumTopic", "sendMessage"):
            with self.subTest(method=method):
                self.check_unknown_create(method)

    def check_unknown_create(self, method):
        s = self.session = ForumSession(self.root)
        chat = A if method == "createForumTopic" else B
        s.settings(chat)
        record = s.seed(61, group=chat)
        s.forum.add(chat, 11, date=1)
        record.save(progress_id=s.forum.next_id)
        accepted, reconciled = threading.Event(), threading.Event()

        def lose_response(action, fields):
            if action == method:
                if action == "sendMessage":
                    s.forum(f"https://telegram.test/{action}", fields)
                else:
                    s.topics[chat] = 975
                accepted.set()
                raise TimeoutError

        s.topic_request = lose_response

        def stop_after(event):
            wait_for(event.is_set)
            s.stop()
            yield []

        self.poll(stop_after(accepted))
        before = list(s.creates)
        reconcile = JobsTopics.reconcile

        def observe_restart(worker, group, index):
            try:
                reconcile(worker, group, index)
            finally:
                if group.chat_id == chat:
                    reconciled.set()

        with patch.object(JobsTopics, "reconcile", observe_restart):
            self.poll(stop_after(reconciled))
        self.assertEqual(s.creates, before)
        self.assertEqual(before.count((method, chat)), 1)
        if method == "sendMessage":
            self.assertEqual(s.texts(chat), ["Jobs"])
        record.remove()

    def test_generation_delivery_and_provenance_with_a_stalled_optional_request(self):
        self.set_prompt_canaries()
        s = self.session
        text = 'local <b>literal</b>, "/Users/example/Path Canary/file.png", blue sky'
        prompt = s.send_prompt(A, 11, text)
        foreign = s.send_prompt(
            A,
            12,
            "forwarded-foreign-canary",
            forward_origin={"type": "channel", "chat": {"id": B}},
        )
        started, release, returned, render_gate = (threading.Event() for _ in range(4))

        def stall(action, _):
            if action == "createForumTopic":
                started.set()
                release.wait(20)
                returned.set()
                raise error(403, "not enough rights to manage topics")

        def dispatch(update, groups, *args):
            if update is foreign:
                groups[A].renderer.submit(render_gate.wait, 6)
            return updates.handle_update(update, groups, *args)

        def steps():
            s.topic_request = stall
            yield [prompt, foreign]
            wait_for(started.is_set)
            wait_for(lambda: len(s.receipts) == 1)
            self.assertFalse(returned.is_set())
            self.assertIn("group-forced-canary", s.generated[0][0])
            self.assertIn("host-shared-canary", s.generated[0][0])
            self.assertIn("default-negative-canary", s.generated[0][1])
            record = next(
                record
                for record in s.store.read()
                if record.data["update_id"] == foreign["update_id"]
            )
            original = s.progress_for(foreign)
            self.assertEqual(
                original["reply_markup"]["inline_keyboard"][0][-1]["callback_data"],
                "cancel:",
            )
            self.assertFalse(returned.is_set())
            release.set()
            s.topic_request = lambda *_: None
            wait_for(lambda: s.texts(A) == ["Job from Topic #12"])
            self.assertNotIn("display_prompt", record.data)
            render_gate.set()
            wait_for(lambda: len(s.receipts) == 2 and not s.posts(A))

        try:
            self.poll(steps(), dispatch)
        finally:
            release.set()
            render_gate.set()

    def test_closed_and_deleted_topic_keeps_generation_available(self):
        s = self.session
        s.topics[A] = 980
        self.index_path(A).write_text(
            json.dumps({"chat_id": A, "thread": 980, "jobs": {}})
        )
        flags = {"reason": "TOPIC_CLOSED"}
        refused = threading.Event()

        def reject(action, fields):
            if action == "sendMessage" and fields["message_thread_id"] == 980:
                refused.set()
                raise error(400, flags["reason"])

        s.topic_request = reject
        prompt = s.send_prompt(A, 11, "synthetic generation")
        next_prompt = s.send_prompt(A, 11, "after deletion")
        render_gate = threading.Event()

        def dispatch(update, groups, *args):
            if update is next_prompt:
                groups[A].renderer.submit(render_gate.wait, 7)
            return updates.handle_update(update, groups, *args)

        def steps():
            yield [prompt]
            wait_for(refused.is_set)
            wait_for(lambda: len(s.receipts) == 1)
            self.assertEqual(self.index(A)["thread"], 980)
            flags["reason"] = "message thread not found"
            yield [next_prompt]
            wait_for(lambda: s.topics[A] != 980 and s.posts(A))
            render_gate.set()
            wait_for(lambda: len(s.receipts) == 2 and not s.posts(A))

        try:
            self.poll(steps(), dispatch)
        finally:
            render_gate.set()

    def test_shutdown_does_not_drain_stalled_display_work(self):
        s = self.session
        started, release, returned = (threading.Event() for _ in range(3))
        jobs = [s.send_prompt(chat, 11, "synthetic delivery") for chat in (A, B)]

        def stall(action, _):
            if action == "createForumTopic":
                started.set()
                release.wait(8)
                returned.set()
                raise TimeoutError

        s.topic_request = stall

        def steps():
            yield jobs
            wait_for(started.is_set)
            wait_for(lambda: len(s.receipts) == len(jobs))
            s.stop()
            yield []

        try:
            self.poll(steps())
            self.assertFalse(returned.is_set())
            self.assertEqual(len(s.creates), 1)
        finally:
            release.set()
            wait_for(returned.is_set)

    def test_labels_in_all_locales(self):
        for key in ("name", "source", "wait", "progress", "no_progress", "general"):
            values = {catalog[f"jobs_topic_{key}"] for catalog in CATALOGS.values()}
            self.assertGreaterEqual(len(values), 3)

    def test_display_text_formatting_and_bound(self):
        self.assertEqual(
            display_text("  sky\r\ncloud\r\t\x00\u200b blue  "), "sky\ncloud\n\t blue"
        )
        self.assertEqual(display_text("🌱" * 5000), "🌱" * 700)
        self.assertIsNone(display_text(" \r\t\x00 "))
        self.assertIsNone(display_text({"text": "not a string"}))
