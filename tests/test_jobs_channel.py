"""Run the real shared renderer queue with an optional, fake Telegram Channel."""

import json
import tempfile
import threading
import time
import unittest
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

from app import main
from app.chat import saved_jobs, updates
from app.chat.bot import Bot
from app.chat.channel_access import ChannelAccess
from app.chat.jobs_channel import ChannelDestination, JobsChannel
from app.chat.jobs_topic import JobsTopics, QueueSource, queue_reference
from app.comfy import state
from app.messaging.errors import RequestNotSent
from app.messaging.topic_sessions import forum_message_link, private_message_link
from app.translations import CATALOGS, translate
from tests.test_channel_access import (
    BOT,
    CHANNEL as ACCESS_CHANNEL,
    OWNER,
    FakeTelegram,
)
from tests.test_jobs_topic import A, B, ForumSession
from tests.test_saved_jobs import error, wait_for, workflow
from tests.workflows import filled_example

CHANNEL, OTHER_CHANNEL = -1000000000901, -1000000000902
COLLIDING_IDS = [UUID(int=0x27A), UUID(int=0x713)]


def urls(message):
    return [
        button["url"]
        for row in ((message.get("reply_markup") or {}).get("inline_keyboard") or ())
        for button in row
        if "url" in button
    ]


class ChannelSession(ForumSession):
    def __init__(self, root):
        super().__init__(root)
        self.channel_request = lambda *_: None
        self.source_request = lambda *_: None
        self.channel_calls = []
        self.source_numbers = Counter()

    def receipt(self, fields, index):
        # The common fixture records a numeric topic even when Telegram omits it.
        super().receipt({"message_thread_id": 1, **fields}, index)

    def request(self, api, method, fields, timeout=30, **kwargs):
        chat = fields.get("chat_id")
        if chat in (CHANNEL, OTHER_CHANNEL):
            self.channel_calls.append((method, fields.copy(), kwargs.get("background")))
            self.channel_request(method, fields)
            result = super().request(api, method, fields, timeout, **kwargs)
            if isinstance(result["result"], dict):
                result["result"]["chat"] = {"id": chat, "type": "channel"}
            return result
        if method == "editMessageReplyMarkup" and kwargs.get("background"):
            self.source_request(fields)
        result = super().request(api, method, fields, timeout, **kwargs)
        if method == "sendMessage" and fields.get("message_thread_id") in (11, 12):
            keyboard = fields.get("reply_markup", {}).get("inline_keyboard", [])
            if any(
                button.get("callback_data", "").startswith("cancel:")
                for row in keyboard
                for button in row
            ):
                # Separate groups can legitimately give their first progress the same ID.
                self.source_numbers[chat] += 1
                number = 20_000 + self.source_numbers[chat]
                old = result["result"]["message_id"]
                message = self.forum.messages.pop((chat, old))
                self.forum.messages[chat, number] = message
                message["message_id"] = result["result"]["message_id"] = number
        return result

    def posts(self, chat=CHANNEL):
        if chat not in (CHANNEL, OTHER_CHANNEL):
            return super().posts(chat)
        return [
            post
            for (group, _), post in sorted(self.forum.messages.copy().items())
            if group == chat
        ]


