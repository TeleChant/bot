import json
from collections import deque
from contextlib import ExitStack
from io import BytesIO
from queue import SimpleQueue
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from tests.patches import patch_users
from tests.test_telegram_setup import SetupCase
from app import translations
from app.chat import panels, private_prompts, shared_prompts, updates
from app.chat.bot import Bot
from app.chat.bot import panels as bot_panels
from app.chat.bot import rooms as bot_rooms
from app.chat.bot.rooms import group_rooms_file
from app.chat.group_join import (
    GROUP_REQUEST_ID,
    JOIN_NOTICE_WINDOW,
    MAX_JOIN_PAIRS,
    PICK_GROUP,
    RECHECK_GROUP,
    GroupJoin,
    join_link,
)
from app.comfy import idle as comfy_idle
from app.messaging import telegram_api
from app.messaging.errors import RequestNotSent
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
        self.membership_file = self.root / "group-join.42.local.json"
        self.restart_join()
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

    def restart_join(self):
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
            membership_file=self.membership_file,
        )
        self.private.group_join = self.join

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
            return updates.handle_update(
                update,
                self.groups,
                self.create_group,
                "api",
                "qa_bot",
                BOT_ID,
                self.route,
                group_join=self.join,
            )

    def message_update(self, update_id=None, **fields):
        self.message_id += 1
        return {
            "update_id": update_id,
            "message": {
                "chat": self.chat.copy(),
                "from": OWNER,
                "message_id": self.message_id,
                **fields,
            },
        }

    def message(self, **fields):
        self.dispatch(self.message_update(**fields))

    def membership(
        self, update_id=50, *, old=None, new=None, actor=OWNER, chat=None, date=None
    ):
        if old is None:
            old = {"status": "left"}
        if new is None:
            new = self.member
        user = {"id": BOT_ID, "is_bot": True, "first_name": "QA"}
        return {
            "update_id": update_id,
            "my_chat_member": {
                "chat": self.chat.copy() if chat is None else chat,
                "from": actor,
                "date": date,
                "old_chat_member": (
                    {"user": user.copy(), **old} if isinstance(old, dict) else old
                ),
                "new_chat_member": (
                    {"user": user.copy(), **new} if isinstance(new, dict) else new
                ),
            },
        }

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

    def receipt_data(self):
        return json.loads(self.membership_file.read_bytes())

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

    def test_manual_join_starts_setup_and_preserves_an_enabled_group_on_replay(self):
        event = self.membership()
        self.dispatch(event)
        job = self.route.job
        self.dispatch(event)
        self.assertIs(self.route.job, job)
        self.assertEqual(len(self.methods("getChat")), 1)
        self.tick_after_job()
        self.assert_activated()

        saved = group_rooms_file(CHAT).read_bytes()
        self.groups[CHAT] = self.create_group(CHAT)
        self.restart_join()
        self.calls.clear()
        self.dispatch(event)
        self.dispatch(self.membership(51))
        self.assertEqual(self.calls, [])
        self.assertEqual(group_rooms_file(CHAT).read_bytes(), saved)

    def test_manual_join_checks_topics_and_rights_and_replays_no_known_notice(self):
        self.chat["is_forum"] = False
        self.member = {"status": "member"}
        for index, language in enumerate(translations.LANGUAGES):
            with self.subTest(language=language):
                update_id = 50 + 4 * index
                if index:
                    self.dispatch(
                        self.membership(
                            update_id - 1, old=self.member, new={"status": "left"}
                        )
                    )
                self.languages.choose(OWNER["id"], language)
                event = self.membership(update_id)
                self.dispatch(event)
                notice = self.methods("sendMessage")[-1]
                self.assertEqual(
                    notice["text"].splitlines(),
                    [
                        translate(language, key)
                        for key in (
                            "group_join_topics",
                            "group_join_manage_topics",
                            "group_join_delete_messages",
                            "group_join_group_retry",
                        )
                    ],
                )
                self.assertEqual(
                    notice["reply_markup"]["inline_keyboard"][0][0],
                    {
                        "text": translate(language, "group_join_check"),
                        "callback_data": f"group-join:recheck:{language}",
                    },
                )
                self.assertEqual(notice["text"].count("/start"), 1)
                calls = len(self.calls)
                self.dispatch(event)
                self.dispatch(self.membership(update_id + 1))
                self.restart_join()
                self.dispatch(event)
                self.dispatch(self.membership(update_id + 2))
                self.assertEqual(len(self.calls), calls)
        self.assertIsNone(self.route.job)
        self.assertFalse(self.topics)
        self.join.membership.acknowledge(update_id + 3)
        self.assertEqual(self.receipt_data(), {"notices": [], "pairs": []})

        self.chat["is_forum"] = True
        self.member = RIGHTS.copy()
        self.group_recheck(
            data=notice["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        )
        self.tick_after_job()
        self.assert_activated()

    def check_explicit_retry(self, *, plain_start):
        self.member["can_delete_messages"] = False
        self.dispatch(self.membership())
        notice = self.methods("sendMessage")[-1]
        callback = notice["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

        def retry():
            self.calls.clear()
            if plain_start:
                self.message(text="/start")
            else:
                self.group_recheck(data=callback)
            self.assertCountEqual(
                [fields["user_id"] for fields in self.methods("getChatMember")],
                [BOT_ID, OWNER["id"]],
            )

        retry()
        method = "sendMessage" if plain_start else "editMessageText"
        (feedback,) = self.methods(method)
        self.assertIn(
            translate("zh-Hant", "group_join_delete_messages"), feedback["text"]
        )
        self.assertEqual(feedback["reply_markup"], notice["reply_markup"])
        self.assertIsNone(self.route.job)
        self.assertFalse(self.topics)
        self.assertFalse(group_rooms_file(CHAT).exists())

        before = self.member.copy()
        self.member = RIGHTS.copy()
        self.calls.clear()
        self.dispatch(self.membership(51, old=before))
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.route.job)
        retry()
        self.assertIsNotNone(self.route.job)
        self.tick_after_job()
        self.assert_activated()

    def test_plain_start_rechecks_missing_delete_messages(self):
        self.check_explicit_retry(plain_start=True)

    def test_check_again_rechecks_missing_delete_messages(self):
        self.check_explicit_retry(plain_start=False)

    def test_plain_start_in_a_ready_group_preserves_the_host_setup_request(self):
        self.message(text="/start@QA_BOT", message_thread_id=29)
        self.assertEqual(
            [fields["user_id"] for fields in self.methods("getChatMember")],
            [BOT_ID, OWNER["id"]],
        )
        start = self.route.job[0]
        self.assertEqual(start.message["message_id"], self.message_id)
        self.assertEqual(start.message["message_thread_id"], 29)
        self.tick_after_job()
        self.assert_activated()

        self.calls.clear()
        self.member["can_delete_messages"] = False
        with patch.object(updates, "comfy_configured", return_value=True):
            self.message(text="/start")
        self.assertIn(translate("zh-Hant", "already_started"), self.texts())
        self.assertNotIn(BOT_ID, [f["user_id"] for f in self.methods("getChatMember")])

    def check_anonymous_start(self, text):
        self.member["can_delete_messages"] = False
        actor = {"id": 1087968824, "is_bot": True}
        fields = {"text": text, "from": actor, "sender_chat": {"id": CHAT}}
        self.message(**fields)
        self.assertIsNone(self.route.job)
        self.assertIn(
            translate(translations.DEFAULT_LANGUAGE, "group_join_delete_messages"),
            self.texts()[-1],
        )
        self.assertEqual(
            self.methods("getChatMember"), [{"chat_id": CHAT, "user_id": BOT_ID}]
        )
        self.assertEqual(len(self.methods("getChat")), 1)
        self.calls.clear()
        self.member = RIGHTS.copy()
        self.message(**fields)
        self.assertEqual(
            self.methods("getChatMember"), [{"chat_id": CHAT, "user_id": BOT_ID}]
        )
        self.assertEqual(len(self.methods("getChat")), 1)
        self.tick_after_job()
        self.assert_activated()

    def test_plain_start_preserves_anonymous_group_administrator(self):
        self.check_anonymous_start("/start")

    def test_anonymous_setup_link_fallback_checks_bot_permissions(self):
        self.check_anonymous_start("/start@qa_bot setup")

    def test_handled_setup_link_checks_requirements_once(self):
        self.message(text="/start@qa_bot setup")
        self.assertEqual(len(self.methods("getChat")), 1)
        self.assertEqual(
            [fields["user_id"] for fields in self.methods("getChatMember")],
            [BOT_ID, OWNER["id"]],
        )
        self.tick_after_job()
        self.assert_activated()

    def test_plain_start_rejects_non_admin_and_ignores_other_bot(self):
        self.message(text="/start@other_bot")
        self.assertEqual(self.calls, [])
        self.message(text="/start", **{"from": {"id": 10, "language_code": "en"}})
        self.assertEqual(self.texts(), [translate("en", "group_activation_denied")])
        self.assertEqual(
            [fields["user_id"] for fields in self.methods("getChatMember")],
            [BOT_ID, 10],
        )
        self.assertIsNone(self.route.job)

    def test_plain_start_preserves_non_forum_help(self):
        self.chat["is_forum"] = False
        self.message(text="/start")
        self.assertIn(translate("zh-Hant", "group_join_topics"), self.texts()[-1])
        self.assertEqual(
            [fields["user_id"] for fields in self.methods("getChatMember")],
            [BOT_ID, OWNER["id"]],
        )
        self.assertIsNone(self.route.job)

    def test_start_and_check_again_share_the_visible_admin_fallback(self):
        for is_forum, error_code in ((True, 403), (False, 400)):
            for verified in (True, False):
                with self.subTest(is_forum=is_forum, verified=verified):
                    self.chat["is_forum"] = is_forum
                    self.member = {"status": "member"}
                    request = self.join.request
                    fallbacks = []

                    def restricted_lookup(api, method, fields, **options):
                        if (
                            method == "getChatMember"
                            and fields["user_id"] == OWNER["id"]
                        ):
                            raise HTTPError(
                                "fixture", error_code, "", {}, BytesIO(b"{}")
                            )
                        if method == "getChatAdministrators":
                            fallbacks.append(fields["chat_id"])
                            return {
                                "result": (
                                    [{"status": "administrator", "user": OWNER}]
                                    if verified
                                    else []
                                )
                            }
                        return request(api, method, fields, **options)

                    self.calls.clear()
                    with patch.object(self.join, "request", restricted_lookup):
                        self.message(text="/start")
                        self.group_recheck()
                    self.assertEqual(fallbacks, [CHAT, CHAT])
                    self.assertIsNone(self.route.job)
                    if verified:
                        plain = self.texts()[-1]
                        recheck = self.methods("editMessageText")[-1]["text"]
                        for key in (
                            "group_join_manage_topics",
                            "group_join_delete_messages",
                        ):
                            self.assertIn(translate("zh-Hant", key), plain)
                            self.assertIn(translate("zh-Hant", key), recheck)
                        topics = translate("zh-Hant", "group_join_topics")
                        self.assertEqual(topics in plain, not is_forum)
                        self.assertEqual(topics in recheck, not is_forum)
                    else:
                        self.assertEqual(
                            self.texts(), [translate("en", "group_activation_denied")]
                        )
                        self.assertFalse(self.methods("editMessageText"))
                        self.assertIn("text", self.methods("answerCallbackQuery")[-1])

    def test_plain_start_checks_current_forum_status_in_an_unresolved_group(self):
        group_rooms_file(CHAT).write_text(
            '{"initialized": false, "language": "ja"}', encoding="utf-8"
        )
        self.groups[CHAT] = self.create_group(CHAT)
        queued = self.message_update(text="/start")
        self.chat["is_forum"] = False
        self.dispatch(queued)
        self.assertIn(translate("ja", "group_join_topics"), self.texts()[-1])
        self.assertIsNone(self.route.job)
        self.assertFalse(self.topics)

    def test_plain_start_shows_retry_when_a_lookup_fails(self):
        request = self.join.request

        def fail_member_lookup(api, method, fields, **options):
            user_id = BOT_ID if lookup == "bot" else OWNER["id"]
            if method == "getChatMember" and fields["user_id"] == user_id:
                self.fail_progress[method] = TimeoutError()
            return request(api, method, fields, **options)

        for lookup in ("chat", "bot", "actor"):
            with (
                self.subTest(lookup=lookup),
                self.assertLogs(level="WARNING"),
            ):
                if lookup == "chat":
                    self.fail_progress["getChat"] = TimeoutError()
                with patch.object(
                    self.join,
                    "request",
                    fail_member_lookup if lookup != "chat" else request,
                ):
                    self.message(text="/start")
                notice = self.methods("sendMessage")[-1]
                self.assertIn(translate("zh-Hant", "group_join_retry"), notice["text"])
                self.assertEqual(
                    notice["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                    "group-join:recheck:zh-Hant",
                )
                self.assertIsNone(self.route.job)
        self.message(text="/start")
        self.tick_after_job()
        self.assert_activated()

    def test_only_a_genuine_group_join_by_a_verified_person_is_checked(self):
        missing_new = self.membership(63)
        del missing_new["my_chat_member"]["new_chat_member"]["user"]
        missing_old = self.membership(64)
        del missing_old["my_chat_member"]["old_chat_member"]["user"]
        for event in (
            self.membership(50, old={"status": "member"}),
            self.membership(51, old={"status": "restricted", "is_member": True}),
            self.membership(52, old={"status": "restricted"}),
            self.membership(53, new={"status": "unknown"}),
            self.membership(54, new=[]),
            self.membership(55, chat={"type": "channel", "id": CHAT}),
            self.membership(56, chat={"type": "private", "id": 7}),
            self.membership(57, chat={"type": "group", "id": "-101"}),
            self.membership(
                58, actor={"id": 7, "is_bot": True}, chat={**self.chat, "id": -102}
            ),
            self.membership(59, actor=[]),
            self.membership(60, new={"status": "member", "user": {"id": 10}}),
            missing_new,
            missing_old,
        ):
            self.dispatch(event)
        self.assertEqual(self.calls, [])
        self.dispatch(self.membership(65, actor={"id": 10}))
        self.dispatch(self.membership(66))
        self.dispatch(self.membership(67, old=self.member, new={"status": "left"}))
        self.anonymous = True
        self.dispatch(self.membership(68))
        self.assertEqual(len(self.methods("getChat")), 2)
        self.assertEqual(self.texts(), [])
        self.assertIsNone(self.route.job)

    def test_manual_join_with_temporary_lookup_failure_posts_one_retry_notice(self):
        self.fail_progress["getChat"] = 429
        with self.assertLogs(level="WARNING"):
            self.dispatch(self.membership())
        (notice,) = self.methods("sendMessage")
        self.assertEqual(
            notice["text"].splitlines(),
            [
                translate("zh-Hant", "group_join_retry"),
                translate("zh-Hant", "group_join_group_retry"),
            ],
        )
        check = notice["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(check["text"], translate("zh-Hant", "group_join_check"))
        self.assertIsNone(self.route.job)
        self.assertFalse(self.topics)

        self.clock += 10
        self.dispatch(self.membership(51))
        self.route.tick()
        self.assertEqual(len(self.methods("getChat")), 1)
        self.assertEqual(len(self.methods("sendMessage")), 1)
        self.group_recheck(data=check["callback_data"])
        self.tick_after_job()
        self.assert_activated()

    def test_manual_join_stays_quiet_when_current_bot_membership_is_absent(self):
        event = self.membership()
        self.member = {"status": "left"}
        self.dispatch(event)
        self.assertEqual(
            self.methods("getChatMember"), [{"chat_id": CHAT, "user_id": BOT_ID}]
        )
        self.assertFalse(self.texts())
        self.assertIsNone(self.route.job)

    def test_effective_leave_and_rejoin_are_independent_of_the_first_result(self):
        self.chat["is_forum"] = False
        self.dispatch(self.membership(old={"status": "kicked"}, date=1798840800))
        self.assertTrue(self.receipt_data()["pairs"])
        left = self.membership(
            51,
            old=self.member,
            new={"status": "restricted", "is_member": False},
        )
        self.dispatch(left)
        self.assertEqual(self.receipt_data()["pairs"], [])
        self.dispatch(
            self.membership(52, old=left["my_chat_member"]["new_chat_member"])
        )
        self.dispatch(left)
        self.dispatch(self.membership())
        self.assertEqual(len(self.methods("getChat")), 2)
        self.assertEqual(len(self.texts()), 2)

    def check_shared_notice_replay(self, *, link_first):
        self.member["can_manage_topics"] = False
        date = 1798840800
        join = self.membership(910 if link_first else 909, date=date)
        link = self.message_update(
            909 if link_first else 910,
            text="/start@qa_bot setup",
            date=date + JOIN_NOTICE_WINDOW if link_first else date,
        )
        events = (link, join) if link_first else (join, link)
        self.dispatch(events[0])
        self.assertEqual(self.receipt_data()["notices"], [909])
        self.dispatch(events[1])
        self.assertEqual(len(self.texts()), 1)
        self.assertEqual(len(self.methods("getChat")), 1)
        self.assertEqual(self.receipt_data()["notices"], [909, 910])

        for fixed in (False, True):
            if fixed:
                self.member = RIGHTS.copy()
            self.restart_join()
            self.calls.clear()
            for event in events:
                self.dispatch(event)
            self.assertEqual(self.calls, [])
            self.assertIsNone(self.route.job)

        self.dispatch(self.message_update(911, text="/start@qa_bot setup"))
        self.assertEqual(len(self.methods("getChat")), 1)
        self.tick_after_job()
        self.assert_activated()

    def test_link_then_join_share_a_durable_notice(self):
        self.check_shared_notice_replay(link_first=True)

    def test_join_then_link_share_a_durable_notice(self):
        self.check_shared_notice_replay(link_first=False)

    def test_confirmed_first_notice_pairs_after_restart_in_both_ack_states(self):
        self.member["can_manage_topics"] = False
        date = 1798840800
        for link_first in (False, True):
            for acknowledged in (False, True):
                with self.subTest(link_first=link_first, acknowledged=acknowledged):
                    self.restart_join()
                    self.calls.clear()
                    join = self.membership(910 if link_first else 909, date=date)
                    link = self.message_update(
                        909 if link_first else 910,
                        text="/start@qa_bot setup",
                        date=date + JOIN_NOTICE_WINDOW if link_first else date,
                    )
                    first, second = (link, join) if link_first else (join, link)
                    self.dispatch(first)
                    receipts = [] if acknowledged else [909]
                    if acknowledged:
                        self.join.membership.acknowledge(910)
                    self.assertEqual(
                        self.receipt_data(),
                        {
                            "notices": receipts,
                            "pairs": [
                                {
                                    "chat_id": CHAT,
                                    "actor_id": OWNER["id"],
                                    "source": "link" if link_first else "manual",
                                    "date": (
                                        link["message"]["date"] if link_first else date
                                    ),
                                    "signature": [
                                        "missing",
                                        ["group_join_manage_topics"],
                                    ],
                                    "update_id": 909,
                                    "outcome": "delivered",
                                    "partner_id": None,
                                }
                            ],
                        },
                    )

                    self.clock += JOIN_NOTICE_WINDOW + 1
                    self.restart_join()
                    if not acknowledged:
                        calls = self.calls.copy()
                        self.dispatch(first)
                        self.assertEqual(self.calls, calls)
                    self.dispatch(second)
                    self.assertEqual(len(self.methods("sendMessage")), 1)
                    self.assertEqual(len(self.methods("getChat")), 1)
                    self.assertEqual(
                        self.receipt_data(), {"notices": [*receipts, 910], "pairs": []}
                    )

                    self.restart_join()
                    self.calls.clear()
                    self.dispatch(second)
                    self.assertEqual(self.calls, [])
                    self.join.membership.acknowledge(911)
                    self.assertEqual(self.receipt_data(), {"notices": [], "pairs": []})

    def test_acknowledged_join_does_not_consume_hour_later_link(self):
        self.member["can_manage_topics"] = False
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                self.restart_join()
                self.calls.clear()
                join = self.membership(909, date=1798840800)
                if confirmed:
                    self.dispatch(join)
                    self.assertEqual(self.receipt_data()["notices"], [909])
                else:
                    self.membership_file.unlink(missing_ok=True)
                    self.fail_progress["sendMessage"] = TimeoutError()
                    with self.assertLogs(level="WARNING"):
                        self.dispatch(join)
                    self.assertFalse(self.receipt_data()["notices"])
                    self.assertTrue(self.receipt_data()["intents"])
                    self.assertEqual(
                        self.receipt_data()["pairs"][0]["outcome"], "unknown"
                    )
                self.join.membership.acknowledge(910)
                self.assertEqual(self.join.membership.notices, set())
                self.assertNotIn("intents", self.receipt_data())
                self.clock += 3600
                if confirmed:
                    self.restart_join()
                self.dispatch(
                    self.message_update(
                        920, text="/start@qa_bot setup", date=1798844400
                    )
                )
                self.assertEqual(len(self.methods("sendMessage")), 2)
                self.assertEqual(len(self.methods("getChat")), 2)
                self.assertEqual(self.receipt_data()["notices"], [920])
                self.join.membership.acknowledge(921)

    def test_event_date_gap_prevents_matching_even_with_no_receive_gap(self):
        self.member["can_manage_topics"] = False
        date = 1798840800
        self.dispatch(self.membership(909, date=date))
        self.dispatch(
            self.message_update(
                910, text="/start@qa_bot setup", date=date + JOIN_NOTICE_WINDOW + 1
            )
        )
        self.assertEqual(len(self.methods("sendMessage")), 2)
        self.assertEqual(self.receipt_data()["notices"], [909, 910])

    def test_restored_pair_requires_the_same_group_and_event(self):
        self.member["can_manage_topics"] = False
        date = 1798840800
        self.dispatch(self.membership(909, date=date))
        self.join.membership.acknowledge(910)
        self.restart_join()

        self.chat["id"] = -102
        self.admins.add((-102, OWNER["id"]))
        self.dispatch(self.message_update(910, text="/start@qa_bot setup", date=date))
        self.assertEqual(len(self.texts(-102)), 1)
        self.assertEqual(
            {pair["chat_id"] for pair in self.receipt_data()["pairs"]}, {CHAT, -102}
        )

        self.chat["id"] = CHAT
        self.member["can_manage_topics"] = True
        self.member["can_delete_messages"] = False
        self.dispatch(
            self.message_update(911, text="/start@qa_bot setup", date=date + 1)
        )
        first, second = self.texts()
        self.assertIn(translate("zh-Hant", "group_join_manage_topics"), first)
        self.assertIn(translate("zh-Hant", "group_join_delete_messages"), second)
        self.assertEqual(self.receipt_data()["notices"], [910, 911])

    def test_invalid_or_missing_event_date_cannot_pair(self):
        self.member["can_manage_topics"] = False
        for link_date in (None, True):
            for gap in (JOIN_NOTICE_WINDOW, JOIN_NOTICE_WINDOW + 1):
                with self.subTest(link_date=link_date, gap=gap):
                    self.restart_join()
                    self.calls.clear()
                    self.dispatch(self.membership(909, date=1798840800))
                    self.join.membership.acknowledge(910)
                    self.clock += gap
                    self.dispatch(
                        self.message_update(
                            910, text="/start@qa_bot setup", date=link_date
                        )
                    )
                    self.assertEqual(len(self.methods("sendMessage")), 2)
                    self.assertEqual(self.receipt_data()["notices"], [910])
                    self.join.membership.acknowledge(911)

    def check_shared_cooldown_notice(self, *, link_first):
        date = 1798840800
        link = self.message_update(
            909 if link_first else 910, text="/start@qa_bot setup", date=date
        )
        join = self.membership(910 if link_first else 909, date=date)
        first, second = (link, join) if link_first else (join, link)
        self.fail_progress["getChatMember"] = 429
        with self.assertLogs(level="WARNING"):
            self.dispatch(first)
        (pair,) = self.receipt_data()["pairs"]
        self.assertEqual(pair["signature"], ["retry", []])
        self.assertEqual(pair["outcome"], "delivered")
        self.assertEqual(self.receipt_data()["notices"], [909])
        calls = self.calls.copy()
        self.dispatch(second)
        self.assertEqual(self.calls, calls)
        self.assertEqual(len(self.texts()), 1)
        self.assertEqual(self.receipt_data()["notices"], [909, 910])

        self.restart_join()
        self.dispatch(first)
        self.dispatch(second)
        self.assertEqual(self.calls, calls)
        self.assertIsNone(self.route.job)

    def test_link_then_join_share_one_retry_notice_during_lookup_cooldown(self):
        self.check_shared_cooldown_notice(link_first=True)

    def test_join_then_link_share_one_retry_notice_during_lookup_cooldown(self):
        self.check_shared_cooldown_notice(link_first=False)

    def test_retry_notice_coalescing_is_limited_to_the_overlapping_join(self):
        first, second = self.same_add_updates(link_first=True)
        self.fail_progress["getChatMember"] = 429
        with self.assertLogs(level="WARNING"):
            self.dispatch(first)
        self.dispatch(second)
        self.dispatch(self.message_update(911, text="/start@qa_bot setup"))
        self.assertEqual(len(self.texts()), 2)
        self.assertEqual(len(self.methods("getChat")), 1)

        self.clock += 10
        self.member["can_manage_topics"] = False
        self.dispatch(self.message_update(912, text="/start@qa_bot setup"))
        self.assertEqual(len(self.texts()), 3)
        self.assertNotEqual(self.texts()[0], self.texts()[-1])
        self.assertEqual(len(self.methods("getChat")), 2)

    def test_unrelated_groups_keep_separate_notices_and_offset_prunes_by_id(self):
        self.fail_progress["getChatMember"] = 429
        with self.assertLogs(level="WARNING"):
            self.dispatch(self.message_update(909, text="/start@qa_bot setup"))
        self.dispatch(self.membership(910, chat=dict(self.chat, id=-102)))
        self.assertEqual(
            [fields["chat_id"] for fields in self.methods("sendMessage")], [CHAT, -102]
        )
        self.assertEqual(self.receipt_data()["notices"], [909, 910])
        self.join.membership.acknowledge(910)
        self.assertEqual(self.receipt_data()["notices"], [910])
        self.restart_join()
        self.assertEqual(self.join.membership.notices, {910})
        self.join.membership.acknowledge(911)
        self.assertEqual(self.receipt_data()["notices"], [])

    def check_definitely_unsent_notice_retry(self, event):
        self.member["can_manage_topics"] = False
        self.fail_progress["sendMessage"] = RequestNotSent("not sent")
        request = self.join.request
        delivered = []

        def record_delivery(api, method, fields, **options):
            response = request(api, method, fields, **options)
            if method == "sendMessage":
                delivered.append(fields)
            return response

        with patch.object(self.join, "request", record_delivery):
            self.dispatch(event)
        first, second = self.methods("sendMessage")
        self.assertEqual(first, second)
        self.assertEqual(delivered, [second])
        self.assertEqual(len(self.methods("getChat")), 1)
        self.assertEqual(len(self.methods("getChatMember")), 2)
        self.assertEqual(self.receipt_data()["notices"], [event["update_id"]])
        self.restart_join()
        self.calls.clear()
        self.dispatch(event)
        self.assertEqual(self.calls, [])

    def test_definitely_unsent_join_notice_is_retried_with_the_same_request(self):
        self.check_definitely_unsent_notice_retry(self.membership(909))

    def test_definitely_unsent_link_notice_is_retried_with_the_same_request(self):
        self.check_definitely_unsent_notice_retry(
            self.message_update(910, text="/start@qa_bot setup")
        )

    def test_selection_and_setup_link_preserve_pending_manual_setup(self):
        self.share()
        job = self.route.job
        self.dispatch(self.membership())
        self.message(text="/start@qa_bot setup")
        self.assertIs(self.route.job, job)
        self.assertEqual(len(self.methods("getChat")), 2)
        self.tick_after_job()
        self.assert_activated()

    def test_notice_failure_does_not_schedule_another_automatic_check(self):
        self.chat["is_forum"] = False
        self.fail_progress["sendMessage"] = TimeoutError()
        event = self.membership()
        with self.assertLogs(level="WARNING"):
            self.dispatch(event)
        self.route.tick()
        self.dispatch(event)
        self.dispatch(self.membership(51))
        self.assertEqual(len(self.methods("sendMessage")), 1)
        self.assertEqual(len(self.methods("getChat")), 1)
        self.assertFalse(self.receipt_data()["notices"])
        self.assertTrue(self.receipt_data()["intents"])
        self.assertFalse(self.receipt_data()["pairs"])

        self.chat["is_forum"] = True
        self.dispatch(self.message_update(52, text="/start@qa_bot setup"))
        self.tick_after_job()
        self.assert_activated()

    def test_uncertain_link_notice_leaves_a_new_explicit_link_available(self):
        self.member["can_manage_topics"] = False
        self.fail_progress["sendMessage"] = TimeoutError()
        with self.assertLogs(level="WARNING"):
            self.dispatch(self.message_update(909, text="/start@qa_bot setup"))
        self.assertEqual(len(self.methods("sendMessage")), 1)
        self.assertEqual(len(self.methods("getChat")), 1)
        self.assertFalse(self.receipt_data()["notices"])
        self.assertTrue(self.receipt_data()["intents"])
        self.assertFalse(self.receipt_data()["pairs"])

        self.dispatch(self.message_update(910, text="/start@qa_bot setup"))
        self.assertEqual(len(self.methods("sendMessage")), 2)
        self.assertEqual(len(self.methods("getChat")), 2)
        self.assertEqual(self.receipt_data()["notices"], [910])

    def same_add_updates(self, link_first, *, link_date=1798840800, link_actor=OWNER):
        join = self.membership(910 if link_first else 909, date=1798840800)
        link = self.message_update(
            909 if link_first else 910,
            text="/start@qa_bot setup",
            date=link_date,
            **{"from": link_actor},
        )
        return (link, join) if link_first else (join, link)

    def recheck_unresolved_pair(self, original, *, link_first):
        self.dispatch(original)
        (notice,) = self.methods("sendMessage")
        self.assertIn(
            translate("zh-Hant", "group_join_delete_messages"), notice["text"]
        )
        message_id = 1000 + len(self.calls)
        callback = notice["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        pair = self.assert_pair_record(link_first, "delivered")
        self.join.membership.acknowledge(910)

        self.member = dict(RIGHTS, can_manage_topics=False)
        self.group_recheck(data=callback, message_id=message_id)
        (edit,) = self.methods("editMessageText")
        self.assertEqual(edit["message_id"], message_id)
        self.assertIn(translate("zh-Hant", "group_join_manage_topics"), edit["text"])
        self.assertNotIn(
            translate("zh-Hant", "group_join_delete_messages"), edit["text"]
        )
        self.assertEqual(self.methods("sendMessage"), [notice])
        self.assertIsNone(self.route.job)
        self.assertEqual(self.receipt_data(), {"notices": [], "pairs": [pair]})
        return {"data": callback, "message_id": message_id}

    def test_unresolved_recheck_preserves_the_original_pair(self):
        for link_first in (True, False):
            for ready in (True, False):
                with self.subTest(link_first=link_first, ready=ready):
                    self.reset_pair_case()
                    original, partner = self.same_add_updates(link_first)
                    partner["update_id"] = 913
                    if link_first:
                        partner["my_chat_member"]["date"] -= 1
                    button = self.recheck_unresolved_pair(
                        original, link_first=link_first
                    )
                    if link_first:
                        self.restart_join()
                    self.member["can_manage_topics"] = ready

                    calls = self.calls.copy()
                    self.dispatch(partner)
                    self.dispatch(partner)
                    self.assertEqual(self.calls, calls)
                    self.assertIsNone(self.route.job)
                    self.assertFalse(self.topics)
                    self.assertEqual(
                        self.receipt_data(), {"notices": [913], "pairs": []}
                    )

                    self.member = RIGHTS.copy()
                    if link_first:
                        self.group_recheck(**button)
                    else:
                        self.dispatch(
                            self.message_update(
                                914, text="/start@qa_bot setup", date=1798840801
                            )
                        )
                    self.assertIsNotNone(self.route.job)
                    self.tick_after_job()
                    self.assert_activated()

    def test_recheck_preserves_pair_across_restart_before_activation(self):
        for link_first in (True, False):
            with self.subTest(link_first=link_first):
                self.reset_pair_case()
                original, partner = self.same_add_updates(link_first)
                if link_first:
                    partner["my_chat_member"]["date"] -= 1
                button = self.recheck_unresolved_pair(original, link_first=link_first)
                pair = self.assert_pair_record(link_first, "delivered")

                self.member = RIGHTS.copy()
                self.group_recheck(**button)
                job = self.route.job
                self.assertIsNotNone(job)
                self.assertFalse(self.join.active(CHAT))
                self.assertEqual(self.receipt_data(), {"notices": [], "pairs": [pair]})

                self.member["can_manage_topics"] = False
                self.group_recheck(**button)
                self.assertIs(self.route.job, job)
                self.assertEqual(
                    self.methods("editMessageText")[-1]["text"],
                    translate("zh-Hant", "group_join_started"),
                )
                self.assertEqual(self.receipt_data(), {"notices": [], "pairs": [pair]})

                # Drop the in-memory setup before its result is applied.
                job[2].result(timeout=3)
                self.route.job = None
                self.restart_join()
                self.assertFalse(self.join.active(CHAT))
                self.assertFalse(self.route.pending(CHAT))
                self.member = RIGHTS.copy()
                calls = self.calls.copy()
                self.dispatch(partner)
                self.assertEqual(self.calls, calls)
                self.assertIsNone(self.route.job)
                self.assertEqual(self.receipt_data(), {"notices": [910], "pairs": []})

                self.group_recheck(**button)
                self.assertIsNotNone(self.route.job)
                self.tick_after_job()
                self.assert_activated()

    def test_new_link_preserves_the_original_pair(self):
        other = {"id": 8}
        self.admins.add((CHAT, other["id"]))
        for link_first in (False, True):
            for actor in (OWNER, other):
                for followup in ("missing", "retry", "started"):
                    for restart in (False, True):
                        with self.subTest(
                            link_first=link_first,
                            actor=actor["id"],
                            followup=followup,
                            restart=restart,
                        ):
                            self.check_new_link_before_pair(
                                link_first, actor, followup, restart
                            )

    def check_new_link_before_pair(self, link_first, actor, followup, restart):
        self.reset_pair_case()
        self.member = dict(RIGHTS, can_delete_messages=False)
        original, partner = self.same_add_updates(link_first)
        partner["update_id"] = 913
        if link_first:
            partner["my_chat_member"]["date"] -= 1
        self.recheck_unresolved_pair(original, link_first=link_first)
        old_pair = self.assert_pair_record(link_first, "delivered")

        self.member = dict(RIGHTS, can_manage_topics=followup != "missing")
        fresh = self.message_update(
            912, text="/start@qa_bot setup", date=1798840801, **{"from": actor}
        )
        lookups = len(self.methods("getChat"))
        if followup == "retry":
            self.fail_progress["getChat"] = TimeoutError()
            with self.assertLogs(level="WARNING"):
                self.dispatch(fresh)
        else:
            self.dispatch(fresh)
        self.assertEqual(len(self.methods("getChat")), lookups + 1)

        job = self.route.job
        pairs = self.receipt_data()["pairs"]
        if followup == "started":
            self.assertIsNotNone(job)
            self.assertEqual(job[0].owner, actor["id"])
            self.assertFalse(self.join.active(CHAT))
            self.assertEqual(pairs, [old_pair])
        else:
            self.assertIsNone(job)
            self.assertEqual(len(self.texts()), 2)
            self.assertEqual(pairs[0], old_pair)
            self.assertEqual(pairs[1]["update_id"], 912)
            self.assertEqual(pairs[1]["signature"][0], followup)

        if restart:
            if job is not None:
                # Stop before the completed host check can apply activation.
                job[2].result(timeout=3)
                self.route.job = job = None
                self.groups.clear()
            self.join.membership.acknowledge(913)
            self.restart_join()

        self.clock += 10  # A transient lookup failure no longer blocks assessment.
        self.member = RIGHTS.copy()
        calls = self.calls.copy()
        self.dispatch(partner)
        self.dispatch(partner)
        self.assertEqual(self.calls, calls)
        self.assertIs(self.route.job, job)
        self.assertFalse(self.topics)
        self.assertIn(913, self.receipt_data()["notices"])
        self.assertEqual(self.receipt_data()["pairs"], pairs[1:])

        if job is None:
            self.dispatch(
                self.message_update(
                    914, text="/start@qa_bot setup", date=1798840802, **{"from": actor}
                )
            )
        self.assertIsNotNone(self.route.job)
        self.tick_after_job()
        self.assert_activated()

    def test_unrelated_membership_start_preserves_an_older_link_pair(self):
        self.member["can_delete_messages"] = False
        link, partner = self.same_add_updates(link_first=True)
        partner["update_id"] = 913
        self.dispatch(link)
        pair = self.assert_pair_record(True, "delivered")

        self.member = RIGHTS.copy()
        self.dispatch(self.membership(912, actor={"id": 8}, date=1798840801))
        job = self.route.job
        self.assertIsNotNone(job)
        self.assertFalse(self.join.active(CHAT))
        self.assertEqual(self.receipt_data()["pairs"], [pair])

        calls = self.calls.copy()
        self.dispatch(partner)
        self.assertEqual(self.calls, calls)
        self.assertIs(self.route.job, job)
        self.assertEqual(self.receipt_data(), {"notices": [909, 913], "pairs": []})
        self.tick_after_job()
        self.assert_activated()

    def test_pair_selects_exact_then_nearest_time_with_stable_update_order(self):
        date = 1798840800
        for exact, expected in ((True, 913), (False, 910)):
            for restart in (False, True):
                with self.subTest(exact=exact, restart=restart):
                    self.reset_pair_case()
                    links = [(909, 30), (911, 1), (910, 1)]
                    if exact:
                        links.append((913, 0))
                    for update_id, gap in links:
                        self.dispatch(
                            self.message_update(
                                update_id, text="/start@qa_bot setup", date=date + gap
                            )
                        )
                    self.assertEqual(len(self.texts()), len(links))
                    if restart:
                        self.join.membership.acknowledge(914)
                        self.restart_join()

                    self.member = RIGHTS.copy()
                    calls = self.calls.copy()
                    self.dispatch(self.membership(914, date=date))
                    self.assertEqual(self.calls, calls)
                    self.assertIsNone(self.route.job)
                    self.assertIn(914, self.receipt_data()["notices"])
                    self.assertEqual(
                        [pair["update_id"] for pair in self.receipt_data()["pairs"]],
                        [update_id for update_id, _ in links if update_id != expected],
                    )

    def test_pair_history_remains_bounded_for_one_group(self):
        self.member["can_delete_messages"] = False
        date = 1798840800
        for index in range(MAX_JOIN_PAIRS + 1):
            self.dispatch(
                self.message_update(909 + index, text="/start@qa_bot setup", date=date)
            )
        partner_id = 910 + MAX_JOIN_PAIRS
        self.join.membership.acknowledge(partner_id)
        self.restart_join()
        calls = self.calls.copy()
        self.dispatch(self.membership(partner_id, date=date))
        self.assertEqual(self.calls, calls)
        self.assertEqual(
            [pair["update_id"] for pair in self.receipt_data()["pairs"]],
            list(range(911, partner_id)),
        )

    def test_recheck_of_initialized_group_clears_pair_even_if_the_edit_fails(self):
        self.member["can_delete_messages"] = False
        original, partner = self.same_add_updates(link_first=True)
        button = self.recheck_unresolved_pair(original, link_first=True)
        pair = self.assert_pair_record(True, "delivered")

        self.member = RIGHTS.copy()
        self.group_recheck(**button)
        self.tick_after_job()
        self.assert_activated()
        self.assertEqual(self.receipt_data(), {"notices": [], "pairs": [pair]})

        self.fail_progress["editMessageText"] = TimeoutError()
        with self.assertLogs(level="WARNING"):
            self.group_recheck(**button)
        self.assertIsNone(self.route.job)
        self.assertEqual(self.receipt_data(), {"notices": [], "pairs": []})

        self.restart_join()
        calls = self.calls.copy()
        self.dispatch(partner)
        self.assertEqual(self.calls, calls)
        self.assertIsNone(self.route.job)

    def test_earlier_membership_pairs_with_acknowledged_lookup_notice(self):
        for gap in (0, 1, JOIN_NOTICE_WINDOW, JOIN_NOTICE_WINDOW + 1):
            with self.subTest(gap=gap):
                self.reset_pair_case()
                self.member = RIGHTS.copy()
                first, partner = self.same_add_updates(link_first=True)
                partner["my_chat_member"]["date"] -= gap
                self.fail_progress["getChat"] = TimeoutError("temporary lookup")
                with self.assertLogs(level="WARNING"):
                    self.dispatch(first)
                pair = self.assert_pair_record(True, "delivered", status="retry")
                self.assertEqual(self.receipt_data()["notices"], [909])
                self.assertEqual(len(self.methods("sendMessage")), 1)

                self.join.membership.acknowledge(910)
                self.assertEqual(self.receipt_data(), {"notices": [], "pairs": [pair]})
                self.restart_join()
                calls = self.calls.copy()
                self.dispatch(partner)
                job = self.route.job
                if job is not None:
                    self.tick_after_job()
                if gap <= JOIN_NOTICE_WINDOW:
                    self.assertIsNone(job)
                    self.assertEqual(self.calls, calls)
                    self.assertEqual(
                        self.receipt_data(), {"notices": [910], "pairs": []}
                    )
                else:
                    self.assertIsNotNone(job)
                    self.assert_activated()

    def test_confirmed_link_pairs_with_older_membership_after_assessment_changes(self):
        for replayed in (False, True):
            for gap, assessment in ((0, "role"), (1, "lookup"), (30, "ready")):
                with self.subTest(replayed=replayed, gap=gap, assessment=assessment):
                    self.reset_pair_case()
                    self.member = dict(RIGHTS, can_delete_messages=False)
                    link, member = self.same_add_updates(link_first=True)
                    member["my_chat_member"]["date"] -= gap
                    if replayed:
                        self.dispatch_with_failed_notice(
                            link, [RequestNotSent(), RequestNotSent()]
                        )
                        self.assertEqual(self.receipt_data()["notices"], [])
                        self.restart_join()
                        self.dispatch(link)
                    else:
                        self.dispatch(link)
                        self.join.membership.acknowledge(910)
                        self.restart_join()
                    self.assert_pair_record(True, "delivered")

                    self.member = dict(RIGHTS, can_manage_topics=assessment != "role")
                    if assessment == "lookup":
                        self.fail_progress["getChat"] = TimeoutError()
                    calls = self.calls.copy()
                    self.dispatch(member)
                    self.assertEqual(self.calls, calls)
                    self.assertIsNone(self.route.job)
                    receipts = [909, 910] if replayed else [910]
                    self.assertEqual(
                        self.receipt_data(), {"notices": receipts, "pairs": []}
                    )

                    if assessment == "lookup":
                        self.fail_progress.pop("getChat")
                    self.member = RIGHTS.copy()
                    if assessment == "ready":
                        self.group_recheck()
                    else:
                        self.dispatch(
                            self.message_update(
                                911, text="/start@qa_bot setup", date=1798840801
                            )
                        )
                    self.assertIsNotNone(self.route.job)
                    self.tick_after_job()
                    self.assert_activated()

    def test_earlier_membership_pairs_with_acknowledged_unsent_notice(self):
        for gap in (0, 1, JOIN_NOTICE_WINDOW, JOIN_NOTICE_WINDOW + 1):
            with self.subTest(gap=gap):
                self.reset_pair_case()
                self.member = dict(RIGHTS, can_delete_messages=False)
                first, partner = self.same_add_updates(link_first=True)
                partner["my_chat_member"]["date"] -= gap
                self.dispatch_with_failed_notice(
                    first, [RequestNotSent(), RequestNotSent()]
                )
                attempts = self.methods("sendMessage")
                self.assertEqual(len(attempts), 2)
                pair = self.assert_pair_record(True, "not_sent")

                self.join.membership.acknowledge(910)
                self.assertEqual(self.receipt_data(), {"notices": [], "pairs": [pair]})
                self.restart_join()
                self.member = dict(RIGHTS, can_manage_topics=False)
                self.dispatch(partner)
                self.assertIsNone(self.route.job)
                if gap <= JOIN_NOTICE_WINDOW:
                    self.restart_join()
                    self.dispatch(partner)
                    self.assertEqual(self.methods("sendMessage"), attempts)
                    self.assertEqual(
                        self.receipt_data(),
                        {"notices": [], "pairs": [dict(pair, partner_id=910)]},
                    )
                else:
                    self.assertEqual(len(self.methods("sendMessage")), 3)
                    self.assertIn(
                        translate("zh-Hant", "group_join_manage_topics"),
                        self.texts()[-1],
                    )
                    self.assertEqual(self.receipt_data()["notices"], [910])

    def test_confirmed_link_does_not_pair_with_unrelated_older_membership(self):
        other = {"id": 8}
        for difference in ("date", "actor", "group", "invalid date"):
            with self.subTest(difference=difference):
                self.reset_pair_case()
                self.chat["id"] = CHAT
                self.member = dict(RIGHTS, can_delete_messages=False)
                link, _ = self.same_add_updates(link_first=True)
                self.dispatch(link)
                self.join.membership.acknowledge(910)
                self.restart_join()

                self.chat["id"] = -102 if difference == "group" else CHAT
                actor = other if difference == "actor" else OWNER
                self.admins.add((self.chat["id"], actor["id"]))
                date = 1798840800 - (31 if difference == "date" else 1)
                self.member = dict(RIGHTS, can_manage_topics=False)
                self.dispatch(
                    self.membership(
                        910,
                        date=True if difference == "invalid date" else date,
                        actor=actor,
                    )
                )
                self.assertEqual(len(self.methods("getChat")), 2)
                self.assertEqual(len(self.methods("sendMessage")), 2)
                language = "en" if difference == "actor" else "zh-Hant"
                self.assertIn(
                    translate(language, "group_join_manage_topics"),
                    self.texts(self.chat["id"])[-1],
                )
                self.assertEqual(self.receipt_data()["notices"], [910])

    def test_earlier_and_later_links_recheck_acknowledged_membership_notice(self):
        for link_date in (1798840799, 1798840801):
            with self.subTest(link_date=link_date):
                self.reset_pair_case()
                first, link = self.same_add_updates(
                    link_first=False, link_date=link_date
                )
                self.dispatch(first)
                pair = self.assert_pair_record(False, "delivered")
                self.join.membership.acknowledge(910)
                self.assertEqual(self.receipt_data(), {"notices": [], "pairs": [pair]})
                self.restart_join()

                self.member["can_delete_messages"] = True
                self.dispatch(link)
                self.assertIsNotNone(self.route.job)
                self.tick_after_job()
                self.assert_activated()

    def test_same_second_link_pairs_but_newer_link_rechecks_current_permissions(self):
        for gap in (1, JOIN_NOTICE_WINDOW):
            for ready in (False, True):
                with self.subTest(gap=gap, ready=ready):
                    self.reset_pair_case()
                    self.member = dict(RIGHTS, can_delete_messages=False)
                    first, same_second = self.same_add_updates(link_first=False)
                    self.dispatch(first)
                    self.join.membership.acknowledge(910)
                    self.restart_join()

                    self.member = dict(RIGHTS, can_manage_topics=ready)
                    calls = self.calls.copy()
                    self.dispatch(same_second)
                    self.assertEqual(self.calls, calls)
                    self.assertEqual(
                        self.receipt_data(), {"notices": [910], "pairs": []}
                    )

                    # Compare against a fresh copy of the original pairing decision.
                    self.reset_pair_case()
                    self.member = dict(RIGHTS, can_delete_messages=False)
                    first, newer = self.same_add_updates(
                        link_first=False, link_date=1798840800 + gap
                    )
                    self.dispatch(first)
                    self.join.membership.acknowledge(910)
                    self.restart_join()

                    self.member = dict(RIGHTS, can_delete_messages=ready)
                    self.dispatch(newer)
                    self.assertEqual(len(self.methods("getChat")), 2)
                    if ready:
                        self.assertIsNotNone(self.route.job)
                        self.tick_after_job()
                        self.assert_activated()
                    else:
                        self.assertIsNone(self.route.job)
                        first_notice, second_notice = self.texts()
                        self.assertIn(
                            translate("zh-Hant", "group_join_delete_messages"),
                            first_notice,
                        )
                        self.assertIn(
                            translate("zh-Hant", "group_join_delete_messages"),
                            second_notice,
                        )
                        self.assertEqual(self.receipt_data()["notices"], [910])

    def test_acknowledged_failed_notice_suppresses_the_partner_across_restarts(self):
        for link_first in (False, True):
            for failure in ("not_sent", "unknown"):
                for ready in (False, True):
                    with self.subTest(
                        link_first=link_first, failure=failure, ready=ready
                    ):
                        self.check_acknowledged_failed_notice(
                            link_first, failure, ready
                        )

    def check_acknowledged_failed_notice(self, link_first, failure, ready):
        self.reset_pair_case()
        first, partner = self.same_add_updates(link_first)
        errors = (
            [RequestNotSent(), RequestNotSent()]
            if failure == "not_sent"
            else [TimeoutError()]
        )
        self.dispatch_with_failed_notice(first, errors)
        attempts = self.methods("sendMessage").copy()
        self.assertEqual(len(attempts), len(errors))
        pair = self.assert_pair_record(link_first, failure)

        self.join.membership.acknowledge(910)
        self.assertEqual(self.receipt_data(), {"notices": [], "pairs": [pair]})
        self.restart_join()
        self.member["can_delete_messages"] = ready
        calls = self.calls.copy()
        self.dispatch(partner)
        self.assertEqual(
            self.receipt_data(),
            {"notices": [], "pairs": [dict(pair, partner_id=910)]},
        )
        self.restart_join()
        self.dispatch(partner)
        self.assertEqual(self.calls, calls)
        self.assertIsNone(self.route.job)
        self.join.membership.acknowledge(911)
        self.assertEqual(self.receipt_data(), {"notices": [], "pairs": []})
        self.member["can_delete_messages"] = True
        self.group_recheck()
        self.assertIsNotNone(self.route.job)
        self.tick_after_job()
        self.assert_activated()

    def test_failed_original_replay_keeps_the_telegram_event_window(self):
        for link_first in (False, True):
            for gap in (0, 30, 31):
                with self.subTest(link_first=link_first, gap=gap):
                    self.reset_pair_case()
                    first, partner = self.same_add_updates(link_first)
                    payload = partner["my_chat_member" if link_first else "message"]
                    payload["date"] += -gap if link_first else gap
                    paired = gap == 0 or (link_first and gap <= JOIN_NOTICE_WINDOW)
                    failures = [RequestNotSent(), RequestNotSent()]
                    self.dispatch_with_failed_notice(first, failures)
                    self.assert_pair_record(link_first, "not_sent")

                    self.restart_join()
                    self.clock += 3600
                    self.member["can_delete_messages"] = gap == 0
                    self.dispatch_with_failed_notice(first, failures)
                    self.assert_pair_record(link_first, "not_sent")
                    self.dispatch(first)
                    self.dispatch(partner)
                    self.dispatch(partner)
                    attempts = self.methods("sendMessage")
                    self.assertEqual(len(attempts), 4 + (not paired))
                    self.assertTrue(
                        all(fields == attempts[0] for fields in attempts[:4])
                    )
                    self.assertIsNone(self.route.job)
                    data = self.receipt_data()
                    self.assertEqual(data["notices"], [] if paired else [910])
                    (intent,) = data["intents"]
                    self.assertEqual(intent["updates"], [909, 910] if paired else [909])
                    if paired:
                        self.assert_pair_record(link_first, "not_sent", partner_id=910)
                    else:
                        original_pair, fresh_pair = data["pairs"]
                        self.assertEqual(original_pair["update_id"], 909)
                        self.assertEqual(original_pair["outcome"], "not_sent")
                        self.assertEqual(fresh_pair["update_id"], 910)
                        self.assertEqual(fresh_pair["date"], payload["date"])
                        self.assertEqual(fresh_pair["outcome"], "delivered")

                    self.member["can_delete_messages"] = True
                    self.dispatch(
                        self.message_update(
                            911, text="/start@qa_bot setup", date=1798840832
                        )
                    )
                    self.assertIsNotNone(self.route.job)
                    self.tick_after_job()
                    self.assert_activated()

    def test_definitely_unsent_replay_does_not_resolve_an_earlier_lost_response(self):
        for link_first in (False, True):
            with self.subTest(link_first=link_first):
                self.reset_pair_case()
                first, partner = self.same_add_updates(link_first)
                self.dispatch_with_failed_notice(first, [TimeoutError()])
                self.restart_join()
                self.dispatch_with_failed_notice(
                    first, [RequestNotSent(), RequestNotSent()]
                )
                pair = self.assert_pair_record(link_first, "unknown")

                self.join.membership.acknowledge(910)
                self.restart_join()
                self.member["can_delete_messages"] = True
                self.dispatch(partner)
                self.assertIsNone(self.route.job)
                self.assertEqual(len(self.methods("sendMessage")), 3)
                self.assertEqual(
                    self.receipt_data(),
                    {"notices": [], "pairs": [dict(pair, partner_id=910)]},
                )

    def test_pair_without_an_outcome_cannot_confirm_delivery(self):
        self.member["can_delete_messages"] = False
        first, partner = self.same_add_updates(link_first=False)
        self.dispatch_with_failed_notice(first, [RequestNotSent(), RequestNotSent()])
        self.join.membership.acknowledge(910)
        data = self.receipt_data()
        del data["pairs"][0]["outcome"]
        self.membership_file.write_text(json.dumps(data))

        self.restart_join()
        self.member["can_delete_messages"] = True
        self.dispatch(partner)
        self.assertIsNone(self.route.job)
        self.assertEqual(len(self.methods("sendMessage")), 2)
        self.assertEqual(self.receipt_data()["notices"], [])
        self.assertNotIn("intents", self.receipt_data())
        self.assert_pair_record(False, "unknown", partner_id=910)

    def test_intent_without_an_original_update_id_cannot_restore_a_pair(self):
        self.member["can_delete_messages"] = False
        first, _ = self.same_add_updates(link_first=False)
        self.dispatch_with_failed_notice(first, [RequestNotSent(), RequestNotSent()])
        data = self.receipt_data()
        data["pairs"].clear()
        del data["intents"][0]["update_id"]
        self.membership_file.write_text(json.dumps(data))

        self.restart_join()
        self.assertFalse(self.join.membership.pairs)
        self.assertFalse(self.join.membership.pending)
        self.assertFalse(self.join.membership.notices)

    def test_legacy_intent_containing_only_the_partner_cannot_replay(self):
        self.reset_pair_case()
        first, partner = self.same_add_updates(link_first=True)
        self.dispatch_with_failed_notice(first, [RequestNotSent(), RequestNotSent()])
        self.dispatch(partner)
        data = self.receipt_data()
        data["intents"][0]["updates"] = [910]
        self.membership_file.write_text(json.dumps(data))

        self.restart_join()
        self.assertFalse(self.join.membership.pending)
        calls = self.calls.copy()
        self.dispatch(partner)
        self.assertEqual(self.calls, calls)
        self.assertEqual(self.join.membership.seen, {910})
        self.assertFalse(self.join.membership.notices)
        self.join.membership.acknowledge(911)
        self.assertEqual(self.receipt_data(), {"notices": [], "pairs": []})

    def test_confirmed_lookup_retry_pairs_after_restart_in_both_ack_states(self):
        for link_first in (False, True):
            for acknowledged in (False, True):
                for ready in (False, True):
                    with self.subTest(
                        link_first=link_first, acknowledged=acknowledged, ready=ready
                    ):
                        self.reset_pair_case()
                        first, partner = self.same_add_updates(link_first)
                        self.fail_progress["getChatMember"] = 429
                        with self.assertLogs(level="WARNING"):
                            self.dispatch(first)
                        pair = self.assert_pair_record(
                            link_first, "delivered", status="retry"
                        )
                        self.assertEqual(len(self.methods("sendMessage")), 1)
                        if acknowledged:
                            self.join.membership.acknowledge(910)
                        receipts = [] if acknowledged else [909]
                        self.assertEqual(
                            self.receipt_data(), {"notices": receipts, "pairs": [pair]}
                        )

                        self.restart_join()
                        self.member["can_delete_messages"] = ready
                        calls = self.calls.copy()
                        if not acknowledged:
                            self.dispatch(first)
                        self.dispatch(partner)
                        self.restart_join()
                        self.dispatch(partner)
                        self.assertEqual(self.calls, calls)
                        self.assertIsNone(self.route.job)
                        self.assertEqual(
                            self.receipt_data(),
                            {"notices": [*receipts, 910], "pairs": []},
                        )
                        self.member["can_delete_messages"] = True
                        self.dispatch(
                            self.message_update(
                                911, text="/start@qa_bot setup", date=1798840800
                            )
                        )
                        self.assertIsNotNone(self.route.job)
                        self.tick_after_job()
                        self.assert_activated()

    def test_acknowledged_pair_does_not_block_unrelated_administrator(self):
        other = {"id": 8}
        self.admins.add((CHAT, other["id"]))
        for link_first in (False, True):
            for status in ("missing", "retry"):
                with self.subTest(link_first=link_first, status=status):
                    self.reset_pair_case()
                    first, partner = self.same_add_updates(
                        link_first, link_date=1798840801 if link_first else 1798840800
                    )
                    if status == "retry":
                        self.fail_progress["getChatMember"] = 429
                        with self.assertLogs(level="WARNING"):
                            self.dispatch(first)
                    else:
                        self.dispatch_with_failed_notice(
                            first, [RequestNotSent(), RequestNotSent()]
                        )
                    self.join.membership.acknowledge(910)
                    self.restart_join()
                    self.member["can_delete_messages"] = True
                    partner["my_chat_member" if link_first else "message"][
                        "from"
                    ] = other
                    self.dispatch(partner)
                    self.assertIsNotNone(self.route.job)
                    self.tick_after_job()
                    self.assert_activated()

    def reset_pair_case(self):
        self.groups.clear()
        self.topics.clear()
        group_rooms_file(CHAT).unlink(missing_ok=True)
        self.membership_file.unlink(missing_ok=True)
        self.calls.clear()
        self.member["can_delete_messages"] = False
        self.restart_join()

    def dispatch_with_failed_notice(self, event, errors):
        failures = iter(errors)
        request = self.join.request

        def send(api, method, fields, **options):
            if method == "sendMessage" and (failure := next(failures, None)):
                if isinstance(failure, RequestNotSent):
                    self.calls.append((method, fields))
                    raise failure
                request(api, method, fields, **options)
                raise failure
            return request(api, method, fields, **options)

        with patch.object(self.join, "request", send), self.assertLogs(level="WARNING"):
            self.dispatch(event)

    def assert_pair_record(
        self, link_first, outcome, *, status="missing", partner_id=None
    ):
        (pair,) = self.receipt_data()["pairs"]
        self.assertEqual(
            pair,
            {
                "chat_id": CHAT,
                "actor_id": OWNER["id"],
                "source": "link" if link_first else "manual",
                "date": 1798840800,
                "signature": [
                    status,
                    ["group_join_delete_messages"] if status == "missing" else [],
                ],
                "update_id": 909,
                "outcome": outcome,
                "partner_id": partner_id,
            },
        )
        return pair

    def test_pending_notice_replays_original_reason_after_permissions_change(self):
        for link_first in (False, True):
            for lost in (False, True):
                for phase in (
                    "first only",
                    "partner replays first",
                    "original replays first",
                    "first acknowledged",
                ):
                    with self.subTest(link_first=link_first, lost=lost, phase=phase):
                        self.check_pending_replay(link_first, lost, phase)

    def check_pending_replay(self, link_first, lost, phase):
        paired = phase != "first only"
        acknowledged = phase == "first acknowledged"
        self.membership_file.unlink(missing_ok=True)
        self.restart_join()
        self.calls.clear()
        self.member["can_delete_messages"] = False
        first, second = self.same_add_updates(link_first)
        request = self.join.request
        delivered = []
        failures = deque(
            [TimeoutError()] if lost else [RequestNotSent(), RequestNotSent()]
        )
        attempts = []

        def send(api, method, fields, **options):
            if method != "sendMessage":
                return request(api, method, fields, **options)
            attempts.append(fields)
            failure = failures.popleft() if failures else None
            if isinstance(failure, RequestNotSent):
                raise failure
            response = request(api, method, fields, **options)
            delivered.append(response["result"]["message_id"])
            if failure:
                raise failure
            return response

        with patch.object(self.join, "request", send), self.assertLogs(level="WARNING"):
            self.dispatch(first)
            self.dispatch(first)
            if paired:
                self.dispatch(second)
                self.dispatch(second)
        if acknowledged:
            self.join.membership.acknowledge(910)
        self.assertEqual(len(delivered), int(lost))
        self.assertEqual(len(attempts), 1 if lost else 2)
        data = self.receipt_data()
        self.assertEqual(data["notices"], [])
        (pair,) = data["pairs"]
        self.assertEqual(pair["outcome"], "unknown" if lost else "not_sent")
        self.assertEqual(pair["partner_id"], 910 if paired else None)
        if acknowledged:
            self.assertNotIn("intents", data)
        else:
            (intent,) = data["intents"]
            self.assertEqual(intent["updates"], [909, 910] if paired else [909])
            self.assertEqual(
                intent["signature"], ["missing", ["group_join_delete_messages"]]
            )
        self.assertNotIn(attempts[0]["text"], self.membership_file.read_text())

        self.member["can_delete_messages"] = True
        self.restart_join()
        self.calls.clear()
        initial_attempts = attempts.copy()
        with patch.object(self.join, "request", send):
            if paired and phase != "original replays first":
                self.dispatch(second)
                self.dispatch(second)
                self.assertEqual(attempts, initial_attempts)
                self.assertEqual(self.join.membership.seen, {910})
                self.assertEqual(self.receipt_data(), data)
            if not acknowledged:
                self.dispatch(first)
                self.assertEqual(attempts, [*initial_attempts, initial_attempts[0]])
            self.assertIsNone(self.route.job)
            self.assertFalse(self.methods("getChat"))
            self.dispatch(second)
        self.assertIsNone(self.route.job)
        self.assertEqual(len(delivered), int(lost) + int(not acknowledged))
        expected = data if acknowledged else {"notices": [909, 910], "pairs": []}
        self.assertEqual(self.receipt_data(), expected)
        self.join.membership.acknowledge(911)
        self.assertEqual(self.receipt_data(), {"notices": [], "pairs": []})
        self.dispatch(
            self.message_update(911, text="/start@qa_bot setup", date=1798840800)
        )
        self.assertIsNotNone(self.route.job)
        self.tick_after_job()
        self.groups.clear()
        group_rooms_file(CHAT).unlink(missing_ok=True)

    def test_confirmed_notice_pairs_before_ready_setup_in_both_orders(self):
        for link_first in (False, True):
            for acknowledged in (False, True):
                with self.subTest(link_first=link_first, acknowledged=acknowledged):
                    self.member["can_delete_messages"] = False
                    self.membership_file.unlink(missing_ok=True)
                    self.restart_join()
                    self.calls.clear()
                    first, second = self.same_add_updates(link_first)
                    self.dispatch(first)
                    if acknowledged:
                        self.join.membership.acknowledge(910)
                    self.restart_join()
                    self.member["can_delete_messages"] = True
                    if not acknowledged:
                        self.dispatch(first)
                    self.dispatch(second)
                    self.assertEqual(len(self.texts()), 1)
                    self.assertIsNone(self.route.job)
                    self.assertEqual(
                        self.receipt_data(),
                        {"notices": [910] if acknowledged else [909, 910], "pairs": []},
                    )

    def test_two_suppressed_partners_leave_their_original_updates_replayable(self):
        self.member["can_delete_messages"] = False
        first, first_partner = self.same_add_updates(link_first=True)
        self.dispatch_with_failed_notice(first, [RequestNotSent(), RequestNotSent()])
        self.dispatch(first_partner)

        self.chat["id"] = -102
        self.admins.add((-102, OWNER["id"]))
        second, second_partner = self.same_add_updates(link_first=False)
        second["update_id"], second_partner["update_id"] = 911, 912
        self.dispatch_with_failed_notice(second, [RequestNotSent(), RequestNotSent()])
        self.dispatch(second_partner)
        self.assertEqual(self.receipt_data()["notices"], [])

        self.restart_join()
        self.calls.clear()
        self.dispatch(first_partner)
        self.dispatch(second_partner)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.join.membership.seen, {910, 912})
        self.dispatch(second)
        self.dispatch(first)
        self.assertEqual(
            [send["chat_id"] for send in self.methods("sendMessage")], [-102, CHAT]
        )
        self.assertEqual(
            self.receipt_data(), {"notices": [909, 910, 911, 912], "pairs": []}
        )

    def test_failed_replay_shares_its_pending_intent_with_the_opposite_entrance(self):
        for link_first in (False, True):
            with self.subTest(link_first=link_first):
                self.membership_file.unlink(missing_ok=True)
                self.restart_join()
                self.member["can_delete_messages"] = False
                first, second = self.same_add_updates(link_first)
                for attempt in range(2):
                    if attempt:
                        self.restart_join()
                        self.member["can_delete_messages"] = True
                    self.calls.clear()
                    request = self.join.request
                    sends = []

                    def reject_send(api, method, fields, **options):
                        if method == "sendMessage":
                            sends.append(fields)
                            raise RequestNotSent("synthetic")
                        return request(api, method, fields, **options)

                    with (
                        patch.object(self.join, "request", reject_send),
                        self.assertLogs(level="WARNING"),
                    ):
                        self.dispatch(first)
                        if attempt:
                            self.dispatch(second)
                            self.dispatch(second)
                    self.assertEqual(len(sends), 2)
                self.assertFalse(self.calls)
                self.assertIsNone(self.route.job)
                self.assertEqual(self.receipt_data()["notices"], [])
                (intent,) = self.receipt_data()["intents"]
                self.assertEqual(intent["updates"], [909, 910])

                self.restart_join()
                self.dispatch(second)
                self.assertFalse(self.calls)
                self.assertEqual(self.join.membership.seen, {910})
                self.dispatch(first)
                self.assertEqual(len(self.texts()), 1)
                self.assertEqual(
                    self.receipt_data(), {"notices": [909, 910], "pairs": []}
                )
                self.assertIsNone(self.route.job)
                self.dispatch(
                    self.message_update(
                        911, text="/start@qa_bot setup", date=1798840801
                    )
                )
                self.assertIsNotNone(self.route.job)
                self.tick_after_job()
                self.groups.clear()
                group_rooms_file(CHAT).unlink(missing_ok=True)

    def test_initialized_group_skips_pending_membership_notice_replay(self):
        self.member["can_delete_messages"] = False
        event = self.membership(909, date=1798840800)
        self.fail_progress["sendMessage"] = TimeoutError()
        with self.assertLogs(level="WARNING"):
            self.dispatch(event)
        pending = self.receipt_data()
        self.assertTrue(pending["intents"])

        self.restart_join()
        self.groups[CHAT] = self.create_group(CHAT)
        self.groups[CHAT].initialized = True
        self.calls.clear()
        self.dispatch(event)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.receipt_data(), pending)
        self.join.membership.acknowledge(910)
        self.assertEqual(
            self.receipt_data(), {"notices": [], "pairs": pending["pairs"]}
        )

    def test_ready_link_with_different_actor_or_second_starts_setup(self):
        other_admin = {"id": 8}
        self.admins.add((CHAT, other_admin["id"]))
        for date, actor in ((1798840801, OWNER), (1798840800, other_admin)):
            with self.subTest(date=date, actor=actor):
                self.member["can_delete_messages"] = False
                self.membership_file.unlink(missing_ok=True)
                self.restart_join()
                first, second = self.same_add_updates(
                    False, link_date=date, link_actor=actor
                )
                self.dispatch(first)
                self.restart_join()
                self.member["can_delete_messages"] = True
                self.dispatch(second)
                self.assertIsNotNone(self.route.job)
                self.tick_after_job()
                self.groups.clear()
                group_rooms_file(CHAT).unlink(missing_ok=True)

    def check_unconfirmed_notice_pair(self, *, link_first):
        cases = (
            ("accepted then timed out", (TimeoutError(),), None),
            ("server unavailable", (503,), None),
            (
                "unsent twice during lookup cooldown",
                (RequestNotSent(),) * 2,
                "cooldown",
            ),
            ("lookup timeout and lost notice response", (TimeoutError(),), "timeout"),
        )
        self.member["can_manage_topics"] = False
        for name, failures, lookup in cases:
            with self.subTest(failure=name):
                self.membership_file.unlink(missing_ok=True)
                self.restart_join()
                self.calls.clear()
                cooldown = lookup == "cooldown"
                if cooldown:
                    self.fail_progress["getChatMember"] = 429
                first, second = self.same_add_updates(link_first)
                request = self.join.request
                send_failures = iter(failures)

                def fail_first_sends(api, method, fields, **options):
                    if method == "getChat" and lookup == "timeout":
                        self.fail_progress[method] = TimeoutError(
                            "synthetic lookup timeout"
                        )
                    if method == "sendMessage":
                        failure = next(send_failures, None)
                        if isinstance(failure, TimeoutError):
                            request(api, method, fields, **options)
                            raise failure
                        if failure is not None:
                            self.fail_progress[method] = failure
                    return request(api, method, fields, **options)

                with (
                    patch.object(self.join, "request", fail_first_sends),
                    patch.object(self.join, "can_show_link", return_value=False),
                    self.assertLogs(level="WARNING"),
                ):
                    self.dispatch(first)
                    attempts = self.methods("sendMessage")
                    self.assertEqual(len(attempts), len(failures))
                    self.assertTrue(all(fields == attempts[0] for fields in attempts))
                    self.assertFalse(self.receipt_data()["notices"])
                    self.assertTrue(self.receipt_data()["intents"])
                    (pair,) = self.receipt_data()["pairs"]
                    self.assertIsNone(pair["partner_id"])
                    calls = self.calls.copy()
                    self.dispatch(first)
                    self.assertEqual(self.calls, calls)
                    if name == "accepted then timed out":
                        self.join.membership.acknowledge(910)
                        self.assertNotIn(909, self.join.membership.seen)
                    self.dispatch(second)
                    calls = self.calls.copy()
                    self.dispatch(second)
                    self.assertEqual(self.calls, calls)
                    self.assertEqual(self.methods("sendMessage"), attempts)
                    self.assertFalse(self.join.membership.notices)
                    self.assertFalse(self.receipt_data()["notices"])
                    if name == "accepted then timed out":
                        self.assertNotIn("intents", self.receipt_data())
                    else:
                        self.assertTrue(self.receipt_data()["intents"])
                    self.assertEqual(
                        self.receipt_data()["pairs"], [dict(pair, partner_id=910)]
                    )
                    self.assertEqual(len(self.methods("getChat")), 1)

                    self.dispatch(self.message_update(911, text="/start@qa_bot setup"))
                    self.assertEqual(
                        self.methods("sendMessage"), [*attempts, attempts[0]]
                    )
                    self.assertEqual(
                        len(self.methods("getChat")),
                        1 if cooldown else 2,
                    )
                    self.assertEqual(self.receipt_data()["notices"], [911])

    def test_link_then_join_share_one_unconfirmed_notice(self):
        self.check_unconfirmed_notice_pair(link_first=True)

    def test_join_then_link_share_one_unconfirmed_notice(self):
        self.check_unconfirmed_notice_pair(link_first=False)

    def test_busy_notice_shares_localized_group_retry_guidance_in_both_orders(self):
        for language in translations.LANGUAGES:
            for link_first in (False, True):
                with self.subTest(language=language, link_first=link_first):
                    self.languages.choose(OWNER["id"], language)
                    self.membership_file.unlink(missing_ok=True)
                    self.restart_join()
                    self.calls.clear()
                    first, second = self.same_add_updates(link_first)
                    with patch.object(
                        self.route, "installs_elsewhere", return_value=True
                    ):
                        for event in (first, second):
                            self.dispatch(event)

                    (notice,) = self.methods("sendMessage")
                    check = translate(language, "group_join_check")
                    guidance = translate(language, "group_join_group_retry")
                    self.assertIn(guidance, notice["text"].splitlines())
                    self.assertEqual(notice["text"].count(check), 1)
                    self.assertEqual(notice["text"].count("/start"), 1)
                    (row,) = notice["reply_markup"]["inline_keyboard"]
                    self.assertEqual(
                        row,
                        [
                            {
                                "text": check,
                                "callback_data": f"group-join:recheck:{language}",
                            }
                        ],
                    )
                    self.assertIsNone(self.route.job)

    def test_receipt_save_failure_preserves_live_deduplication_and_explicit_retry(self):
        self.member["can_delete_messages"] = False
        date = 1798840800
        link = self.message_update(909, text="/start@qa_bot setup", date=date)
        join = self.membership(910, date=date)
        with (
            patch("app.chat.group_join.write_json", side_effect=OSError),
            self.assertLogs(level="WARNING"),
        ):
            self.dispatch(link)
            self.dispatch(link)
            self.dispatch(join)
            self.dispatch(join)
        self.route.tick()
        self.assertEqual(len(self.methods("getChat")), 1)
        self.assertEqual(len(self.texts()), 1)
        self.assertFalse(self.membership_file.exists())
        self.assertEqual(self.join.membership.notices, {909, 910})
        self.member = RIGHTS.copy()
        self.group_recheck()
        self.tick_after_job()
        self.assert_activated()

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

    def test_group_link_shows_one_retry_instruction_with_or_without_add_link(self):
        self.chat["is_forum"] = False
        for link_visible, instruction in (
            (
                True,
                translate("zh-Hant", "group_join_continue", link=join_link("qa_bot")),
            ),
            (False, translate("zh-Hant", "group_join_group_retry")),
        ):
            with self.subTest(link_visible=link_visible):
                with patch.object(
                    self.join, "can_show_link", return_value=link_visible
                ):
                    self.message(text="/start@qa_bot setup")
                text = self.methods("sendMessage")[-1]["text"]
                self.assertEqual(
                    text.splitlines(),
                    [translate("zh-Hant", "group_join_topics"), instruction],
                )
                self.assertEqual(text.count("/start"), 1)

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

    def test_non_owner_administrator_cannot_install_from_any_group_entry(self):
        self.ready = False
        actor = {"id": 10}
        self.admins.add((CHAT, actor["id"]))
        for action in (
            lambda: self.dispatch(self.membership(actor=actor)),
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
