from contextlib import ExitStack
from queue import SimpleQueue
from unittest.mock import patch
from urllib.parse import urlsplit

from tests.patches import patch_users
from tests.test_telegram_setup import SetupCase
from app import translations
from app.chat import panels, private_prompts, shared_prompts
from app.chat.bot import Bot
from app.chat.bot import panels as bot_panels
from app.chat.bot import rooms as bot_rooms
from app.chat.bot.rooms import group_rooms_file
from app.chat.group_join import (
    GROUP_REQUEST_ID,
    PICK_GROUP,
    RECHECK_GROUP,
    GroupJoin,
    join_link,
)
from app.comfy import idle as comfy_idle
from app.messaging import telegram_api
from app.setup.telegram_setup import jobs as setup_jobs
from app.setup.owner_language import OwnerLanguage
from app.translations import translate

CHAT = -101
BOT_ID = 42
OWNER = {"id": 7, "language_code": "en"}
RIGHTS = {
    "status": "administrator",
    "can_manage_topics": True,
    "can_delete_messages": True,
}
OPEN_ROOMS = Bot.open_rooms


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
        self.private = private_prompts.PrivatePromptSettings(
            "api",
            self.groups,
            shared_prompts.SharedPrompts(self.root / "prompts.json"),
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
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(Bot, "open_rooms", OPEN_ROOMS))
        stack.enter_context(
            patch_users(
                (bot_rooms, setup_jobs),
                "tag_workflow_configured",
                return_value=False,
            )
        )
        stack.enter_context(patch.object(bot_panels, "comfy_queue", return_value=None))

    def create_group(self, chat_id):
        return Bot("api", chat_id, comfy_idle.IdleTimer(15), None, SimpleQueue())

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
        self.assertCountEqual(self.topics.values(), [panels.SETTINGS, panels.NEGATIVE])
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
        rooms_file = group_rooms_file(CHAT)
        self.assertFalse(rooms_file.exists())
        self.group_recheck(actor)
        self.assertEqual(
            self.methods("answerCallbackQuery")[-1]["text"],
            translate(translations.DEFAULT_LANGUAGE, "group_join_unmanageable"),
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
