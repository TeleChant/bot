"""Exercise Channel authorization and applications with synthetic Telegram responses."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app.chat.channel_access import CHANNEL_RIGHTS, ChannelAccess
from app.chat.jobs_channel import ChannelDestination
from tests.test_saved_jobs import error

BOT, OWNER, APPLICANT = 42, 7, 99
CHANNEL, OTHER = -1000000000100, -1000000000101
A, B = -1000000000200, -1000000000201


def user(number, *, bot=False):
    return {"id": number, "is_bot": bot}


def membership(number, status, *, bot=False, **extra):
    return {"user": user(number, bot=bot), "status": status, **extra}


def link(url, **extra):
    return {
        "invite_link": url,
        "creator": user(BOT, bot=True),
        "is_primary": False,
        "creates_join_request": True,
        "is_revoked": False,
        **extra,
    }


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.me = user(BOT, bot=True)
        self.chats = {
            chat: {"id": chat, "type": kind}
            for chat, kind in (
                (CHANNEL, "channel"),
                (OTHER, "channel"),
                (A, "supergroup"),
                (B, "supergroup"),
            )
        }
        self.members = {
            (chat, BOT): membership(
                BOT,
                "administrator",
                bot=True,
                **dict.fromkeys(CHANNEL_RIGHTS, True),
            )
            for chat in self.chats
        }
        self.members[A, APPLICANT] = membership(APPLICANT, "left")
        self.members[B, APPLICANT] = membership(APPLICANT, "kicked")
        self.links = {
            CHANNEL: link("https://t.me/+synthetic_first"),
            OTHER: link("https://t.me/+synthetic_second"),
        }
        self.before = lambda *_: None

    def request(self, method, fields, *, timeout, background):
        if not background or timeout != 5:
            raise AssertionError("Channel requests must run in the background")
        self.calls.append((method, fields))
        self.before(method, fields)
        chat = fields.get("chat_id")
        if method == "getMe":
            result = self.me
        elif method == "getChat":
            result = self.chats[chat]
        elif method == "getChatMember":
            result = self.members[chat, fields["user_id"]]
        elif method in ("createChatInviteLink", "editChatInviteLink"):
            result = self.links[chat]
        elif method in ("approveChatJoinRequest", "declineChatJoinRequest"):
            result = True
        else:
            raise AssertionError(method)
        return {"result": result}

    @property
    def decisions(self):
        return [
            (method, fields)
            for method, fields in self.calls
            if method
            in (
                "approveChatJoinRequest",
                "declineChatJoinRequest",
            )
        ]


class ChannelAccessTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.telegram = FakeTelegram()
        self.access = self.service()

    def service(self, bot=BOT):
        return ChannelAccess(
            self.data, bot, self.telegram.request, lambda actor: actor == OWNER
        )

    def bind(self, channel=CHANNEL):
        binding = self.access.bind(OWNER, channel, language="ja")
        self.assertIsNotNone(binding)
        return binding

    def application(self, channel=CHANNEL, **extra):
        return {
            "chat": {"id": channel, "type": "channel"},
            "from": user(APPLICANT),
            "invite_link": self.telegram.links[channel].copy(),
            **extra,
        }

    def test_retry_proves_absence_before_owner_can_make_first_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            telegram = FakeTelegram()
            with patch.object(Path, "lstat", side_effect=PermissionError):
                access = ChannelAccess(
                    root, BOT, telegram.request, lambda actor: actor == OWNER
                )
                self.assertFalse(access.retry_binding())
                self.assertIsNone(access.bind(OWNER, CHANNEL))
                self.assertEqual(telegram.calls, [])
            self.assertTrue(access.retry_binding())
            self.assertIsNone(access.binding)
            self.assertIsNone(access.bind(APPLICANT, CHANNEL))
            self.assertEqual(telegram.calls, [])
            binding = access.bind(OWNER, CHANNEL)
            self.assertIsNotNone(binding)
            self.assertFalse(access.retry_binding())
            self.assertIs(access.binding, binding)

    def test_owner_binds_private_channel_and_reuses_confirmed_link_after_restart(self):
        self.assertIsNone(self.access.bind(OWNER + 1, CHANNEL))
        self.assertEqual(self.telegram.calls, [])
        binding = self.bind()
        self.assertEqual(binding.destination, ChannelDestination(CHANNEL, BOT, "ja"))
        self.assertIn(
            (
                "createChatInviteLink",
                {"chat_id": CHANNEL, "creates_join_request": True},
            ),
            self.telegram.calls,
        )
        (record,) = self.data.iterdir()
        self.assertEqual(
            json.loads(record.read_text()),
            {
                "bot_id": BOT,
                "chat_id": CHANNEL,
                "language": "ja",
                "invite_link": binding.invite_link,
            },
        )
        self.assertIsNone(self.service(BOT + 1).binding)
        self.access = self.service()
        self.assertEqual(self.access.binding, binding)
        self.telegram.calls.clear()
        self.assertIs(self.bind(), self.access.binding)
        self.assertEqual(self.access.binding, binding)
        self.assertIn(
            (
                "editChatInviteLink",
                {
                    "chat_id": CHANNEL,
                    "invite_link": binding.invite_link,
                    "creates_join_request": True,
                },
            ),
            self.telegram.calls,
        )
        self.assertFalse(
            any(method == "createChatInviteLink" for method, _ in self.telegram.calls)
        )
        localized = self.access.bind(OWNER, CHANNEL, language="zh-Hant")
        self.assertEqual(localized.invite_link, binding.invite_link)
        self.assertEqual(self.service().binding.destination.language, "zh-Hant")

    def test_failed_channel_verification_and_failed_writes_preserve_prior_binding(self):
        prior = self.bind()
        targets = {
            "wrong identity": {"id": CHANNEL},
            "wrong chat type": {"type": "supergroup"},
            "public username": {"username": "synthetic"},
            "public alias": {"active_usernames": ["synthetic"]},
        }
        for name, invalid in targets.items():
            with (
                self.subTest(name=name),
                patch.dict(self.telegram.chats[OTHER], invalid),
            ):
                self.assertIsNone(self.access.bind(OWNER, OTHER))
        for right in CHANNEL_RIGHTS:
            with (
                self.subTest(right=right),
                patch.dict(self.telegram.members[OTHER, BOT], {right: False}),
            ):
                self.assertIsNone(self.access.bind(OWNER, OTHER))
        with patch.dict(self.telegram.me, {"id": BOT + 1}):
            self.assertIsNone(self.access.bind(OWNER, OTHER))
        for invalid in (
            {"creator": user(BOT + 1, bot=True)},
            {"is_revoked": True},
            {"creates_join_request": False},
            {"invite_link": "https://invalid.test/+unexpected"},
        ):
            with (
                self.subTest(invalid=invalid),
                patch.dict(self.telegram.links[OTHER], invalid),
            ):
                self.assertIsNone(self.access.bind(OWNER, OTHER))
        with patch.dict(
            self.telegram.links[CHANNEL], {"invite_link": "https://t.me/+different"}
        ):
            self.assertIsNone(self.access.bind(OWNER, CHANNEL))
        with patch.dict(self.telegram.links[OTHER], {"invite_link": prior.invite_link}):
            self.assertIsNone(self.access.bind(OWNER, OTHER))

        def fail_create(method, fields):
            if method == "createChatInviteLink":
                raise error(503, "fixture link creation failure")

        with patch.object(self.telegram, "before", fail_create):
            self.assertIsNone(self.access.bind(OWNER, OTHER))
        with patch("app.chat.channel_access.write_json", side_effect=OSError):
            self.assertIsNone(self.access.bind(OWNER, OTHER))
        self.assertIs(self.access.binding, prior)
        self.assertEqual(self.service().binding, prior)

    def test_owner_reselects_confirmed_revoked_link_without_rotating_on_uncertainty(
        self,
    ):
        prior = self.bind()
        old_request = self.application()
        for code, description in (
            (429, "retry later"),
            (403, "not enough rights"),
            (400, "invalid response"),
        ):
            with self.subTest(code=code):

                def fail(method, fields):
                    if method == "editChatInviteLink":
                        raise error(code, description)

                self.telegram.before = fail
                self.telegram.calls.clear()
                self.assertIsNone(self.access.bind(OWNER, CHANNEL))
                self.assertIs(self.access.binding, prior)
                self.assertNotIn(
                    "createChatInviteLink",
                    [method for method, _ in self.telegram.calls],
                )

        def revoked(method, fields):
            if method == "editChatInviteLink":
                raise error(400, "invite link was revoked")

        self.telegram.before = revoked
        self.telegram.links[CHANNEL] = link("https://t.me/+replacement_fixture")
        replacement = self.bind()
        self.assertEqual(
            replacement.invite_link, self.telegram.links[CHANNEL]["invite_link"]
        )
        self.assertEqual(self.service().binding, replacement)
        self.assertEqual(self.access.decide(old_request, [A, B]), "ignored")

    def test_explicit_invalid_invite_text_allows_owner_reselection(self):
        self.bind()

        def invalid(method, fields):
            if method == "editChatInviteLink":
                raise error(400, "Bad Request: invite link is invalid")

        self.telegram.before = invalid
        self.telegram.links[CHANNEL] = link("https://t.me/+invalid_replacement")
        self.assertEqual(self.bind().invite_link, "https://t.me/+invalid_replacement")

    def test_membership_in_either_group_and_definite_denial(self):
        self.bind()
        variants = (
            (A, "creator", {}, "approved"),
            (B, "administrator", {}, "approved"),
            (B, "member", {}, "approved"),
            (B, "restricted", {"is_member": True}, "approved"),
            (B, "restricted", {"is_member": False}, "declined"),
            (A, "left", {}, "declined"),
        )
        for group, status, fields, expected in variants:
            with (
                self.subTest(group=group, status=status, fields=fields),
                patch.dict(
                    self.telegram.members,
                    {(group, APPLICANT): membership(APPLICANT, status, **fields)},
                ),
            ):
                self.telegram.calls.clear()
                self.assertEqual(
                    self.access.decide(self.application(), [A, B]), expected
                )
                self.assertEqual(
                    self.telegram.decisions,
                    [
                        (
                            {
                                "approved": "approveChatJoinRequest",
                                "declined": "declineChatJoinRequest",
                            }[expected],
                            {"chat_id": CHANNEL, "user_id": APPLICANT},
                        )
                    ],
                )

    def test_read_only_verifiers_require_current_binding_and_exact_group(self):
        current = self.bind()
        self.telegram.calls.clear()
        self.assertTrue(self.access.verify_destination(current.destination))
        self.assertTrue(self.access.verify_group(A))
        with patch.dict(self.telegram.chats[A], {"id": B}):
            self.assertFalse(self.access.verify_group(A))
        with patch.dict(self.telegram.members[B, BOT], {"status": "member"}):
            self.assertFalse(self.access.verify_group(B))
        self.assertTrue(
            all(
                method in {"getMe", "getChat", "getChatMember"}
                for method, _ in self.telegram.calls
            )
        )
        self.bind(OTHER)
        self.telegram.calls.clear()
        self.assertFalse(self.access.verify_destination(current.destination))
        self.assertEqual(self.telegram.calls, [])

    def test_uncertain_group_cannot_authorize_or_cause_denial(self):
        self.bind()
        with patch.dict(
            self.telegram.members[CHANNEL, BOT], {"can_invite_users": False}
        ):
            self.assertEqual(self.access.decide(self.application(), [A, B]), "pending")
            self.assertEqual(self.telegram.decisions, [])
        for invalid in (
            {(A, BOT): membership(BOT, "member", bot=True)},
            {(A, BOT): membership(BOT + 1, "administrator", bot=True)},
            {(A, APPLICANT): membership(APPLICANT + 1, "member")},
            {(A, APPLICANT): membership(APPLICANT, "restricted")},
        ):
            with (
                self.subTest(invalid=invalid),
                patch.dict(self.telegram.members, invalid),
            ):
                self.assertEqual(
                    self.access.decide(self.application(), [A, B]), "pending"
                )
        with patch.dict(self.telegram.chats[A], {"id": B}):
            self.assertEqual(self.access.decide(self.application(), [A, B]), "pending")

        def outage(method, fields):
            if method == "getChatMember" and fields["chat_id"] == A:
                raise error(503, "fixture outage")

        self.telegram.before = outage
        self.assertEqual(self.access.decide(self.application(), [A, B]), "pending")
        self.assertEqual(self.telegram.decisions, [])
        self.telegram.members[B, APPLICANT] = membership(APPLICANT, "member")
        self.assertEqual(self.access.decide(self.application(), [A, B]), "approved")

    def test_switch_while_checking_discards_old_decision_and_ignores_unrelated_updates(
        self,
    ):
        self.bind()
        self.telegram.members[B, APPLICANT] = membership(APPLICANT, "member")
        checking, proceed = threading.Event(), threading.Event()
        decisions = []

        def slow(method, fields):
            if method == "getChatMember" and fields == {
                "chat_id": B,
                "user_id": APPLICANT,
            }:
                checking.set()
                if not proceed.wait(5):
                    raise AssertionError("Fixture did not release application check")

        self.telegram.before = slow
        old = self.application()
        worker = threading.Thread(
            target=lambda: decisions.append(self.access.decide(old, [A, B])),
        )
        worker.start()
        try:
            self.assertTrue(checking.wait(5))
            self.bind(OTHER)
        finally:
            proceed.set()
            worker.join(5)
        self.assertEqual(decisions, ["ignored"])
        self.assertEqual(self.telegram.decisions, [])
        for ignored in (
            old,
            self.application(OTHER, invite_link=None),
            self.application(OTHER, invite_link=old["invite_link"]),
            self.application(
                OTHER,
                invite_link=link(
                    self.access.binding.invite_link, creator=user(BOT + 1, bot=True)
                ),
            ),
            self.application(
                OTHER,
                invite_link=link(self.access.binding.invite_link, is_revoked=True),
            ),
        ):
            self.telegram.calls.clear()
            self.assertEqual(self.access.decide(ignored, [A, B]), "ignored")
            self.assertEqual(self.telegram.calls, [])
        self.assertEqual(
            self.access.decide(self.application(OTHER), [A, B]), "approved"
        )
        self.assertEqual(
            self.telegram.decisions,
            [("approveChatJoinRequest", {"chat_id": OTHER, "user_id": APPLICANT})],
        )
