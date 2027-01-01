import json
from contextlib import ExitStack
from queue import SimpleQueue
from unittest.mock import patch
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
        self.assertEqual(self.membership_file.read_text(encoding="utf-8"), "[]")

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
            [OWNER["id"], BOT_ID],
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
            self.methods("getChatMember"), [{"chat_id": CHAT, "user_id": 10}]
        )
        self.assertIsNone(self.route.job)

    def test_plain_start_preserves_non_forum_help(self):
        self.chat["is_forum"] = False
        self.message(text="/start")
        self.assertEqual(self.texts(), [translate("zh-Hant", "enable_topics")])
        self.assertEqual(self.methods("getChatMember"), [])
        self.assertIsNone(self.route.job)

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

        def fail_bot_lookup(api, method, fields, **options):
            if method == "getChatMember" and fields["user_id"] == BOT_ID:
                self.fail_progress[method] = TimeoutError()
            return request(api, method, fields, **options)

        for lookup in ("chat", "bot", "actor"):
            with (
                self.subTest(lookup=lookup),
                self.assertLogs(level="WARNING"),
            ):
                if lookup == "actor":
                    self.fail_progress["getChatMember"] = TimeoutError()
                if lookup == "chat":
                    self.fail_progress["getChat"] = TimeoutError()
                with patch.object(
                    self.join,
                    "request",
                    fail_bot_lookup if lookup == "bot" else request,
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
        self.dispatch(self.membership(old={"status": "kicked"}))
        left = self.membership(
            51,
            old=self.member,
            new={"status": "restricted", "is_member": False},
        )
        self.dispatch(left)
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
            date=date + JOIN_NOTICE_WINDOW,
        )
        events = (link, join) if link_first else (join, link)
        self.dispatch(events[0])
        self.assertEqual(json.loads(self.membership_file.read_bytes()), [909])
        self.dispatch(events[1])
        self.assertEqual(len(self.texts()), 1)
        self.assertEqual(len(self.methods("getChat")), 2)
        self.assertEqual(json.loads(self.membership_file.read_bytes()), [909, 910])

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

    def test_close_event_dates_share_a_notice_after_ack_in_both_orders(self):
        self.member["can_manage_topics"] = False
        date = 1798840800
        for link_first in (False, True):
            with self.subTest(link_first=link_first):
                self.restart_join()
                self.calls.clear()
                join = self.membership(910 if link_first else 909, date=date)
                link = self.message_update(
                    909 if link_first else 910,
                    text="/start@qa_bot setup",
                    date=date + JOIN_NOTICE_WINDOW,
                )
                first, second = (link, join) if link_first else (join, link)
                self.dispatch(first)
                self.join.membership.acknowledge(910)
                self.assertEqual(json.loads(self.membership_file.read_bytes()), [])
                self.clock += JOIN_NOTICE_WINDOW + 1
                self.dispatch(second)
                self.assertEqual(len(self.methods("sendMessage")), 1)
                self.assertEqual(len(self.methods("getChat")), 2)
                self.assertEqual(json.loads(self.membership_file.read_bytes()), [910])

                self.restart_join()
                self.calls.clear()
                self.dispatch(second)
                self.assertEqual(self.calls, [])
                self.join.membership.acknowledge(911)

    def test_acknowledged_join_does_not_consume_hour_later_link(self):
        self.member["can_manage_topics"] = False
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                self.restart_join()
                self.calls.clear()
                join = self.membership(909, date=1798840800)
                if confirmed:
                    self.dispatch(join)
                    self.assertEqual(
                        json.loads(self.membership_file.read_bytes()), [909]
                    )
                else:
                    self.membership_file.unlink(missing_ok=True)
                    self.fail_progress["sendMessage"] = TimeoutError()
                    with self.assertLogs(level="WARNING"):
                        self.dispatch(join)
                    self.assertFalse(self.membership_file.exists())
                self.join.membership.acknowledge(910)
                self.assertEqual(self.join.membership.notices, set())
                self.clock += 3600
                self.dispatch(
                    self.message_update(
                        920, text="/start@qa_bot setup", date=1798844400
                    )
                )
                self.assertEqual(len(self.methods("sendMessage")), 2)
                self.assertEqual(len(self.methods("getChat")), 2)
                self.assertEqual(json.loads(self.membership_file.read_bytes()), [920])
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
        self.assertEqual(json.loads(self.membership_file.read_bytes()), [909, 910])

    def test_invalid_or_missing_event_date_uses_bounded_receive_window(self):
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
                    self.assertEqual(
                        len(self.methods("sendMessage")), 1 + (gap > JOIN_NOTICE_WINDOW)
                    )
                    self.assertEqual(
                        json.loads(self.membership_file.read_bytes()), [910]
                    )
                    self.join.membership.acknowledge(911)

    def check_shared_cooldown_notice(self, *, link_first):
        link = self.message_update(
            909 if link_first else 910, text="/start@qa_bot setup"
        )
        join = self.membership(910 if link_first else 909)
        first, second = (link, join) if link_first else (join, link)
        self.fail_progress["getChatMember"] = 429
        with self.assertLogs(level="WARNING"):
            self.dispatch(first)
        calls = self.calls.copy()
        self.dispatch(second)
        self.assertEqual(self.calls, calls)
        self.assertEqual(len(self.texts()), 1)
        self.assertEqual(json.loads(self.membership_file.read_bytes()), [909, 910])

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
        self.fail_progress["getChatMember"] = 429
        with self.assertLogs(level="WARNING"):
            self.dispatch(self.message_update(909, text="/start@qa_bot setup"))
        self.dispatch(self.membership(910))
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
        self.assertEqual(json.loads(self.membership_file.read_bytes()), [909, 910])
        self.join.membership.acknowledge(910)
        self.assertEqual(json.loads(self.membership_file.read_bytes()), [910])
        self.restart_join()
        self.assertEqual(self.join.membership.notices, {910})
        self.join.membership.acknowledge(911)
        self.assertEqual(json.loads(self.membership_file.read_bytes()), [])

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
        self.assertEqual(
            json.loads(self.membership_file.read_bytes()), [event["update_id"]]
        )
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
        self.assertFalse(self.membership_file.exists())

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
        self.assertFalse(self.membership_file.exists())

        self.dispatch(self.message_update(910, text="/start@qa_bot setup"))
        self.assertEqual(len(self.methods("sendMessage")), 2)
        self.assertEqual(len(self.methods("getChat")), 2)
        self.assertEqual(json.loads(self.membership_file.read_bytes()), [910])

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
                join = self.membership(910 if link_first else 909)
                link = self.message_update(
                    909 if link_first else 910, text="/start@qa_bot setup"
                )
                first, second = (link, join) if link_first else (join, link)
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
                    self.assertFalse(self.membership_file.exists())
                    if name == "accepted then timed out":
                        self.join.membership.acknowledge(910)
                    self.dispatch(second)
                    self.assertEqual(self.methods("sendMessage"), attempts)
                    self.assertFalse(self.join.membership.notices)
                    self.assertFalse(self.membership_file.exists())
                    lookups = 1 if cooldown else 2
                    self.assertEqual(len(self.methods("getChat")), lookups)

                    self.dispatch(self.message_update(911, text="/start@qa_bot setup"))
                    self.assertEqual(
                        self.methods("sendMessage"), [*attempts, attempts[0]]
                    )
                    self.assertEqual(
                        len(self.methods("getChat")),
                        lookups if cooldown else lookups + 1,
                    )
                    self.assertEqual(
                        json.loads(self.membership_file.read_bytes()), [911]
                    )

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
                    join = self.membership(910 if link_first else 909)
                    link = self.message_update(
                        909 if link_first else 910, text="/start@qa_bot setup"
                    )
                    with patch.object(
                        self.route, "installs_elsewhere", return_value=True
                    ):
                        for event in (link, join) if link_first else (join, link):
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
        event = self.membership()
        with (
            patch("app.chat.group_join.write_json", side_effect=OSError),
            self.assertLogs(level="WARNING"),
        ):
            self.dispatch(event)
        self.dispatch(event)
        self.route.tick()
        self.assertEqual(len(self.methods("getChat")), 1)
        self.assertEqual(len(self.texts()), 1)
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
