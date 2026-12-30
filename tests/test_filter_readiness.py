import html
import io
import json
import os
import re
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack, nullcontext
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image

import bot
import telegram_api
from tests.fake_telegram import FakeTransport


class FilterReadinessTest(unittest.TestCase):
    chat = -101
    other_chat = -102
    admin = 8
    panel = 31
    api = "https://telegram.test/api"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(bot, "start_comfy"))
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.tagger = self.root / "tagger.json"
        self.catalog = set()
        self.admins = {(self.chat, self.admin), (self.other_chat, self.admin)}
        self.idle = bot.IdleTimer(5)
        self.executor = Mock()
        stack.enter_context(
            patch.multiple(
                bot,
                ROOMS_FILE=self.root / "rooms.json",
                TAG_WORKFLOW=self.tagger,
                WORKFLOW=Path(bot.__file__).parent
                / "examples/text-to-image-hires.json",
                OUTPUT=self.root,
                INPUT=self.root,
            )
        )
        self.requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(
            patch.object(
                telegram_api, "_active_transport", FakeTransport(self.requests)
            )
        )
        self.group = self.load()
        self.other = self.load(self.other_chat)
        for group in (self.group, self.other):
            group.initialized = True
            group.bot_id = 9
            group.rooms = {bot.SETTINGS: {"thread": 17}}
            group.save_generation_settings(content_filter_terms=["cat"])

    def load(self, chat=-101):
        return bot.Bot(self.api, chat, self.idle, self.executor, SimpleQueue())

    def request(self, url, fields=None, **kwargs):
        if "/object_info/" in url:
            node = url.rsplit("/", 1)[-1]
            return {node: {"name": node}} if node in self.catalog else {}
        if url.endswith("/getChatMember"):
            authorized = (fields["chat_id"], fields["user_id"]) in self.admins
            return {"result": {"status": "administrator" if authorized else "member"}}
        return {"result": {"message_id": self.panel}}

    def write_tagger_workflow(self):
        self.tagger.write_bytes(
            (Path(bot.__file__).parent / "examples/image-to-text.json").read_bytes()
        )

    def click(self, action, *, group=None, chat=None, actor=None, thread=17):
        group = group or self.group
        chat = chat or group.chat_id
        scope = f"{chat:x}:{action}"
        message = {
            "message_id": self.panel,
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "from": {"id": 9},
            "reply_markup": {
                "inline_keyboard": [[{"callback_data": f"filter:{scope}"}]]
            },
        }
        if thread is not None:
            message["message_thread_id"] = thread
        group.handle_callback(
            {
                "id": "filter",
                "from": {"id": actor or self.admin},
                "message": message,
                "data": f"filter:{scope}",
            }
        )

    def shown_cards(self, action="show", **options):
        self.requests.reset_mock()
        self.click(action, **options)
        return [
            call.args[1]
            for call in self.requests.call_args_list
            if call.args[0].endswith("/sendMessage")
        ]

    def copied(self, card):
        self.assertEqual(card["parse_mode"], "HTML")
        text = html.unescape(re.sub(r"</?pre>", "", card["text"]))
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
        return html.unescape(re.search(r"<pre>(.*)</pre>", card["text"], re.S)[1])

    def test_show_terms_uses_copyable_card_in_original_topic_without_changes(self):
        terms = ["zebra", "後製字樣", "two words", "a & <b>"]
        self.group.save_generation_settings(
            content_filter_terms=terms, content_filter_enabled=True
        )
        self.other.save_generation_settings(content_filter_terms=["other group"])
        before = dict(self.group.generation_settings)
        rooms = bot.group_rooms_file(self.chat).read_bytes()
        _, keyboard = self.group.filter_view()
        self.assertIn(
            f"filter:{self.chat:x}:show",
            [entry["callback_data"] for row in keyboard for entry in row],
        )
        (card,) = self.shown_cards()
        self.assertEqual((card["chat_id"], card["message_thread_id"]), (self.chat, 17))
        self.assertEqual(self.copied(card), "\n".join(terms))
        self.assertEqual(self.group.generation_settings, before)
        self.assertEqual(bot.group_rooms_file(self.chat).read_bytes(), rooms)
        (card,) = self.shown_cards(group=self.other)
        self.assertEqual(card["chat_id"], self.other_chat)
        self.assertEqual(self.copied(card), "other group")

    def test_show_terms_follows_the_panel_to_another_topic_or_general(self):
        for thread in (99, None):
            with self.subTest(thread=thread):
                (card,) = self.shown_cards(thread=thread)
                self.assertEqual(card["chat_id"], self.chat)
                self.assertEqual(card.get("message_thread_id"), thread)

    def test_show_terms_is_not_redirected_when_the_topic_was_deleted(self):
        def request(url, fields=None, **kwargs):
            if url.endswith("/sendMessage"):
                body = b'{"description": "Bad Request: message thread not found"}'
                raise HTTPError(url, 400, "Bad Request", {}, io.BytesIO(body))
            return self.request(url, fields, **kwargs)

        with (
            patch.object(self.requests, "side_effect", request),
            self.assertLogs(level="WARNING"),
        ):
            (card,) = self.shown_cards(thread=99)
            self.group.tuning.pump()
        self.assertEqual((card["chat_id"], card["message_thread_id"]), (self.chat, 99))
        self.assertEqual(
            sum(
                call.args[0].endswith("/sendMessage")
                for call in self.requests.call_args_list
            ),
            1,
        )

    def test_show_terms_requires_admin_and_matching_group(self):
        self.assertEqual(self.shown_cards(actor=99), [])
        self.assertEqual(self.shown_cards(chat=self.other_chat), [])

    def test_show_empty_terms_says_not_set(self):
        self.group.save_generation_settings(content_filter_terms=[])
        (card,) = self.shown_cards()
        self.assertIn(self.group.tr("filter_terms_unset"), card["text"])
        self.assertNotIn("<pre>", card["text"])

    def test_long_terms_continue_in_order_and_paste_back(self):
        for terms in (
            [f"term {number:04}" for number in range(1200)],
            [chr(0x20000 + number) * 9 for number in range(600)],
        ):
            with self.subTest(first=terms[0]):
                self.group.save_generation_settings(content_filter_terms=terms)
                cards = self.shown_cards()
                self.assertGreater(len(cards), 1)
                pasted = "\n".join(map(self.copied, cards))
                self.assertEqual(pasted, "\n".join(terms))
                self.assertEqual(bot.parse_terms(pasted), terms)
        self.group.save_generation_settings(content_filter_terms=["x" * 9000])
        self.assertEqual("".join(map(self.copied, self.shown_cards())), "x" * 9000)

    def edit_terms(self, text):
        """Reply to an edit prompt and return the messages the bot sends."""
        self.group.filter_inputs[90] = bot.FilterInput(
            self.admin,
            17,
            self.panel,
            self.group.generation_settings.get("content_filter_revision", 0),
        )
        self.requests.reset_mock()
        place = {"chat_id": self.chat, "message_thread_id": 17}
        message = {
            "message_id": 91,
            "message_thread_id": 17,
            "chat": {"id": self.chat, "type": "supergroup", "is_forum": True},
            "from": {"id": self.admin},
            "reply_to_message": {"message_id": 90, "from": {"id": 9}},
        }
        self.assertTrue(self.group.handle_filter_input(message, text, place))
        return [
            call.args[1]["text"]
            for call in self.requests.call_args_list
            if call.args[0].endswith("/sendMessage")
        ]

    def test_edit_rejects_terms_that_would_split_across_cards(self):
        limit = bot.FILTER_CARD_LIMIT
        group, prompt = self.group, 90
        group.save_generation_settings(content_filter_terms=["cat"])
        # The stored form counts: U+FDFA expands to 18 characters and U+20000 uses
        # two UTF-16 units.
        for text in (
            "x" * (limit + 1),
            "dog\n" + "x" * (limit + 1),
            "\ufdfa" * (limit // 18 + 1),
            "\U00020000" * (limit // 2 + 1),
        ):
            with self.subTest(text=text[:4]):
                before = dict(group.generation_settings)
                self.assertEqual(
                    self.edit_terms(text),
                    [group.tr("filter_term_too_long", limit=limit)],
                )
                self.assertEqual(group.generation_settings, before)
                self.assertEqual(self.load().generation_settings, before)
                self.assertIn(prompt, group.filter_inputs)

        terms = ["x" * limit, "dog"]
        self.edit_terms("\n".join(terms))
        self.assertEqual(group.generation_settings["content_filter_terms"], terms)
        self.assertNotIn(prompt, group.filter_inputs)
        pasted = "\n".join(map(self.copied, self.shown_cards()))
        self.assertEqual(bot.parse_terms(pasted), terms)

    def test_cards_of_an_already_saved_long_term_cannot_be_pasted_back(self):
        limit = bot.FILTER_CARD_LIMIT
        words = "word " * (limit // 5)  # The first card ends with a space.
        for terms, shorter in (
            (["x" * (limit + 1)], ["x" * limit]),
            (["x" * 4095], ["x" * 100]),
            (["cat", "x" * (limit + 1), "dog"], ["cat", "dog"]),
            # The second part repeats another term, so parsing drops it.
            (["x", "x" * (limit + 1)], ["x"]),
            ([words + "end"], ["word", "end"]),
        ):
            with self.subTest(lengths=[len(term) for term in terms]):
                self.group.save_generation_settings(content_filter_terms=terms)
                before = dict(self.group.generation_settings)
                pasted = "\n".join(map(self.copied, self.shown_cards()))
                self.assertEqual(
                    self.edit_terms(pasted),
                    [self.group.tr("filter_term_too_long", limit=limit)],
                )
                self.assertEqual(self.group.generation_settings, before)
                self.edit_terms("\n".join(shorter))
                self.assertEqual(
                    self.group.generation_settings["content_filter_terms"], shorter
                )

    def test_edit_can_replace_a_malformed_saved_list(self):
        self.group.save_generation_settings(content_filter_terms=[None, "cat, dog"])
        self.edit_terms("cat\ndog")
        self.assertEqual(
            self.group.generation_settings["content_filter_terms"], ["cat", "dog"]
        )

    def test_rate_limited_card_resumes_without_skipping_or_repeating(self):
        terms = [f"term {number:04}" for number in range(1200)]
        self.group.save_generation_settings(content_filter_terms=terms)
        delivered, attempts = [], 0

        def request(url, fields=None, **kwargs):
            nonlocal attempts
            if url.endswith("/sendMessage"):
                attempts += 1
                if attempts == 2:
                    body = b'{"parameters": {"retry_after": 7}}'
                    raise HTTPError(url, 429, "Limited", {}, io.BytesIO(body))
                delivered.append(fields)
            return self.request(url, fields, **kwargs)

        with patch.object(self.requests, "side_effect", request):
            self.click("show")
            self.assertEqual(len(delivered), 1)
            self.group.tuning.not_before = 0
            self.group.tuning.pump()
        self.assertEqual("\n".join(map(self.copied, delivered)), "\n".join(terms))

    def test_filter_back_cancels_only_matching_input_even_when_delete_fails(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.check_filter_back(legacy)

    def check_filter_back(self, legacy):
        second_admin = 18
        self.admins.add((self.chat, second_admin))
        self.group, self.other = self.load(), self.load(self.other_chat)
        groups = {item.chat_id: item for item in (self.group, self.other)}
        self.group.save_generation_settings(
            content_filter_terms=["cat"], content_filter_enabled=True
        )
        sent, deleted, next_id = {}, [], 100

        def request(url, fields=None, **kwargs):
            nonlocal next_id
            if url.endswith("/deleteMessage"):
                self.assertEqual(len(self.group.filter_inputs), 2)
                deleted.append((fields["chat_id"], fields["message_id"]))
                raise HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"{}"))
            if url.endswith("/sendMessage") and fields.get("reply_markup", {}).get(
                "force_reply"
            ):
                next_id += 1
                sent[next_id] = fields["text"]
                return {"result": {"message_id": next_id}}
            if url.endswith("/deleteMessages"):
                deleted.append((fields["chat_id"], *fields["message_ids"]))
            return self.request(url, fields, **kwargs)

        def message(chat, msg_id, thread=17):
            return {
                "message_id": msg_id,
                "message_thread_id": thread,
                "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            }

        def callback(group, actor, panel, action, thread=17):
            _, markup = group.filter_view()
            if legacy:
                markup[-1][0]["callback_data"] = "menu:main"
            callback_data = (
                "menu:main"
                if legacy and action == "back"
                else f"filter:{group.chat_id:x}:{action}"
            )
            panel_message = {
                **message(group.chat_id, panel, thread),
                "from": {"id": 9},
                "reply_markup": {"inline_keyboard": markup},
            }
            bot.handle_update(
                {
                    "callback_query": {
                        "id": "callback",
                        "from": {"id": actor},
                        "message": panel_message,
                        "data": callback_data,
                    }
                },
                groups,
                self.load,
                self.api,
                "test",
                9,
            )

        def answer(prompt, actor, user_message_id, text):
            original = {
                **message(self.chat, prompt),
                "from": {"id": 9},
                "text": sent[prompt],
            }
            bot.handle_update(
                {
                    "message": {
                        **message(self.chat, user_message_id),
                        "from": {"id": actor},
                        "text": text,
                        "reply_to_message": original,
                    }
                },
                groups,
                self.load,
                self.api,
                "test",
                9,
            )

        # Simulate a still-visible panel after restart; no pending input is
        # inferred from its keyboard alone.
        self.requests.side_effect = request
        with patch.object(bot.Bot, "queue_job") as generation:
            callback(self.group, self.admin, self.panel, "back")
            self.assertEqual(deleted, [])
            callback(self.group, self.admin, self.panel, "edit")
            first = next_id
            callback(self.group, second_admin, self.panel, "edit")
            second = next_id
            callback(self.group, self.admin, self.panel + 1, "edit")
            different_panel = next_id
            callback(self.other, self.admin, self.panel, "edit")
            different_chat = next_id
            callback(self.group, self.admin, self.panel, "back", thread=99)
            callback(self.group, 45, self.panel, "back")
            self.assertFalse(deleted)

            callback(self.group, self.admin, self.panel, "back")
            callback(self.group, self.admin, self.panel, "back")
            self.assertEqual(deleted, [(self.chat, first)])
            self.assertEqual(set(self.group.filter_inputs), {second, different_panel})
            self.assertIn(different_chat, self.other.filter_inputs)
            answer(first, self.admin, 201, "elephant")
            self.assertIn(
                self.group.tr("filter_input_stale"),
                self.requests.call_args.args[1]["text"],
            )
            self.assertEqual(
                self.group.generation_settings["content_filter_terms"], ["cat"]
            )
            self.assertTrue(self.group.generation_settings["content_filter_enabled"])

            callback(self.group, self.admin, self.panel, "edit")
            renewed = next_id
            answer(renewed, self.admin, 202, "dog")
            self.assertEqual(deleted[-1], (self.chat, renewed, 202))
            self.assertEqual(
                self.group.generation_settings["content_filter_terms"], ["dog"]
            )
            self.assertNotIn(renewed, self.group.filter_inputs)
            self.assertIn(second, self.group.filter_inputs)
            self.assertEqual(
                self.other.generation_settings["content_filter_terms"], ["cat"]
            )
            generation.assert_not_called()

    def prepare_probe(self):
        future = Future()
        self.executor.submit.return_value = future
        self.click("image-on")
        self.assertIs(self.group.filter_probe.future, future)
        return future

    def test_missing_installing_failed_and_success_keep_output_off_until_inference(
        self,
    ):
        self.click("on")
        self.assertTrue(self.group.generation_settings["content_filter_enabled"])
        self.assertFalse(self.group.filter_output_enabled())
        self.click("image-on")
        self.assertIn(
            self.group.tr("filter_requires_tagger"),
            self.requests.call_args.args[1]["text"],
        )
        self.executor.submit.assert_not_called()

        # Workflow exists during installation, but one necessary node is not registered yet.
        self.write_tagger_workflow()
        self.catalog.add("WDTagger")
        self.click("image-on")
        self.assertIn(
            self.group.tr("filter_tagger_unavailable"),
            self.requests.call_args.args[1]["text"],
        )
        self.executor.submit.assert_not_called()

        self.catalog.add("PreviewAny")
        failed = self.prepare_probe()
        self.assertIn(
            self.group.tr("filter_probe_running"),
            self.requests.call_args.args[1]["text"],
        )
        self.assertFalse(self.load().filter_output_enabled())
        self.click("image-on")
        self.executor.submit.assert_called_once()
        failed.set_exception(bot.ComfyError("generation_failed"))
        self.group.tick_filter_probe()
        self.assertIn(
            self.group.tr("filter_probe_failed"),
            self.requests.call_args.args[1]["text"],
        )
        self.assertFalse(self.load().filter_output_enabled())

        passed = self.prepare_probe()
        self.executor.submit.assert_called_with(bot.verify_tagger, 0.35)
        passed.set_result(None)
        self.group.tick_filter_probe()
        self.assertTrue(self.load().filter_output_enabled())
        self.assertFalse(self.load(self.other_chat).filter_output_enabled())
        self.click("off")
        self.assertFalse(self.load().generation_settings["content_filter_enabled"])
        self.assertTrue(self.load().filter_output_enabled())

    def test_recheck_permission_at_probe_completion_and_keep_groups_isolated(self):
        self.write_tagger_workflow()
        self.catalog.update(("WDTagger", "PreviewAny"))
        self.click("image-on", group=self.other, chat=self.chat)
        self.click("image-on", actor=22)
        self.executor.submit.assert_not_called()
        future = self.prepare_probe()
        self.admins.remove((self.chat, self.admin))
        future.set_result(None)
        self.group.tick_filter_probe()
        self.assertIn(
            self.group.tr("filter_probe_stale"), self.requests.call_args.args[1]["text"]
        )
        self.assertFalse(self.load().filter_output_enabled())
        self.assertFalse(self.load(self.other_chat).filter_output_enabled())

    def test_prompt_only_blocks_without_tagger_and_output_only_checks_actual_results(
        self,
    ):
        self.click("on")
        allowed = bot.build_workflow(bot.load_workflow(), "lighthouse")
        denied = bot.build_workflow(bot.load_workflow(), "cat")
        self.assertEqual(
            self.group.prepare_render(allowed), self.group.render_and_reply
        )
        with self.assertRaisesRegex(bot.ComfyError, "filter_prompt_blocked"):
            self.group.prepare_render(denied)

        self.write_tagger_workflow()
        self.catalog.update(("WDTagger", "PreviewAny"))
        future = self.prepare_probe()
        future.set_result(None)
        self.group.tick_filter_probe()
        self.click("off")
        restarted = self.load()
        self.assertTrue(restarted.filter_output_enabled())
        job = restarted.prepare_render(denied)
        path = self.root / "first.png"
        Image.new("RGB", (16, 16)).save(path)
        progress = Mock()
        output = next(
            str(node["id"]) for node in denied["nodes"] if node["type"] == "SaveImage"
        )
        for tags in ("cat", bot.ComfyError("generation_failed")):
            with (
                patch.object(
                    bot,
                    "render",
                    return_value=[
                        (
                            {"filename": path.name, "subfolder": "", "type": "output"},
                            (output, 0, 1),
                        )
                    ],
                ),
                patch.object(bot, "tag_image", side_effect=[tags]) as tagger,
                patch.object(bot, "send_photo") as photo,
            ):
                job({"reply_parameters": {"message_id": 72}}, denied, progress)
                tagger.assert_called_once_with("first.png [output]", 0.35, progress)
                photo.assert_not_called()

    def test_probe_requires_a_completed_tagger_graph_and_accepts_empty_tags(self):
        records = [
            {
                "status": {"status_str": "error", "completed": True},
                "outputs": {"3": {"text": [""]}},
            },
            {
                "status": {"status_str": "success", "completed": True},
                "outputs": {"3": {"text": [""]}},
            },
        ]
        self.requests.side_effect = [{"job": record} for record in records]

        created = []
        temporary_file = bot.tempfile.NamedTemporaryFile

        def temporary(*args, **kwargs):
            self.assertIs(kwargs["delete"], False)
            file = temporary_file(*args, **kwargs)
            created.append(file)
            return file

        def run(graph, progress):
            self.assertEqual(graph["2"]["class_type"], "WDTagger")
            self.assertTrue(created[-1].closed)
            with Image.open(self.root / graph["1"]["inputs"]["image"]) as sample:
                self.assertEqual(sample.size, (32, 32))
            return {"prompt_id": "job"}

        with (
            patch.object(bot, "run_workflow", side_effect=run),
            patch.object(bot.tempfile, "NamedTemporaryFile", side_effect=temporary),
        ):
            with self.assertRaises(bot.ComfyError):
                bot.verify_tagger(0.35)
            self.assertFalse(Path(created[-1].name).exists())
            bot.verify_tagger(0.35)
            self.assertFalse(Path(created[-1].name).exists())
        self.assertFalse(list(self.root.glob("telegram-*.png")))

    def test_install_docs_start_onboarding_only_for_uninitialized_group(self):
        host_setup = Mock()
        self.group.initialized = True
        groups = {self.chat: self.group}
        message = {
            "chat": {"type": "supergroup", "is_forum": True, "id": self.chat},
            "text": "/start",
            "message_id": 405,
            "from": {"id": self.admin},
        }
        with patch.object(bot, "comfy_configured", return_value=True):
            dispatch = lambda msg: bot.handle_update(
                {"message": msg}, groups, self.load, self.api, "test_bot", 9, host_setup
            )
            dispatch(message)
            host_setup.begin.assert_not_called()
            self.assertIn(
                "already set up",
                [
                    call.args[1]["text"]
                    for call in self.requests.call_args_list
                    if call.args[0].endswith("/sendMessage")
                ][-1],
            )
            self.admins.add((-103, self.admin))
            dispatch({**message, "chat": {**message["chat"], "id": -103}})
        host_setup.begin.assert_called_once()

    def test_the_choice_decides_what_the_installer_gets(self):
        """The old settings for options have no effect any more."""
        import telegram_setup
        from setup_host import SetupPlan

        offered = SetupPlan((), {}, base=("SDXL",))
        old = {"COMFY_SETUP_WITH_TAGGER": "1", "COMFY_SETUP_WITH_UPSCALE": "1"}
        for env in ({}, old):
            for choice, expected in (
                (0, (False, False)),
                (1, (True, False)),
                (2, (False, True)),
                (3, (True, True)),
            ):
                with (
                    self.subTest(env=env, choice=choice),
                    patch.dict(os.environ, env),
                    patch.object(
                        telegram_setup, "file_lock", return_value=nullcontext()
                    ),
                    patch.object(
                        telegram_setup, "setup", return_value=offered
                    ) as installer,
                ):
                    telegram_setup.host_setup(self.root)
                    args, _ = installer.call_args.args  # A check looks at everything.
                    self.assertEqual((args.upscale, args.tagger), (True, True))
                    self.assertTrue(installer.call_args.kwargs["preview"])
                    telegram_setup.host_setup(self.root, offered, choice, lambda: True)
                    for call in installer.call_args_list[1:]:
                        args, root = call.args
                        self.assertEqual((args.upscale, args.tagger), expected)
                        self.assertEqual(root, self.root)