class JobsChannelTest(unittest.TestCase):
    def test_neutral_message_needs_no_reply_markup(self):
        self.assertEqual(urls({"text": "Jobs"}), [])
        self.assertEqual(urls({"text": "Jobs", "reply_markup": {}}), [])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.session = ChannelSession(self.root)
        for chat in (A, B):
            self.session.settings(chat)
        self.template = filled_example(self.root)
        self.groups = {}

    def index(self, chat=CHANNEL):
        return json.loads(
            (self.root / f"jobs-channel.42.{chat}.local.json").read_text()
        )

    @contextmanager
    def wired(self, steps, dispatch=None, *, access=None, sources=(A, B)):
        session = self.session
        script = iter(steps)
        self.channel = JobsChannel(
            "https://telegram.test",
            self.root,
            session.request,
            verify_destination=access.verify_destination if access else None,
        )
        self.channel.bind(
            access.binding.destination
            if access
            else ChannelDestination(CHANNEL, bot_id=42, language="ja")
        )

        def factory(*args, **kwargs):
            topics = JobsTopics(*args, channel=self.channel)
            self.topics = topics
            topics.set_channel_sources(sources)
            return topics

        def on_poll(fields):
            answer = next(script, None)
            return session.finish(fields) if answer is None else answer

        def update(event, groups, *args):
            self.groups.update(groups)
            if dispatch:
                dispatch(event, groups)
            return updates.handle_update(event, groups, *args)

        session.deadline = time.monotonic() + 20
        session.on_poll = on_poll
        with (
            patch.object(main, "JobsTopics", factory),
            patch.object(main.ChannelRuntime, "tick", lambda self: None),
            patch.object(state, "WORKFLOW", self.template),
            patch.object(state, "TAG_WORKFLOW", self.root / "absent-tagger.json"),
        ):
            yield lambda: session.poll(dispatch=update)

    def callback(self, message, data):
        self.session.forum.next_id += 1
        return {
            "update_id": self.session.forum.next_id,
            "callback_query": {
                "id": "fixture-tap",
                "from": {"id": 7},
                "message": message,
                "data": data,
            },
        }

    def assert_links(self, jobs):
        session = self.session
        wait_for(
            lambda: len(session.posts()) == len(jobs)
            and all(map(urls, session.posts()))
        )
        posts = session.posts()
        expected = {}
        for record, post in zip(jobs, posts):
            chat = record.data["reply"]["chat_id"]
            thread = record.data["reply"].get("message_thread_id", 1)
            number = record.data["progress_id"]
            job_id = record.path.stem.partition("-")[2]
            reference = queue_reference(job_id)
            channel_id = post["message_id"]
            expected.setdefault(str(chat), {})[job_id] = channel_id
            forward = (
                private_message_link(chat, number)
                if thread == 1
                else forum_message_link(chat, thread, number)
            )
            self.assertEqual(urls(post), [forward])
            self.assertTrue(post["text"].endswith(f" · {reference}"))
            self.assertTrue(post["link_preview_options"]["is_disabled"])
            self.assertNotIn("reference", record.data)
            source = session.forum.messages[chat, number]
            link = private_message_link(CHANNEL, channel_id)
            wait_for(lambda: urls(session.forum.messages[chat, number]) == [link])
            controls, backlink = source["reply_markup"]["inline_keyboard"]
            self.assertTrue(controls[0]["callback_data"].startswith("cover:"))
            self.assertEqual(controls[1]["callback_data"], f"cancel:{job_id}")
            self.assertEqual(
                backlink,
                [
                    {
                        "text": translate(
                            "en", "jobs_channel_backlink", reference=reference
                        ),
                        "url": link,
                    }
                ],
            )
        self.assertEqual(
            self.index(), {"bot_id": 42, "chat_id": CHANNEL, "sources": expected}
        )
        return [post["message_id"] for post in posts]

    def test_ordinary_again_and_four_more_keep_exact_links_after_restart(self):
        session = self.session
        gate, rendering, released = (threading.Event() for _ in range(3))
        ordinary = session.send_prompt(A, 11, "prompt-canary")
        actions = []
        for chat, thread, action in ((B, 12, "again"), (A, 12, "again4")):
            data = f"{action}:fixture.png"
            photo = session.forum.add(
                chat,
                thread,
                photo=[{"file_id": "image-canary"}],
                author_signature="author-canary",
                reply_markup={
                    "inline_keyboard": [[{"text": action, "callback_data": data}]]
                },
            )
            actions.append(self.callback(photo, data))
        graph = workflow(800)
        graph["1"]["inputs"]["negative"] = ["4", 0]
        graph["4"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "negative-canary"},
        }
        original_ids = []
        original_posts = []
        job_ids = iter([*COLLIDING_IDS, *(uuid4() for _ in range(4))])

        def hold(event, groups):
            if event is ordinary:
                groups[A].renderer.submit(gate.wait, 10)

        def initial():
            yield [ordinary, *actions]
            wait_for(lambda: len(list(session.store.read())) == 6)
            jobs = list(session.store.read())
            self.assertEqual(
                [j.data["reply"]["chat_id"] for j in jobs], [A, B, A, A, A, A]
            )
            self.assertEqual(jobs[0].data["progress_id"], jobs[1].data["progress_id"])
            self.assertEqual(queue_reference(COLLIDING_IDS[0].hex), "7VEJ")
            self.assertEqual(queue_reference(COLLIDING_IDS[1].hex), "7VEJ")
            original_ids.extend(job.path for job in jobs)
            original_posts.extend(self.assert_links(jobs))
            self.assertEqual(len(set(original_posts)), 6)
            self.assertEqual(
                [post["text"].split(" · ")[0] for post in session.posts()],
                [translate("ja", "jobs_channel_waiting", count=i) for i in range(6)],
            )
            for method, fields, background in session.channel_calls:
                self.assertTrue(background)
                self.assertLessEqual(
                    set(fields),
                    {
                        "chat_id",
                        "text",
                        "reply_markup",
                        "link_preview_options",
                        "disable_notification",
                        "message_id",
                    },
                )
                for canary in (
                    "prompt-canary",
                    "image-canary",
                    "author-canary",
                    "cancel:",
                    "negative-canary",
                ):
                    self.assertNotIn(canary, str(fields))
                for row in fields.get("reply_markup", {}).get("inline_keyboard", []):
                    self.assertEqual(set(row[0]), {"text", "url"})
            session.stop()
            gate.set()
            yield []

        def on_render(seed):
            if seed == ordinary["message"]["message_id"]:
                rendering.set()
                released.wait(10)

        def restored():
            jobs = list(session.store.read())
            self.assertEqual([job.path for job in jobs], original_ids)
            self.assertEqual(self.assert_links(jobs), original_posts)
            yield []
            self.assertTrue(rendering.wait(5))
            wait_for(
                lambda: session.posts()[0]["text"].startswith(
                    translate("ja", "jobs_channel_active")
                )
            )
            first = jobs[0]
            progress = session.forum.messages[A, first.data["progress_id"]]
            yield [
                self.callback(progress, f"cancel:{first.path.stem.partition('-')[2]}")
            ]
            wait_for(lambda: len(session.posts()) == 5)
            self.assertIn((CHANNEL, original_posts[0]), session.forum.deleted)
            self.assertTrue(
                session.posts()[0]["text"].startswith(
                    translate("ja", "jobs_channel_waiting", count=1)
                )
            )
            wait_for(lambda: not urls(progress))
            self.assertTrue(session.posts(A) and session.posts(B))
            released.set()
            wait_for(lambda: len(session.receipts) == 5 and not session.posts())
            wait_for(lambda: not self.index()["sources"])
            self.assertEqual(self.index()["sources"], {})
            self.assertEqual(
                [receipt[2] for receipt in session.receipts], [B, A, A, A, A]
            )

        try:
            with (
                self.wired(initial(), hold) as run,
                patch("app.chat.saved_jobs.uuid4", side_effect=lambda: next(job_ids)),
                patch.object(Bot, "image_file", return_value=self.root / "fixture.png"),
                patch(
                    "app.chat.bot.jobs.load_graph_with_base",
                    return_value=(graph, {}, False),
                ),
            ):
                run()
            session.on_render = on_render
            with (
                self.wired(restored()) as run,
                patch("app.chat.progress.cancel_job") as cancel,
            ):
                run()
                cancel.assert_called_once_with(
                    f"prompt-{ordinary['message']['message_id']}"
                )
        finally:
            gate.set()
            released.set()

    def test_missing_source_and_post_repair_while_channel_can_stall(self):
        session = self.session
        jobs = [session.seed(i, group=chat) for i, chat in ((81, A), (82, B))]
        for record in jobs:
            chat = record.data["reply"]["chat_id"]
            record.save(progress_id=session.forum.add(chat, 11)["message_id"])
        rendered, render_gate, stalled, request_gate = (
            threading.Event() for _ in range(4)
        )
        denied = threading.Event()
        old_source_edit, release_old_source = threading.Event(), threading.Event()
        probe = session.send_prompt(B, 12, "normal while channel is slow")

        def render(seed):
            if seed == 81:
                rendered.set()
                render_gate.wait(10)

        def stall(method, fields):
            if method == "editMessageText" and not stalled.is_set():
                stalled.set()
                request_gate.wait(10)

        def deny(method, fields):
            if method == "editMessageText":
                denied.set()
                raise error(403, "not enough rights")

        def steps():
            ids = self.assert_links(jobs)
            yield [probe]
            self.assertTrue(rendered.wait(5))
            wait_for(
                lambda: len(session.posts()) == 3 and all(map(urls, session.posts()))
            )
            third_id = session.posts()[2]["message_id"]
            group = self.groups[A]
            number = jobs[0].data["progress_id"]
            _, progress = group.running[number]
            session.forum.messages.pop((A, number))
            progress.show("fixture progress changed")
            wait_for(lambda: not urls(session.posts()[0]))
            self.assertIn(
                translate("ja", "jobs_topic_no_progress"), session.posts()[0]["text"]
            )
            replacement = session.forum.add(A, 11, reply_markup=progress.keyboard())
            old_number = replacement["message_id"]

            def fail_old_source(fields):
                if fields["chat_id"] == A and fields["message_id"] == old_number:
                    old_source_edit.set()
                    release_old_source.wait(10)
                    raise error(400, "message to edit not found")

            session.source_request = fail_old_source
            with progress.message_lock:
                progress.message_id = old_number
                group.jobs_topics.link_changed(progress)
            self.assertTrue(old_source_edit.wait(5))
            replacement = session.forum.add(A, 11, reply_markup=progress.keyboard())
            with progress.message_lock:
                progress.message_id = replacement["message_id"]
                group.jobs_topics.link_changed(progress)
            release_old_source.set()
            wait_for(
                lambda: urls(session.posts()[0])
                == [forum_message_link(A, 11, progress.message_id)]
            )
            wait_for(
                lambda: urls(replacement) == [private_message_link(CHANNEL, ids[0])]
            )
            self.assertNotEqual(progress.display_missing_id, progress.message_id)
            session.forum.messages[CHANNEL, ids[0]]["text"] = "changed-canary"
            session.forum.messages.pop((CHANNEL, ids[1]))
            prior_index = self.index()
            session.channel_request = deny
            self.channel.refresh()
            self.assertTrue(denied.wait(5))
            self.assertEqual(self.index(), prior_index)
            session.channel_request = lambda *_: None
            self.channel.refresh()

            def replaced():
                posts = session.posts()
                return (
                    len(posts) == 3
                    and all(map(urls, posts))
                    and posts[-1]["message_id"] not in (*ids, third_id)
                )

            wait_for(replaced)
            fixed = [message["message_id"] for message in session.posts()]
            self.assertEqual(fixed[:2], [ids[0], third_id])
            self.assertNotIn("changed-canary", session.posts()[0]["text"])
            wait_for(
                lambda: urls(session.forum.messages[B, jobs[1].data["progress_id"]])
                == [private_message_link(CHANNEL, fixed[2])]
            )
            session.channel_request = stall
            self.channel.refresh()
            self.assertTrue(stalled.wait(5))
            render_gate.set()
            wait_for(lambda: len(session.receipts) == 3)
            self.assertFalse(request_gate.is_set())
            request_gate.set()
            wait_for(lambda: not session.posts())

        session.on_render = render
        try:
            with self.wired(steps()) as run:
                run()
        finally:
            request_gate.set()
            render_gate.set()
            release_old_source.set()

    def test_live_channel_access_pauses_projection_and_reconciles_recorded_posts(self):
        session = self.session
        authority = FakeTelegram()
        channel = authority.chats[CHANNEL] = {"id": CHANNEL, "type": "channel"}
        authority.members[CHANNEL, BOT] = authority.members[ACCESS_CHANNEL, BOT]
        authority.links[CHANNEL] = authority.links[ACCESS_CHANNEL]
        access = ChannelAccess(
            self.root, BOT, authority.request, lambda actor: actor == OWNER
        )
        binding = access.bind(OWNER, CHANNEL, language="ja")
        self.assertIsNotNone(binding)
        one = session.send_prompt(A, 11, "delivers during pause")
        two = session.send_prompt(B, 12, "retains its post")
        three = session.send_prompt(A, 12, "admitted during pause")
        first_gate, second_gate, looked_up, release_lookup = (
            threading.Event() for _ in range(4)
        )
        unrelated = session.forum.add(CHANNEL, None, sender=17, text="unrecorded")
        unrelated_id = unrelated["message_id"]

        def hold_queue(event, groups):
            if event is one:
                groups[A].renderer.submit(first_gate.wait, 15)

        def render(seed):
            if seed == two["message"]["message_id"]:
                second_gate.wait(15)

        def temporarily_unavailable(method, fields):
            if method == "getChat" and fields == {"chat_id": CHANNEL}:
                looked_up.set()
                release_lookup.wait(15)
                raise TimeoutError

        def steps():
            yield [one, two]
            first, second = session.store.read()
            first_source = session.forum.messages[A, first.data["progress_id"]]
            second_source = session.forum.messages[B, second.data["progress_id"]]
            wait_for(lambda: bool(urls(first_source)) and bool(urls(second_source)))
            before = self.index()
            second_id = next(iter(before["sources"][str(B)].values()))
            calls = len(session.channel_calls)
            channel["active_usernames"] = ["synthetic_public_alias"]
            self.channel.refresh()
            wait_for(lambda: not urls(first_source) and not urls(second_source))
            self.assertEqual(len(session.channel_calls), calls)

            channel.pop("active_usernames")
            authority.before = temporarily_unavailable
            self.channel.refresh()
            self.assertTrue(looked_up.wait(5))
            yield [three]
            first_gate.set()
            wait_for(lambda: len(session.receipts) == 1)
            third_source = session.progress_for(three)
            self.assertEqual(urls(third_source), [])
            self.assertEqual(urls(second_source), [])
            self.assertEqual(len(session.channel_calls), calls)
            self.assertEqual(self.index(), before)
            self.assertIs(access.binding, binding)

            authority.before = lambda *_: None
            release_lookup.set()
            self.channel.refresh()
            wait_for(lambda: bool(urls(third_source)) and bool(urls(second_source)))
            self.assertEqual(
                urls(second_source), [private_message_link(CHANNEL, second_id)]
            )
            second_post = session.forum.messages[CHANNEL, second_id]
            self.assertEqual(
                urls(second_post),
                [forum_message_link(B, 12, second.data["progress_id"])],
            )
            self.assertEqual(self.index()["sources"][str(B)], before["sources"][str(B)])
            self.assertEqual(session.forum.messages[CHANNEL, unrelated_id], unrelated)
            self.assertFalse(
                any(
                    fields.get("message_id") == unrelated_id
                    for _, fields, _ in session.channel_calls
                )
            )
            second_gate.set()
            wait_for(
                lambda: len(session.receipts) == 3 and session.posts() == [unrelated]
            )

        session.on_render = render
        try:
            with self.wired(steps(), hold_queue, access=access) as run:
                run()
        finally:
            first_gate.set()
            second_gate.set()
            release_lookup.set()

    def test_general_dispatch_and_delivery_while_source_backlink_is_in_flight(self):
        session = self.session
        general = session.send_prompt(A, None, "general fixture")
        numbered = session.send_prompt(B, 12, "numbered fixture")
        render_gate, next_gate, stalled, reply_gate = (
            threading.Event() for _ in range(4)
        )
        requests = []

        def hold_first(event, groups):
            if event is general:
                groups[A].renderer.submit(render_gate.wait, 15)

        def hold_next(seed):
            if seed == numbered["message"]["message_id"]:
                next_gate.wait(15)

        def stall(fields):
            if fields["chat_id"] != A:
                return
            requests.append(fields)
            if len(requests) == 1:
                stalled.set()
                reply_gate.wait(15)

        def steps():
            yield [general, numbered]
            self.assertTrue(stalled.wait(5))
            first, second = session.store.read()
            first_number = first.data["progress_id"]
            source = session.forum.messages[A, first_number]
            self.assertNotIn("message_thread_id", general["message"])
            self.assertNotIn("message_thread_id", source)
            self.assertNotIn("message_thread_id", first.data["reply"])
            first_post = session.posts()[0]
            self.assertEqual(urls(first_post), [f"https://t.me/c/101/{first_number}"])
            self.assertEqual(
                urls(requests[0]),
                [private_message_link(CHANNEL, first_post["message_id"])],
            )
            latest_cover, cancel = requests[0]["reply_markup"]["inline_keyboard"][0]
            _, progress = self.groups[A].running[first_number]
            yield [self.callback(source, latest_cover["callback_data"])]
            wait_for(lambda: progress.cover.covered)
            wait_for(lambda: bool(urls(source)))
            changed, latest_cancel = source["reply_markup"]["inline_keyboard"][0]
            self.assertNotEqual(changed, latest_cover)
            self.assertEqual(latest_cancel, cancel)
            self.assertEqual(urls(source), urls(requests[0]))

            # Keep the finished progress visible so a late stale edit is observable.
            session.forum.refuse.add((A, first_number))
            render_gate.set()
            wait_for(lambda: len(session.receipts) == 1 and progress.closed is not None)
            self.assertEqual(session.receipts[0][2:], (A, 1, True))
            self.assertFalse(reply_gate.is_set())
            reply_gate.set()

            wait_for(lambda: source["reply_markup"]["inline_keyboard"] == [])
            wait_for(
                lambda: len(session.posts()) == 1 and all(map(urls, session.posts()))
            )
            self.assert_links([second])
            self.assertEqual(
                urls(session.posts()[0]),
                [f"https://t.me/c/102/12/{second.data['progress_id']}?single"],
            )
            next_gate.set()
            wait_for(lambda: len(session.receipts) == 2 and not session.posts())
            self.assertEqual(session.receipts[1][2:], (B, 12, False))

        session.source_request = stall
        session.on_render = hold_next
        try:
            with self.wired(steps(), hold_first) as run:
                run()
        finally:
            render_gate.set()
            next_gate.set()
            reply_gate.set()

    def test_ambiguous_send_survives_restart_and_stays_with_its_destination(self):
        session = self.session
        job = session.seed(91, group=A)
        job.save(progress_id=session.forum.add(A, 11)["message_id"])
        sends = Counter()
        lost = threading.Event()

        def fail(method, fields):
            if method != "sendMessage" or fields["chat_id"] != CHANNEL:
                return
            sends[CHANNEL] += 1
            if sends[CHANNEL] == 1:
                raise RequestNotSent
            if sends[CHANNEL] == 2:
                session.forum("https://telegram.test/sendMessage", fields)
                lost.set()
                raise TimeoutError

        def initial():
            self.assertTrue(lost.wait(5))
            self.assertEqual(
                self.index()["sources"], {str(A): {job.path.stem.partition("-")[2]: 0}}
            )
            session.stop()
            yield []

        session.channel_request = fail
        with self.wired(initial()) as run:
            run()

        def restored():
            self.channel.bind(ChannelDestination(OTHER_CHANNEL, bot_id=42))
            wait_for(
                lambda: len(session.posts(OTHER_CHANNEL)) == 1
                and urls(session.posts(OTHER_CHANNEL)[0])
            )
            other_id = session.posts(OTHER_CHANNEL)[0]["message_id"]
            wait_for(
                lambda: urls(session.forum.messages[A, job.data["progress_id"]])
                == [private_message_link(OTHER_CHANNEL, other_id)]
            )
            self.channel.bind(ChannelDestination(CHANNEL, bot_id=42, language="ja"))
            wait_for(
                lambda: len(session.posts()) == 2
                and bool(urls(session.forum.messages[A, job.data["progress_id"]]))
            )
            self.assertEqual(sends[CHANNEL], 3)
            self.assertEqual(sum(bool(urls(post)) for post in session.posts()), 1)
            self.assertEqual(
                session.posts()[0]["text"], translate("ja", "jobs_channel_unavailable")
            )
            self.assertEqual(urls(session.posts()[0]), [])
            self.assertIn((OTHER_CHANNEL, other_id), session.forum.messages)
            session.stop()
            yield []

        with self.wired(restored()) as run:
            run()

    def test_channel_labels_exist_in_each_locale(self):
        for catalog in CATALOGS.values():
            for key in ("active", "waiting", "unavailable", "backlink"):
                self.assertIn(f"jobs_channel_{key}", catalog)

    def test_retirement_failure_restart_and_switch_back_keep_indexes_independent(self):
        from app.chat.jobs_topic import QueueSource

        s = self.session
        old = ChannelDestination(CHANNEL, 42)
        new = ChannelDestination(OTHER_CHANNEL, 42)
        source = QueueSource(A, 11, 42, "1" * 32)
        unrelated = s.forum.add(CHANNEL, None, sender=7, text="untracked")
        cleanup_attempted = threading.Event()

        def deny_cleanup(method, fields):
            if method == "deleteMessage" and fields["chat_id"] == CHANNEL:
                cleanup_attempted.set()
                raise TimeoutError

        def worker(verifier):
            channel = JobsChannel(
                "https://telegram.test",
                self.root,
                s.request,
                verify_retirement=verifier,
            )
            channel.start(lambda _: True)
            return channel

        first = worker(lambda _: True)
        try:
            first.bind(old)
            first.update([(source, None)])
            wait_for(lambda: first.backlink(source) is not None)
            s.channel_request = deny_cleanup
            first.bind(new)
            wait_for(
                lambda: len(s.posts(OTHER_CHANNEL)) == 1
                and urls(s.posts(OTHER_CHANNEL)[0])
            )
            self.assertTrue(cleanup_attempted.wait(5))
            first.update([])
            wait_for(lambda: not s.posts(OTHER_CHANNEL))
            self.assertEqual(len(s.posts()), 2)
        finally:
            first.close()

        checking, release = threading.Event(), threading.Event()

        def verify(old_destination):
            if old_destination.chat_id == CHANNEL and not checking.is_set():
                checking.set()
                release.wait(5)
            return True

        s.channel_request = lambda *_: None
        restored = worker(verify)
        try:
            restored.note_binding(new)
            self.assertTrue(checking.wait(5))
            restored.bind(old)
            restored.update([(source, None)])
            release.set()
            wait_for(lambda: restored.backlink(source) is not None)
            self.assertEqual(len(s.posts()), 2)
            restored.bind(new)
            restored.update([])
            wait_for(lambda: s.posts() == [unrelated])
        finally:
            release.set()
            restored.close()

    def test_two_unknown_channel_sends_require_explicit_repair_after_restart(self):
        from app.chat.jobs_topic import QueueSource

        s = self.session
        destination = ChannelDestination(CHANNEL, 42)
        source = QueueSource(A, 11, 42, "2" * 32)
        attempts = []
        exhausted = threading.Event()
        repair_started, release_repair = threading.Event(), threading.Event()

        def late(method, fields):
            if method == "sendMessage":
                attempts.append(fields)
                if len(attempts) <= 2:
                    s.forum("https://telegram.test/sendMessage", fields)
                    if len(attempts) == 2:
                        exhausted.set()
                    raise TimeoutError
                if len(attempts) == 3:
                    repair_started.set()
                    release_repair.wait(5)
                    raise TimeoutError

        s.channel_request = late

        def start():
            channel = JobsChannel("https://telegram.test", self.root, s.request)
            channel.start(lambda _: True)
            channel.bind(destination)
            channel.update([(source, None)])
            return channel

        channel = start()
        try:
            self.assertTrue(exhausted.wait(6))
            self.assertEqual(self.index()["sources"][str(A)][source.job_id], -1)
        finally:
            channel.close()
        checked = threading.Event()
        reconcile = JobsChannel.reconcile

        def observe(*args):
            reconcile(*args)
            checked.set()

        with patch.object(JobsChannel, "reconcile", observe):
            channel = start()
            try:
                self.assertTrue(checked.wait(5))
                self.assertEqual(len(attempts), 2)
                self.assertTrue(all(not urls(post) for post in s.posts()))
                channel.repair(destination)
                self.assertTrue(repair_started.wait(5))
                channel.repair(destination)
                channel.update([(source, 1)])
                release_repair.set()
                wait_for(lambda: channel.repair_destination is None)
                self.assertEqual(len(attempts), 3)
                channel.repair(destination)
                wait_for(lambda: channel.backlink(source) is not None)
                self.assertEqual(len(attempts), 4)
                self.assertEqual(sum(bool(urls(post)) for post in s.posts()), 1)
                channel.update([])
                wait_for(lambda: self.index()["sources"] == {})
                self.assertEqual(len(s.posts()), 2)
            finally:
                release_repair.set()
                channel.close()

    def test_confirmed_channel_post_is_edited_after_restart_without_resending(self):
        from app.chat.jobs_topic import QueueSource

        s = self.session
        destination = ChannelDestination(CHANNEL, 42)
        source = QueueSource(A, 11, 42, "3" * 32)
        editing = threading.Event()

        def fail_edit(method, fields):
            if method == "editMessageText":
                editing.set()
                raise TimeoutError

        def start():
            worker = JobsChannel("https://telegram.test", self.root, s.request)
            worker.start(lambda _: True)
            worker.bind(destination)
            worker.update([(source, None)])
            return worker

        s.channel_request = fail_edit
        worker = start()
        try:
            self.assertTrue(editing.wait(5))
            post = self.index()["sources"][str(A)][source.job_id]
            self.assertEqual(s.posts()[0]["message_id"], post)
            self.assertFalse(urls(s.posts()[0]))
        finally:
            worker.close()

        s.channel_request = lambda *_: None
        worker = start()
        try:
            wait_for(lambda: worker.backlink(source) is not None)
            self.assertEqual(s.posts()[0]["message_id"], post)
            self.assertEqual(
                sum(method == "sendMessage" for method, _, _ in s.channel_calls), 1
            )
        finally:
            worker.close()

    def test_late_neutral_confirmation_is_not_promoted_after_switch_and_exit(self):
        from app.chat.jobs_topic import QueueSource

        s = self.session
        old = ChannelDestination(CHANNEL, 42)
        new = ChannelDestination(OTHER_CHANNEL, 42)
        source = QueueSource(A, 11, 42, "4" * 32)
        inflight, release = threading.Event(), threading.Event()

        def delay(method, fields):
            if method == "sendMessage" and fields["chat_id"] == CHANNEL:
                inflight.set()
                release.wait(5)

        s.channel_request = delay
        worker = JobsChannel(
            "https://telegram.test",
            self.root,
            s.request,
            verify_retirement=lambda _: True,
        )
        worker.start(lambda _: True)
        try:
            worker.bind(old)
            worker.update([(source, None)])
            self.assertTrue(inflight.wait(5))
            worker.bind(new)
            worker.update([])
            release.set()
            wait_for(
                lambda: any(
                    method == "deleteMessage" for method, _, _ in s.channel_calls
                )
            )
            wait_for(lambda: not s.posts() and not s.posts(OTHER_CHANNEL))
            self.assertFalse(
                any(method == "editMessageText" for method, _, _ in s.channel_calls)
            )
            wait_for(lambda: self.index()["sources"] == {})
        finally:
            release.set()
            worker.close()

    def test_unverified_queued_source_keeps_exhausted_budget_until_cancellation(self):
        s = self.session
        first = s.send_prompt(A, 11, "queued source")
        later = s.send_prompt(B, 12, "eligible source")
        gate, reconciled = threading.Event(), threading.Event()
        attempts = 0
        record = None

        def lose_first_two(method, fields):
            nonlocal attempts
            if method == "sendMessage":
                attempts += 1
                if attempts <= 2:
                    s.forum("https://telegram.test/sendMessage", fields)
                    raise TimeoutError

        def hold(event, groups):
            if event is first:
                groups[A].renderer.submit(gate.wait, 10)

        def initial():
            nonlocal record
            yield [first]
            (record,) = s.store.read()
            key = record.path.stem.partition("-")[2]
            wait_for(
                lambda: attempts >= 2 and self.index()["sources"][str(A)][key] == -1
            )
            self.topics.set_channel_sources({B})
            yield [later]
            wait_for(lambda: any(urls(post) for post in s.posts()))
            self.assertEqual(self.index()["sources"][str(A)][key], -1)
            self.assertEqual(attempts, 3)
            try:
                s.stop()
            finally:
                gate.set()
            yield []

        reconcile = JobsChannel.reconcile

        def observe(display, destination, index, entries, *args):
            reconcile(display, destination, index, entries, *args)
            if any(key[0] == A for key in entries):
                reconciled.set()

        def restart():
            key = record.path.stem.partition("-")[2]
            self.topics.set_channel_sources({A, B})
            self.assertTrue(reconciled.wait(5))
            self.assertEqual(attempts, 3)
            self.assertEqual(self.index()["sources"][str(A)][key], -1)
            self.topics.set_channel_sources({B})
            message = s.forum.messages[A, record.data["progress_id"]]
            yield [self.callback(message, f"cancel:{key}")]
            wait_for(lambda: str(A) not in self.index()["sources"])
            wait_for(lambda: len(s.receipts) == 1)
            self.assertEqual(s.renders, [later["message"]["message_id"]])
            self.assertEqual(attempts, 3)

        s.channel_request = lose_first_two
        try:
            with self.wired(initial(), hold) as run:
                run()
            with (
                patch.object(JobsChannel, "reconcile", observe),
                self.wired(restart(), sources=(B,)) as run,
            ):
                run()
        finally:
            gate.set()

    def test_exact_active_original_keeps_channel_order_in_process_and_after_restart(
        self,
    ):
        self.check_observed_original("running")

    def test_exact_pending_original_waits_in_order_in_process_and_after_restart(self):
        self.check_observed_original("pending")

    def test_reversal_reconciles_confirmed_post_after_lost_edit_response(self):
        s = self.session
        for published in (True, False):
            with (
                self.subTest(published=published),
                tempfile.TemporaryDirectory() as folder,
            ):
                destination = ChannelDestination(CHANNEL, bot_id=BOT, language="en")
                channel = JobsChannel("https://telegram.test", Path(folder), s.request)
                channel.bind(destination)
                index = channel.index((BOT, CHANNEL))
                source = QueueSource(A, 11, 42, uuid4().hex)
                displayed, pending = {}, set()

                def project(visible):
                    channel.update(
                        [(source, None)] if visible else [], live_jobs={source.key}
                    )
                    channel.reconcile(
                        destination, index, channel.entries, displayed, pending
                    )

                project(True)
                post = index.posts[source.key]
                if not published:
                    project(False)
                start = len(s.channel_calls)

                def accept_then_lose(method, fields):
                    if method == "editMessageText":
                        s.forum("https://telegram.test/editMessageText", fields)
                        raise TimeoutError

                with patch.object(s, "channel_request", accept_then_lose):
                    with self.assertRaises(TimeoutError):
                        project(not published)

                forward = forum_message_link(A, 11, 42)
                message = s.forum.messages[CHANNEL, post]
                self.assertEqual(urls(message), [] if published else [forward])
                project(published)
                self.assertEqual(index.posts[source.key], post)
                self.assertEqual(urls(message), [forward] if published else [])
                self.assertEqual(
                    channel.backlink(source),
                    private_message_link(CHANNEL, post) if published else None,
                )
                project(published)
                self.assertEqual(
                    [
                        (method, fields.get("message_id"))
                        for method, fields, _ in s.channel_calls[start:]
                    ],
                    [("editMessageText", post), ("editMessageText", post)],
                )

    def test_known_original_keeps_its_link_during_a_temporary_evidence_gap(self):
        self.check_observed_original("running", temporary_error=True)

    def check_observed_original(self, queue_state, *, temporary_error=False):
        s = self.session
        first = s.send_prompt(A, 11, "original fixture")
        later = s.send_prompt(B, 12, "later fixture")
        original = first["message"]["message_id"]
        prompt = f"prompt-{original}"
        gate, restored_gate = threading.Event(), threading.Event()
        evidence = True

        def interrupt(seed):
            if seed == original:
                raise TimeoutError("fixture stream interrupted after submission")

        def engine(path, *, timeout):
            if path == f"history/{prompt}":
                return {}
            if path == "queue":
                if temporary_error and not evidence:
                    raise error(503, "synthetic engine temporarily unavailable")
                queue = {
                    "queue_running": [[0, "another-running-id"]],
                    "queue_pending": [[0, "another-pending-id"]],
                }
                if evidence:
                    queue[f"queue_{queue_state}"].append([1, prompt])
                return queue
            raise AssertionError(path)

        submit = Bot.submit_job

        def hold_after_original(group, reply, job, argument, progress, **options):
            submit(group, reply, job, argument, progress, **options)
            if (
                reply["reply_parameters"]["message_id"] == original
                and not progress.restored
            ):
                group.renderer.submit(gate.wait, 15)

        def states():
            return [post["text"].split(" · ")[0] for post in s.posts()]

        waiting = lambda count: translate("ja", "jobs_channel_waiting", count=count)
        observed_status = (
            waiting(0)
            if queue_state == "pending"
            else translate("ja", "jobs_channel_active")
        )

        unavailable = translate("ja", "jobs_channel_unavailable")

        def until(check):
            for _ in range(400):
                if check():
                    return
                time.sleep(0.02)
                yield []
            self.fail(f"Recovery projection did not converge: {states()}, {s.renders}")

        def initial():
            yield [first]
            yield from until(
                lambda: states() == [observed_status]
                and any(
                    post.get("text") == translate("en", "job_waiting_engine")
                    for post in s.forum.messages.copy().values()
                )
            )
            yield [later]
            yield from until(lambda: states() == [observed_status, waiting(1)])
            original_post, later_post = s.posts()
            original_id = original_post["message_id"]
            later_id = later_post["message_id"]
            original_source, later_source = s.progress_for(first), s.progress_for(later)
            original_url = private_message_link(CHANNEL, original_id)
            later_url = private_message_link(CHANNEL, later_id)
            yield from until(
                lambda: urls(original_source) == [original_url]
                and urls(later_source) == [later_url]
            )
            initial_index = self.index()
            initial_links = (urls(original_post), urls(later_post))
            self.assertEqual(
                initial_links,
                (
                    [forum_message_link(A, 11, original_source["message_id"])],
                    [forum_message_link(B, 12, later_source["message_id"])],
                ),
            )
            sends = sum(method == "sendMessage" for method, *_ in s.channel_calls)
            nonlocal evidence
            evidence = False
            yield from until(
                lambda: states() == [unavailable, waiting(0)]
                and not urls(original_source)
            )
            self.assertEqual(
                [post["message_id"] for post in s.posts()], [original_id, later_id]
            )
            self.assertEqual([urls(post) for post in s.posts()], [[], initial_links[1]])
            self.assertEqual(urls(later_source), [later_url])
            self.assertEqual(self.index(), initial_index)
            if temporary_error:
                evidence = True
                yield from until(
                    lambda: states() == [observed_status, waiting(1)]
                    and urls(original_source) == [original_url]
                )
                self.assertEqual(
                    [post["message_id"] for post in s.posts()], [original_id, later_id]
                )
                self.assertEqual(tuple(map(urls, s.posts())), initial_links)
                self.assertEqual(urls(later_source), [later_url])
                self.assertEqual(self.index(), initial_index)
                self.assertEqual(
                    sum(method == "sendMessage" for method, *_ in s.channel_calls),
                    sends,
                )
                evidence = False
                yield from until(lambda: states() == [unavailable, waiting(0)])
            self.assertIsNone(s.delivery.render_progress)
            self.assertEqual(s.renders, [original])
            try:
                s.stop()
            finally:
                gate.set()
            yield []

        start = JobsTopics.start

        def hold_restored_renderer(topics, groups):
            groups = tuple(groups)
            groups[0].renderer.submit(restored_gate.wait, 15)
            start(topics, groups)

        def restart():
            nonlocal evidence
            evidence = True
            yield []
            yield from until(
                lambda: Counter(states()) == Counter([observed_status, waiting(1)])
            )
            self.assertIsNone(s.delivery.render_progress)
            self.assertEqual(s.renders, [original])
            evidence = False
            yield from until(
                lambda: Counter(states()) == Counter([unavailable, waiting(0)])
            )
            self.assertEqual(s.renders, [original])
            try:
                s.stop()
            finally:
                restored_gate.set()
            yield []

        s.on_render = interrupt
        try:
            with patch("app.comfy.jobs.comfy_json", side_effect=engine):
                with (
                    patch.object(Bot, "submit_job", hold_after_original),
                    self.wired(initial()) as run,
                ):
                    run()
                with (
                    patch.object(JobsTopics, "start", hold_restored_renderer),
                    self.wired(restart()) as run,
                ):
                    run()
        finally:
            gate.set()
            restored_gate.set()

    def test_original_keeps_queue_position_when_evidence_returns(self):
        session = self.session
        gate = threading.Event()
        original = session.seed(71, group=A, stage="running", prompt_id="original-71")
        progress = session.forum.add(A, 11)["message_id"]
        original.save(progress_id=progress)
        second = session.send_prompt(B, 12, "second synthetic job")
        third = session.send_prompt(B, 12, "third synthetic job")
        session.on_render = lambda _seed: gate.wait(12)
        phase = "unknown"

        def engine(path, *, timeout):
            if path == "history/original-71":
                if phase == "terminal":
                    return {
                        "original-71": {
                            "prompt": [0, "original-71"],
                            "status": {"completed": True, "status_str": "success"},
                            "outputs": {
                                "3": {
                                    "images": [
                                        {
                                            "type": "output",
                                            "subfolder": "",
                                            "filename": "completed.png",
                                        }
                                    ]
                                }
                            },
                        }
                    }
                return {}
            if path == "queue":
                return {
                    "queue_running": [[0, "original-71"]] if phase == "active" else [],
                    "queue_pending": [[0, "original-71"]] if phase == "pending" else [],
                }
            raise AssertionError(path)

        def states():
            return [(post["text"], urls(post)) for post in session.posts()]

        waiting = lambda count: translate("ja", "jobs_channel_waiting", count=count)

        def status(post):
            return post[0].split(" · ")[0]

        def newer_links():
            posts = session.posts()
            records = {
                item.data["progress_id"]: item
                for item in session.store.read()
                if item.data["reply"]["chat_id"] == B
            }
            links = {}
            for post in posts[:2]:
                number = int(urls(post)[0].split("?", 1)[0].rsplit("/", 1)[1])
                self.assertIn(number, records)
                self.assertEqual(urls(post), [forum_message_link(B, 12, number)])
                backlink = private_message_link(CHANNEL, post["message_id"])
                wait_for(lambda: urls(session.forum.messages[B, number]) == [backlink])
                links[post["message_id"]] = (urls(post), backlink)
            return links

        def steps():
            nonlocal phase
            yield []
            full_id = original.path.stem.split("-")[1]
            wait_for(
                lambda: self.topics.cards[A][full_id].progress.needs_recovery
                and not session.idle.pending()
            )
            yield [second, third]
            wait_for(
                lambda: len(states()) == 2
                and all(links for _, links in states())
                and len(session.renders) == 1
            )
            self.assertEqual(status(states()[1]), waiting(1))
            before = newer_links()
            phase = "active"
            yield TimeoutError("synthetic Telegram disconnect")
            yield []

            def reconnected():
                posts = states()
                return (
                    len(posts) == 3
                    and status(posts[1]) == waiting(2)
                    and status(posts[2]) == translate("ja", "jobs_channel_active")
                    and posts[2][1] == [forum_message_link(A, 11, progress)]
                )

            wait_for(reconnected)
            self.assertEqual(newer_links(), before)
            original_post = session.posts()[2]["message_id"]
            wait_for(
                lambda: urls(session.forum.messages[A, progress])
                == [private_message_link(CHANNEL, original_post)]
            )
            self.assertEqual(self.index()["sources"][str(A)][full_id], original_post)
            phase = "pending"

            def pending():
                posts = states()
                return (
                    len(posts) == 3
                    and status(posts[1]) == waiting(2)
                    and status(posts[2]) == waiting(0)
                    and posts[2][1] == [forum_message_link(A, 11, progress)]
                )

            wait_for(pending)
            self.assertEqual(session.posts()[2]["message_id"], original_post)
            self.assertEqual(
                urls(session.forum.messages[A, progress]),
                [private_message_link(CHANNEL, original_post)],
            )
            self.assertEqual(newer_links(), before)
            phase = "terminal"
            wait_for(
                lambda: [status(post) for post in states() if post[1]]
                == [translate("ja", "jobs_channel_active"), waiting(1)]
                and len(session.renders) == 1
            )
            self.assertEqual(newer_links(), before)
            gate.set()
            wait_for(lambda: not states() and not session.idle.pending())
            session.stop()
            yield []

        session.image(session.output / "completed.png", 0)
        try:
            with (
                patch("app.comfy.jobs.comfy_json", side_effect=engine),
                self.wired(steps()) as run,
            ):
                original_poll = session.on_poll

                def maybe_offline(fields):
                    result = original_poll(fields)
                    if isinstance(result, Exception):
                        raise result
                    return result

                session.on_poll = maybe_offline
                run()
        finally:
            gate.set()

    def test_same_saved_job_preserves_budget_if_submit_checkpoint_is_denied(self):
        session = self.session
        job = session.seed(73, group=A)
        job.save(progress_id=session.forum.add(A, 11)["message_id"])
        full_id = job.path.stem.split("-")[1]
        attempts, submitted = [], []
        session.on_render = submitted.append

        def lose(method, fields):
            if method == "sendMessage":
                attempts.append(fields)
                if len(attempts) <= 2:
                    session.forum("https://telegram.test/sendMessage", fields)
                    raise TimeoutError

        session.channel_request = lose

        def first():
            wait_for(lambda: len(attempts) == 2)
            self.assertEqual(self.index()["sources"][str(A)][full_id], -1)
            yield []
            wait_for(
                lambda: not session.idle.pending()
                and (A, full_id) not in self.topics.render_queue
                and not self.channel.dirty
            )
            record = next(
                item for item in session.store.read() if item.path == job.path
            )
            self.assertEqual(
                (record.data["stage"], record.data["prompt_id"]), ("queued", None)
            )
            self.assertFalse(submitted)
            self.assertEqual(self.index()["sources"][str(A)][full_id], -1)
            self.assertFalse(any(map(urls, session.posts())))
            session.stop()
            yield []

        def second():
            yield []
            wait_for(lambda: len(session.receipts) == 1 and not session.idle.pending())
            wait_for(lambda: full_id not in self.index()["sources"].get(str(A), {}))
            self.assertEqual(submitted, [73])
            self.assertFalse(any(map(urls, session.posts())))
            session.stop()
            yield []

        original_write = saved_jobs.write_json

        def denied(path, data):
            if path == job.path and data["stage"] == "running":
                raise PermissionError
            return original_write(path, data)

        with (
            patch.object(saved_jobs, "write_json", side_effect=denied),
            self.wired(first()) as run,
        ):
            run()
        with self.wired(second()) as run:
            run()
        self.assertEqual(len(attempts), 2)
