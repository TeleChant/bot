from queue import SimpleQueue
from urllib.parse import urlsplit
from unittest.mock import patch

import bot
import telegram_api
from group_join import GROUP_REQUEST_ID, PICK_GROUP, RECHECK_GROUP, GroupJoin, join_link
from owner_language import OwnerLanguage
from translations import translate
from tests.test_telegram_setup import SetupCase

CHAT = -101
BOT_ID = 42
OWNER = {"id": 7, "language_code": "en"}
RIGHTS = {
    "status": "administrator",
    "can_manage_topics": True,
    "can_delete_messages": True,
}
OPEN_ROOMS = bot.Bot.open_rooms


class GroupJoinTest(SetupCase):
    def setUp(self):
        super().setUp()
        self.chat = {"id": CHAT, "type": "supergroup", "is_forum": True}
        self.member = RIGHTS.copy()
        self.topics = {}
        self.ready = True
        self.anonymous = False
        self.private_messages = {}
        self.reply_keyboard = {}
        self.message_id = 100
        self.private = bot.PrivatePromptSettings(
            "api",
            self.groups,
            bot.SharedPrompts(self.root / "prompts.json"),
            self.route.is_owner,
        )
        self.languages = OwnerLanguage(self.root / "owner.local.json")
        self.languages.sync_owner(OWNER["id"])
        self.languages.choose(OWNER["id"], "zh-Hant")
        self.private.languages = self.languages
        self.route.initial_language = self.languages.for_group
        self.join = GroupJoin(
            "api",
            telegram_api.request,
            "qa_bot",
            BOT_ID,
            self.groups,
            self.create_group,
            self.route,
            menu=self.private.menu,
            languages=self.languages,
        )
        self.private.group_join = self.join
        for patcher in (
            patch.object(bot.Bot, "open_rooms", OPEN_ROOMS),
            patch.object(bot, "tag_workflow_configured", return_value=False),
            patch.object(bot, "comfy_configured", return_value=True),
            patch.object(bot, "comfy_queue", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def create_group(self, chat_id):
        return bot.Bot("api", chat_id, bot.IdleTimer(15), None, SimpleQueue())

    def telegram(self, url, fields=None, **kwargs):
        method = urlsplit(url).path.rsplit("/", 1)[-1]
        result = super().telegram(url, fields, **kwargs)
        chat_id = fields.get("chat_id")
        if chat_id is not None and chat_id > 0:
            messages = self.private_messages.setdefault(chat_id, {})
            if method == "sendMessage":
                messages[result["result"]["message_id"]] = fields.copy()
                markup = fields.get("reply_markup", {})
                if "keyboard" in markup or markup.get("remove_keyboard"):
                    self.reply_keyboard[chat_id] = markup.get("keyboard")
            elif method == "editMessageText":
                messages[fields["message_id"]] = fields.copy()
            elif method == "deleteMessage":
                messages.pop(fields["message_id"], None)
        if method == "getChat":
            return {"result": self.chat.copy()}
        if method == "getChatMember":
            if fields["user_id"] == BOT_ID:
                return {"result": self.member.copy()}
            if self.anonymous:
                result["result"]["is_anonymous"] = True
        if method == "createForumTopic":
            thread = 1000 + len(self.topics)
            self.topics[thread] = fields["name"]
            return {"result": {"message_thread_id": thread}}
        return result

    def dispatch(self, update):
        if not self.join.handle_update(update) and not self.private.handle_update(
            update
        ):
            super().dispatch(update)

    def message(self, **fields):
        self.message_id += 1
        self.dispatch(
            {
                "message": {
                    "chat": self.chat.copy(),
                    "from": OWNER,
                    "message_id": self.message_id,
                    **fields,
                }
            }
        )

    def share(self, actor=OWNER, request_id=GROUP_REQUEST_ID):
        self.message(
            chat={"id": actor["id"], "type": "private"},
            **{
                "from": actor,
                "chat_shared": {"chat_id": CHAT, "request_id": request_id},
            },
        )

    def texts(self, chat=CHAT):
        return [
            fields["text"]
            for fields in self.methods("sendMessage")
            if fields["chat_id"] == chat
        ]

    def notices(self):
        return [text for text in self.texts() if join_link("qa_bot") in text]

    def assert_activated(self):
        self.assertTrue(self.groups[CHAT].initialized)
        self.assertCountEqual(self.topics.values(), [bot.SETTINGS, bot.NEGATIVE])
        self.assertFalse(self.groups[CHAT].start_panel_pending)

    def group_recheck(self, actor=OWNER, *, data="group-join:recheck", message_id=123):
        self.dispatch(
            {
                "callback_query": {
                    "id": "group-button",
                    "from": actor,
                    "data": data,
                    "message": {"chat": self.chat.copy(), "message_id": message_id},
                }
            }
        )

    def test_group_button_updates_the_notice_and_continues(self):
        self.chat["is_forum"] = False
        self.message(text="/start@qa_bot setup")
        self.assertIn(translate("zh-Hant", "group_join_topics"), self.notices()[0])
        self.assertTrue(
            any(
                "group-join:recheck" in str(sent.get("reply_markup"))
                for sent in self.methods("sendMessage")
            )
        )
        self.group_recheck()
        self.assertEqual(self.methods("editMessageText")[-1]["message_id"], 123)
        self.fail_progress["getChat"] = 429
        self.group_recheck()
        calls = len(self.methods("getChat"))
        self.group_recheck()
        self.assertEqual(len(self.methods("getChat")), calls)
        self.assertIn(
            translate("zh-Hant", "group_join_retry"),
            self.methods("editMessageText")[-1]["text"],
        )
        self.clock += 10
        self.chat["is_forum"] = True
        self.group_recheck()
        self.tick_after_job()
        self.assert_activated()

    def test_link_notice_uses_the_upgraded_group_id(self):
        new_chat = -10000101
        self.chat["id"] = new_chat
        self.admins.add((new_chat, OWNER["id"]))
        self.member["can_delete_messages"] = False
        self.message(chat={"id": CHAT, "type": "group"}, text="/start@qa_bot setup")
        self.assertEqual(self.methods("sendMessage")[-1]["chat_id"], new_chat)
        before = len(self.methods("sendMessage"))
        for _ in range(2):
            self.dispatch(
                {
                    "callback_query": {
                        "id": "old-group-button",
                        "data": "group-join:recheck",
                        "from": OWNER,
                        "message": {
                            "chat": {"id": CHAT, "type": "group"},
                            "message_id": 123,
                        },
                    }
                }
            )
            answer = self.methods("answerCallbackQuery")[-1]
            self.assertTrue(answer["show_alert"])
            self.assertEqual(
                answer["text"], translate("zh-Hant", "group_join_migrated")
            )
        self.assertEqual(len(self.methods("sendMessage")), before)
        self.assertFalse(self.methods("editMessageText"))

    def test_group_button_checks_current_administrator(self):
        actor = {"id": 10, "language_code": "ja"}
        self.member["can_delete_messages"] = False
        self.message(text="/start@qa_bot setup")
        notice = self.methods("sendMessage")[-1]
        self.assertIn(
            translate("zh-Hant", "group_join_delete_messages"), notice["text"]
        )
        recheck = notice["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertLessEqual(len(recheck.encode()), 64)
        self.group_recheck(actor, data=recheck)
        self.assertIsNone(self.route.job)
        self.assertEqual(
            self.methods("answerCallbackQuery")[-1]["text"],
            translate("zh-Hant", "group_join_unmanageable"),
        )
        rooms_file = bot.group_rooms_file(CHAT)
        self.assertFalse(rooms_file.exists())
        self.group_recheck(actor)
        self.assertEqual(
            self.methods("answerCallbackQuery")[-1]["text"],
            translate(bot.DEFAULT_LANGUAGE, "group_join_unmanageable"),
        )
        saved = '{"language": "zh-Hans"}'
        rooms_file.write_text(saved, encoding="utf-8")
        self.group_recheck(actor, data=recheck)
        self.assertEqual(
            self.methods("answerCallbackQuery")[-1]["text"],
            translate("zh-Hans", "group_join_unmanageable"),
        )
        self.assertEqual(rooms_file.read_text(encoding="utf-8"), saved)
        rooms_file.unlink()
        self.calls.clear()
        self.member = RIGHTS.copy()
        self.assertFalse(self.methods("editMessageText"))
        self.group_recheck(data="group-join:check:-999")
        self.group_recheck(data="group-join:recheck:zh-Hant:-999")
        self.assertIsNone(self.route.job)

        with self.subTest(link_sender="member"):
            checks = len(self.methods("getChat"))
            self.message(
                text="/start@qa_bot setup",
                **{"from": {"id": 10, "language_code": "en"}},
            )
            self.assertEqual(self.texts(), [translate("en", "group_activation_denied")])
            self.assertEqual(
                self.methods("sendMessage")[-1]["reply_parameters"]["message_id"],
                self.message_id,
            )
            self.assertEqual(len(self.methods("getChat")), checks + 1)
            self.assertIsNone(self.route.job)

        with self.subTest(link_sender="anonymous administrator"):
            checks = self.methods("getChat")
            self.message(
                text="/start@qa_bot setup",
                sender_chat={"id": CHAT},
                **{"from": {"id": 1087968824, "is_bot": True}},
            )
            self.assertEqual(self.methods("getChat"), checks)
            self.assertIsNotNone(self.route.job)
            self.tick_after_job()
            self.assert_activated()

    def test_owner_can_take_over_another_administrators_check(self):
        self.admins.add((CHAT, 10))
        self.message(text="/start@qa_bot setup", **{"from": {"id": 10}})
        self.share()
        self.assertEqual(self.route.job[0].owner, OWNER["id"])
        self.tick_after_job()
        self.assert_activated()

    def test_private_selection_preserves_the_manual_install_offer(self):
        self.ready = False
        offer = self.offer()
        self.share()
        self.assertIn("General", self.private_panel()["text"])
        self.member["can_delete_messages"] = False
        self.press_private(f"{RECHECK_GROUP}{CHAT}")
        self.assertIn("General", self.private_panel()["text"])
        self.pending.set()
        self.confirm(offer)
        self.tick_after_job()
        self.assertEqual(len(self.install_calls), 1)
        self.assert_activated()

    def test_manual_start_supplies_the_reply_topic_after_private_selection(self):
        self.share()
        self.message(text="/start", message_thread_id=75)
        message_id = self.message_id
        self.tick_after_job()
        self.assert_activated()
        self.assertTrue(
            any(
                sent.get("message_thread_id") == 75
                and sent.get("reply_parameters", {}).get("message_id") == message_id
                for sent in self.methods("sendMessage")
            )
        )

    def test_non_owner_administrator_cannot_install_from_any_group_entry(self):
        self.ready = False
        actor = {"id": 10}
        self.admins.add((CHAT, actor["id"]))
        for action in (
            lambda: self.message(text="/start@qa_bot setup", **{"from": actor}),
            lambda: self.group_recheck(actor),
            lambda: self.message(text="/start", **{"from": actor}),
        ):
            action()
            self.tick_after_job()
            self.assertFalse(self.route.offers)
            self.assertFalse(self.install_calls)
            self.assertFalse(self.topics)

    def private_start(self, actor=OWNER):
        self.message(
            chat={"type": "private", "id": actor["id"]},
            **{"from": actor, "text": "/start"},
        )

    def private_panel(self, actor=OWNER):
        user_id = actor["id"]
        return self.private_messages[user_id][self.private.menu.current[user_id]]

    def press_private(self, data, actor=OWNER, *, message_id=None):
        user_id = actor["id"]
        self.dispatch(
            {
                "callback_query": {
                    "id": "private",
                    "from": actor,
                    "data": data,
                    "message": {
                        "chat": {"id": user_id, "type": "private"},
                        "message_id": (
                            self.private.menu.current[user_id]
                            if message_id is None
                            else message_id
                        ),
                    },
                }
            }
        )

    def test_private_missing_permissions_stay_private_until_recheck(self):
        self.private_start()
        start = self.private_panel()
        self.message(chat={"type": "private", "id": OWNER["id"]}, text="/settings")
        settings = self.private_panel()
        self.assertEqual(start["text"], translate("zh-Hant", "group_join_next"))
        self.assertEqual(settings["text"], start["text"])
        self.assertEqual(settings["reply_markup"], start["reply_markup"])
        self.member["can_delete_messages"] = False
        self.share()
        self.assertFalse(self.texts())
        self.assertIn(
            translate("zh-Hant", "group_join_delete_messages"),
            self.private_panel()["text"],
        )
        self.member = RIGHTS.copy()
        self.press_private(f"{RECHECK_GROUP}{CHAT}")
        self.tick_after_job()
        self.assert_activated()
        self.chat["title"] = "Test group"
        self.private_start()
        self.assertEqual(
            self.private_panel()["text"], translate("zh-Hant", "forced_groups")
        )
        rows = self.private_panel()["reply_markup"]["inline_keyboard"]
        buttons = {
            item["callback_data"]: item["text"]
            for row in rows
            for item in row
            if "callback_data" in item
        }
        self.assertEqual(buttons[PICK_GROUP], "新增群組")
        self.assertEqual(buttons[f"force:group:{CHAT}"], f"Test group ({CHAT})")

    def test_link_does_not_overwrite_the_install_offer(self):
        self.ready = False
        self.offer()
        panel = self.route.panels[CHAT]
        edits = self.methods("editMessageText")
        messages = self.texts()
        self.member["can_delete_messages"] = False
        for actor, failure in (({"id": 8}, None), (OWNER, TimeoutError())):
            with self.subTest(actor=actor):
                if failure is not None:
                    self.fail_progress["getChat"] = failure
                self.message(text="/start@qa_bot setup", **{"from": actor})
                self.assertEqual(self.methods("editMessageText"), edits)
                self.assertEqual(self.texts(), messages)

        self.route.offers.clear()
        self.message(text="/start@qa_bot setup")
        self.assertEqual(self.route.panels[CHAT], panel)
        self.assertEqual(self.methods("editMessageText"), edits)
        self.assertEqual(len(self.texts()), len(messages) + 1)

    def test_group_selection_and_recheck_wait_during_another_installation(self):
        self.ready = False
        self.confirm(self.offer(chat=-102), chat=-102)
        try:
            self.assertTrue(self.install_begun.wait(3))
            with patch.object(self.route, "begin", wraps=self.route.begin) as begin:
                self.share()
                begin.assert_not_called()
                expected = translate("zh-Hant", "group_join_busy")
                self.assertEqual(self.private_panel()["text"], expected)
                self.assertIn(
                    f"{RECHECK_GROUP}{CHAT}", str(self.private_panel()["reply_markup"])
                )
                self.press_private(f"{RECHECK_GROUP}{CHAT}")
                self.assertEqual(self.private_panel()["text"], expected)
                self.group_recheck()
                self.assertFalse(self.texts())
                edit = self.methods("editMessageText")[-1]
                self.assertEqual(edit["message_id"], 123)
                self.assertEqual(edit["text"], expected)
                self.assertIn("group-join:recheck", str(edit["reply_markup"]))
                self.message(text="/start@qa_bot setup")
                self.assertEqual(self.texts(), [expected])
                notice = self.methods("sendMessage")[-1]
                self.assertIn("group-join:recheck", str(notice["reply_markup"]))
                begin.assert_not_called()
        finally:
            self.pending.set()
        self.tick_after_job()
        self.press_private(f"{RECHECK_GROUP}{CHAT}")
        self.tick_after_job()
        self.assertTrue(self.groups[CHAT].initialized)

    def test_other_accounts_cannot_select_or_recheck_groups(self):
        actor = {"id": 10, "language_code": "en"}
        self.private_start(actor)
        panel = self.private_panel(actor)
        self.assertNotIn(PICK_GROUP, str(panel))
        self.assertNotIn(join_link("qa_bot"), str(panel))
        self.press_private(PICK_GROUP, actor)
        self.press_private(f"{RECHECK_GROUP}{CHAT}", actor)
        self.share(actor)
        self.assertEqual(self.private_panel(actor), panel)
        self.assertNotIn(actor["id"], self.reply_keyboard)
        self.assertIsNone(self.route.job)
