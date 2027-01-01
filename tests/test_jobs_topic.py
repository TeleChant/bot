"""Exercise the Jobs topic through fake Telegram polling and synthetic renders."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app.chat import updates
from app.chat.jobs_topic import JobsTopics, display_text
from app.chat.shared_prompts import SharedPrompts
from app.comfy import state
from app.messaging.topic_sessions import forum_message_link
from app.translations import CATALOGS, translate
from app.workflow.canvas import prompt_node
from app.workflow.prompts import tidy_prompt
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

    def send_prompt(self, chat, thread, text, **extra):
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

    def set_prompt_canaries(self):
        settings = self.root / f"rooms.{A}.json"
        data = json.loads(settings.read_text())
        data.update(
            forced_prompts={"positive": "group-forced-canary"},
            default_negative="default-negative-canary",
            topic_names={"11": "Synthetic source"},
        )
        settings.write_text(json.dumps(data))
        SharedPrompts(self.root / "forced-prompts.local.json").save_forced_prompts(
            {"positive": "host-shared-canary"}
        )

    def test_interleaving_frozen_notices_cancel_render_and_delivery(self):
        self.set_prompt_canaries()
        s = self.session
        started, first, middle, sending, foreign_tail = (
            threading.Event() for _ in range(5)
        )
        jobs = [
            s.send_prompt(chat, topic, prompt)
            for chat, topic, prompt in (
                (
                    A,
                    11,
                    'A1 <b>portrait</b>, "/Users/fixture/private folder/photo.png", clouds',
                ),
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
                "Job from Synthetic source\n\nA1 <b>portrait</b>, …, clouds",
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
            self.assertEqual(
                direct.data["display_prompt"], "A1 <b>portrait</b>, …, clouds"
            )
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
                A, 14, "cross topic", reply_to_message=source(A, 13, "other thread")
            ),
            s.send_prompt(
                A, 15, "same topic", reply_to_message=source(A, 15, "Local title")
            ),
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
                    "Job from Local title\n\nsame topic",
                ]
            )
            self.assertEqual(
                json.loads(settings.read_text())["topic_names"], {"15": "Local title"}
            )
            release.set()
            wait_for(lambda: len(s.receipts) == len(jobs) and not s.posts(A))

        try:
            self.poll(steps())
        finally:
            release.set()

    def test_quoted_paths_are_redacted_only_from_display(self):
        s = self.session
        cases = [
            ("<b>portrait</b>", """'/Users/fixture/Folder "B"/Private.png'"""),
            ("<b>portrait</b>", '''"fixture models/canary's folder/Private.png"'''),
            (
                "cat's portrait",
                '''"/Users/fixture/Director's SyntheticCanary Cabinet/Photo.png"''',
            ),
            (
                "artist's sketch",
                r'''"C:\Fixture\O'Brien, studio; notes.png"''',
            ),
            ("'90s portrait", '''"/tmp/O'Brien, studio; notes.png"'''),
            ("'90s portrait", '''"relative/O'Brien, studio; notes.png"'''),
            ("portrait", "「relative/Fixture, studio; notes.png」"),
            ("portrait", "“/tmp/Fixture's, studio; notes.png”"),
            ("portrait", "‘/tmp/Director’s, studio; sketch.png’"),
            ("portrait", "‘Director’s folder/Private snapshot.png’"),
            ("'90s portrait", "'O'Brien folder/Private snapshot.png'"),
            ("artist’s sketch", r"'C:\Fixture\O'Brien, studio; notes.png'"),
            ("portrait", r"« \\fixture\share\O'Brien, studio; notes.png »"),
        ]
        prompts = [
            f"{i} {prose}, {path}, red / blue clouds"
            for i, (prose, path) in enumerate(cases)
        ]
        attached = [
            ("肖像‘/tmp/Director’s, studio; sketch.png’青空", "肖像…青空"),
            ("肖像' /tmp/Director's, studio; synthetic-notes.png '青空", "肖像…青空"),
            (
                "portrait＇Director＇s folder/synthetic-notes.png＇clouds",
                "portrait…clouds",
            ),
            ("肖像「素材/O'Brien, studio.png」青空", "肖像…青空"),
            ("portrait“/tmp/O'Brien, studio.png”clouds", "portrait…clouds"),
            ("參考：＂/tmp/花, 桜.png＂、青空", "參考：…、青空"),
        ]
        prompts.extend(f"{i + len(cases)} {raw}" for i, (raw, _) in enumerate(attached))
        prompts.extend(
            (
                "portrait, /tmp/O'Brien, studio; synthetic-notes.png, clouds",
                "'90s portrait, relative folder/notes.png, clouds",
            )
        )
        jobs = [s.send_prompt(A, 11, prompt) for prompt in prompts]
        release = threading.Event()
        s.on_render = lambda _: wait_for(
            lambda: release.is_set() or s.delivery.stop_requested()
        )

        expected = [
            f"{i} {prose}, …, red / blue clouds" for i, (prose, _) in enumerate(cases)
        ]
        expected.extend(
            f"{i + len(cases)} {text}" for i, (_, text) in enumerate(attached)
        )
        expected.extend((None, None))

        def assert_display(expected):
            wait_for(
                lambda: s.texts(A)
                == [
                    "Job from Topic #11" + (f"\n\n{text}" if text else "")
                    for text in expected
                ]
            )
            records = list(s.store.read())
            self.assertEqual(len(records), len(expected))
            for text, record, card in zip(expected, records, s.posts(A)):
                if text is None:
                    self.assertNotIn("display_prompt", record.data)
                    self.assertEqual(
                        card["reply_markup"]["inline_keyboard"][0][0]["url"],
                        forum_message_link(A, 11, record.data["progress_id"]),
                    )
                else:
                    self.assertEqual(record.data["display_prompt"], text)
            index = self.index(A)
            self.assertEqual(set(index), {"chat_id", "thread", "jobs"})
            self.assertEqual(index["chat_id"], A)
            self.assertEqual(index["thread"], s.topics[A])
            self.assertEqual(
                set(index["jobs"]),
                {r.path.stem.split("-", 1)[1] for r in records},
            )
            for entry in index["jobs"].values():
                self.assertEqual(set(entry), {"card", "notice", "wait", "waiting"})
                self.assertIs(type(entry["waiting"]), bool)
                for key in ("card", "notice", "wait"):
                    self.assertTrue(entry[key] is None or type(entry[key]) is int)
            self.assertTrue(all("parse_mode" not in post for post in s.posts(A)))

        def steps():
            yield jobs
            assert_display(expected)
            wait_for(lambda: len(s.generated) == 1)
            s.stop()
            release.set()
            yield []

        try:
            self.poll(steps())
        finally:
            release.set()

        remaining = list(s.store.read())
        expected_by_message = {
            job["message"]["message_id"]: display
            for job, display in zip(jobs, expected)
        }
        remaining_display = [
            expected_by_message[record.data["reply"]["reply_parameters"]["message_id"]]
            for record in remaining
        ]
        self.assertIn(remaining_display, (expected, expected[1:]))

        def restart():
            assert_display(remaining_display)
            yield []
            wait_for(lambda: len(s.receipts) == len(jobs) and not s.posts(A))

        self.poll(restart())
        self.assertEqual(
            [positive for positive, _ in s.generated],
            [tidy_prompt(prompt) for prompt in prompts],
        )

    def test_restore_repairs_a_missing_card_suffix_and_relinks_progress(self):
        s = self.session
        records = [
            s.seed(21, group=A, display_prompt="first prompt"),
            s.seed(22, group=A, thread=12),
            s.seed(23, group=A, thread=13, display_prompt={"malformed": "never show"}),
        ]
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
        jobs = s.send_prompt(A, 12, "/jobs")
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
            yield [jobs]
            record = next(
                record
                for record in s.store.read()
                if record.data["update_id"] == foreign["update_id"]
            )
            job_id = record.path.stem.split("-", 1)[1]
            self.assertTrue(
                any(
                    chat == A
                    and post.get("message_thread_id") == 12
                    and post["from"]["is_bot"]
                    and post["text"] == f"{job_id} · Pending"
                    for (chat, _), post in s.forum.messages.copy().items()
                )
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

    def test_labels_in_all_locales_and_plain_path_redaction(self):
        for key in ("name", "source", "wait", "progress", "no_progress", "general"):
            values = {catalog[f"jobs_topic_{key}"] for catalog in CATALOGS.values()}
            self.assertGreaterEqual(len(values), 3)
        text = display_text(
            '<b>literal</b>, "/Users/fixture/hidden photo.png", C:\\Fixture Folder\\secret.png,'
            "\n./relative/folder/file.png, \\\\fixture\\share\\canary, cloud"
        )
        self.assertEqual(text, "<b>literal</b>, …, …,\n…, …, cloud")
        self.assertEqual(
            display_text(
                'portrait, "fixture models/canary folder/model.safetensors", clouds'
            ),
            "portrait, …, clouds",
        )
        self.assertEqual(display_text("red / blue"), "red / blue")
        self.assertLessEqual(len(display_text("🌱" * 5000).encode("utf-16-le")), 2800)

    def test_quoted_paths_and_plain_text(self):
        for raw, expected in (
            (
                "A cat's portrait and the dogs' toys",
                "A cat's portrait and the dogs' toys",
            ),
            ("'90s portrait and 紅 / 藍", "'90s portrait and 紅 / 藍"),
            ("“紅 / 藍”, 「portrait, clouds」", "“紅 / 藍”, 「portrait, clouds」"),
            (
                """A cat's portrait, 'relative/My "Photo", studio; notes.png', clouds""",
                "A cat's portrait, …, clouds",
            ),
            (
                """The dogs' toys,"/tmp/O'Brien, studio; notes.png", clouds""",
                "The dogs' toys,…, clouds",
            ),
            ("portrait'/tmp/hidden photo.png'clouds", "portrait…clouds"),
            ("portrait'folder/hidden photo.png'clouds", "portrait…clouds"),
            ("""portrait"fixture models/hidden photo.png"clouds""", "portrait…clouds"),
            (
                """portrait, 'folder "label"/image with space.png', clouds""",
                "portrait, …, clouds",
            ),
            (
                """portrait, 'folder 「label」/image with space.png', clouds""",
                "portrait, …, clouds",
            ),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(display_text(raw), expected)

        for prose, path in (
            ("'90s portrait", '''"/tmp/O'Brien, studio; notes.png"'''),
            ("'90s portrait", '''"relative/O'Brien, studio; notes.png"'''),
            ("'90s portrait", r'''"C:\Fixture\O'Brien, studio; notes.png"'''),
            ("'90s portrait", r'''"\\Fixture\share\O'Brien, studio; notes.png"'''),
            ("portrait", "“relative/O'Brien, studio; notes.png”"),
            ("‘90s portrait", "“relative/O’Brien, studio; notes.png”"),
            ("portrait", """‘relative/Fixture "notes"; studio.png’"""),
            ("portrait", "「relative/Fixture, studio; notes.png」"),
            ("portrait", "『relative/Fixture’s, studio; notes.png』"),
            ("portrait", "«C:/Fixture's, studio; notes.png»"),
            ("portrait", "＂/tmp/Fixture's, studio; notes.png＂"),
            ("portrait", "＇relative/Fixture, studio; notes.png＇"),
        ):
            with self.subTest(prose=prose, path=path):
                self.assertEqual(
                    display_text(f"{prose}, {path}, clouds"), f"{prose}, …, clouds"
                )

        for group, cases in (
            (
                "single quotes",
                (
                    (
                        "portrait, '/tmp/O'Brien, studio; sketch.png', clouds",
                        "portrait, …, clouds",
                    ),
                    (
                        "portrait, '/tmp/O'Brien/Private, studio; notes.png', clouds",
                        "portrait, …, clouds",
                    ),
                    (
                        "portrait, 'O'Brien/Private snapshot.png', clouds",
                        "portrait, …, clouds",
                    ),
                    (
                        "portrait, ‘Director’s/Private snapshot.png’, clouds",
                        "portrait, …, clouds",
                    ),
                    (
                        "portrait, ‘/tmp/Director’s, studio; sketch.png’, clouds",
                        "portrait, …, clouds",
                    ),
                    ("肖像‘/tmp/Director’s, studio; sketch.png’青空", "肖像…青空"),
                    ("肖像‘Director’s folder/Private snapshot.png’青空", "肖像…青空"),
                    ("肖像'Director's folder/synthetic-notes.png'青空", "肖像…青空"),
                    (
                        "portrait＇\u202f/tmp/Director＇s, studio.png\u202f＇clouds",
                        "portrait…clouds",
                    ),
                    (
                        "portrait'folder/O'Brien.png'clouds 'at dusk'",
                        "portrait…clouds 'at dusk'",
                    ),
                ),
            ),
            (
                "localized quotes",
                (
                    ("肖像「素材/O'Brien, studio.png」青空", "肖像…青空"),
                    (
                        "portrait『C:/Fixture/O’Brien, studio.png』clouds",
                        "portrait…clouds",
                    ),
                    (
                        r"portrait「\\fixture\share\O'Brien, studio.png」clouds",
                        "portrait…clouds",
                    ),
                    (
                        "portrait, «\u00a0/tmp/sky; dusk.png\u00a0», bleu",
                        "portrait, …, bleu",
                    ),
                    ("參考：＂/tmp/花, 桜.png＂、青空", "參考：…、青空"),
                ),
            ),
            (
                "ordinary text",
                (
                    (
                        "'90s portrait, 'tmp/O'Brien, notes.png', clouds",
                        "'90s portrait, …, clouds",
                    ),
                    (
                        "'90s portrait, relative/notes.png, 'at dusk'",
                        "'90s portrait, …, 'at dusk'",
                    ),
                    (
                        "artist's portrait, relative/notes.png, 'at dusk'",
                        "artist's portrait, …, 'at dusk'",
                    ),
                    (
                        "portrait, /tmp/O'Brien/Private.png, 'at dusk'",
                        "portrait, …, 'at dusk'",
                    ),
                    ("portrait, O'Brien/Private.png, clouds", "portrait, …, clouds"),
                    (
                        "red / blue, relative/notes.png, clouds",
                        "red / blue, …, clouds",
                    ),
                    ("portrait ./relative/notes.png, clouds", "portrait …, clouds"),
                    (
                        "The dogs' toys, artist’s sketch, and red / blue",
                        "The dogs' toys, artist’s sketch, and red / blue",
                    ),
                    ("<b>肖像</b>「素材/O'Brien, studio.png」青空", "<b>肖像</b>…青空"),
                    (
                        "背景用「紅 / 藍」和« une phrase »",
                        "背景用「紅 / 藍」和« une phrase »",
                    ),
                ),
            ),
            (
                "uncertain path boundary",
                (
                    ("portrait, ‘/tmp/Director’s, studio; sketch.png, clouds", None),
                    ("portrait, ‘/tmp/sample.png’s, studio; sketch.png, clouds", None),
                    (
                        "portrait, /tmp/O'Brien, studio; synthetic-notes.png, clouds",
                        None,
                    ),
                    ("portrait「素材/O'Brien, studio.png", None),
                    ("'90s portrait, relative folder/notes.png, clouds", None),
                    ("first line\nrelative folder/notes.png\nclouds", None),
                ),
            ),
        ):
            for raw, expected in cases:
                with self.subTest(group=group, raw=raw):
                    self.assertEqual(display_text(raw), expected)
