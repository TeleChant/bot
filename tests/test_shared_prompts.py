import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import bot
from tests.bot_files import bot_files
from comfy_cli.workflow_to_api import process_dynamic_prompt
from translations import translate

API = "https://telegram.test/api"
OWNER, ADMIN = 7, 8
GROUP, OTHER = -101, -102


class SharedPromptSettingsTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.root / "forced-prompts.local.json"
        stack.enter_context(patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"))
        self.sent, self.owner, self.next_id = [], OWNER, 50
        stack.enter_context(
            patch.object(bot, "telegram_request", side_effect=self.telegram)
        )
        self.admins = {(GROUP, ADMIN), (OTHER, OWNER)}
        self.groups = {}
        for chat in (GROUP, OTHER):
            group = self.groups[chat] = bot.Bot(API, chat, None, None, None)
            group.initialized = True
            group.save_forced_prompts({"negative": f"group {chat}"})
        self.shared = bot.SharedPrompts(self.path)
        self.settings = bot.PrivatePromptSettings(
            API, self.groups, self.shared, lambda user: user == self.owner
        )

    def telegram(self, api, method, fields=None, **kwargs):
        if method == "getChatMember":
            admin = (fields["chat_id"], fields["user_id"]) in self.admins
            return {"result": {"status": "administrator" if admin else "member"}}
        if method == "getChat":
            return {"result": {"title": f"Room {fields['chat_id']}"}}
        if method == "sendMessage":
            self.sent.append(fields)
        if method == "editMessageText":
            self.edited.append(fields)
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def update(self, user, *, text=None, data=None, reply=None):
        self.sent.clear()
        self.edited = []
        message = {"message_id": 5, "chat": {"id": user, "type": "private"}}
        sender = {"id": user, "language_code": "zh-hant"}
        if data is not None:
            message["message_id"] = self.settings.menu.current.get(user, 5)
            update = {
                "callback_query": {
                    "id": "tap",
                    "from": sender,
                    "message": message,
                    "data": data,
                }
            }
        else:
            message.update({"from": sender, "text": text})
            if reply:
                message["reply_to_message"] = {"message_id": reply}
            update = {"message": message}
        self.assertTrue(self.settings.handle_update(update))
        return self.sent or self.edited

    @staticmethod
    def buttons(fields):
        return [
            entry["callback_data"]
            for row in fields.get("reply_markup", {}).get("inline_keyboard", [])
            for entry in row
        ]

    def edit(self, user, side, chat, text):
        self.update(user, data=f"force:{side}:{chat}")
        prompt = self.settings.pending[user][2]
        return self.update(user, text=text, reply=prompt)

    def test_owner_edits_and_clears_prompts_for_all_groups(self):
        (menu,) = self.update(OWNER, text="/start")
        self.assertEqual(
            self.buttons(menu), ["force:group:all", f"force:group:{OTHER}"]
        )
        (screen,) = self.update(OWNER, data="force:group:all")
        self.assertIn(translate("zh-Hant", "forced_all"), screen["text"])
        self.assertNotIn(translate("zh-Hant", "forced_shared_note"), screen["text"])
        self.assertEqual(
            self.buttons(screen),
            ["force:positive:all", "force:negative:all", "force:groups"],
        )
        before = [group.rooms_file.read_bytes() for group in self.groups.values()]
        for side, text, saved in (
            ("positive", "Best Quality，\n masterpiece", "best quality, masterpiece"),
            ("negative", "NSFW", "nsfw"),
            ("positive", "-", ""),
        ):
            with self.subTest(side=side, text=text):
                (screen,) = self.edit(OWNER, side, "all", text)
                self.assertIn(translate("zh-Hant", "forced_saved"), screen["text"])
                self.assertEqual(self.shared.forced_prompts[side], saved)
                self.assertEqual(
                    bot.SharedPrompts(self.path).forced_prompts,
                    self.shared.forced_prompts,
                )
        self.assertEqual(
            [group.rooms_file.read_bytes() for group in self.groups.values()], before
        )
        self.assertEqual([item.name for item in self.root.glob(".telechant-*")], [])
        self.assertEqual(
            self.shared.forced_prompts, {"positive": "", "negative": "nsfw"}
        )
        shown = self.update(OWNER, data="force:negative:all")
        self.assertEqual(shown[0]["text"], "nsfw")

    def states(self):
        """Return the state shown for each side on the owner's screen."""
        (screen,) = self.update(OWNER, data="force:group:all")
        lines = dict(
            line.split(": ", 1) for line in screen["text"].splitlines() if ": " in line
        )
        return [
            lines[translate("zh-Hant", f"forced_{side}")]
            for side in ("positive", "negative")
        ]

    def test_default_applies_until_the_owner_sets_or_clears_each_side(self):
        default, custom, cleared = (
            translate("zh-Hant", f"forced_state_{state}")
            for state in ("default", "custom", "cleared")
        )
        none = translate("zh-Hant", "none")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.shared.prompt("positive"), "")
        self.assertEqual(self.shared.prompt("negative"), "NSFW")
        self.assertEqual(self.states(), [f"{default} {none}", f"{default} NSFW"])
        shown = self.update(OWNER, data="force:negative:all")
        self.assertEqual(shown[0]["text"], "NSFW")

        self.edit(OWNER, "positive", "all", "sharp")
        self.assertEqual(self.states(), [custom, f"{default} NSFW"])
        self.edit(OWNER, "negative", "all", "-")
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                if restarted:
                    self.settings.shared = self.shared = bot.SharedPrompts(self.path)
                self.assertEqual(self.states(), [custom, cleared])
                self.assertEqual(self.shared.prompt("negative"), "")
        self.edit(OWNER, "negative", "all", "blurry")
        self.assertEqual(self.states(), [custom, custom])
        self.assertEqual(self.shared.prompt("negative"), "blurry")

    def test_merging_drops_only_exact_terms_already_sent_by_an_earlier_layer(self):
        for layers, expected in (
            (("NSFW", "nsfw", "cat,  NsFw , dog"), "NSFW, cat, dog"),
            (("NSFW", "", " ", "nsfw"), "NSFW"),
            (("a, b", "b, a"), "a, b"),
            (("a, a", "b, b, a"), "a, a, b, b"),
            (("red hat", "red  hat, RED HAT"), "red hat, red  hat"),
            (("nsfw", "a\nb,,c"), "nsfw, a\nb,,c"),
            (("nsfw", "a\nnsfw，b\nc"), "nsfw, a\nb\nc"),
            (("nsfw", "nsfw,,"), "nsfw"),
            # Weighted and bracketed terms never match, even when they are identical.
            (
                ("nsfw, (hat:1.2)", "(nsfw:1.2), (hat:1.2), [nsfw], nsfw hat"),
                "nsfw, (hat:1.2), (nsfw:1.2), (hat:1.2), [nsfw], nsfw hat",
            ),
            (("(a, b)", "a, (A, b), b"), "(a, b), a, (A, b), b"),
            (("cat \\(big\\)", "Cat \\(big\\), b"), "cat \\(big\\), Cat \\(big\\), b"),
            (("blue", "{red, blue, green|white}"), "blue, {red, blue, green|white}"),
            (("{a|b}", "{a|b}, a"), "{a|b}, {a|b}, a"),
            (("blue", "{a|{blue, b}}, blue, c"), "blue, {a|{blue, b}}, c"),
            # Uncertain text is left alone and does not affect later layers.
            (("nsfw", "(cat], nsfw, dog:1.2)"), "nsfw, (cat], nsfw, dog:1.2)"),
            (("nsfw", "(cat, nsfw"), "nsfw, (cat, nsfw"),
            (("nsfw", "cat), nsfw"), "nsfw, cat), nsfw"),
            (("blue", "blue, /* note */ cat"), "blue, blue, /* note */ cat"),
            (("nsfw", "cat // x\nnsfw\ndog"), "nsfw, cat // x\nnsfw\ndog"),
            # Comments are removed from forced prompts only.
            (("a // nsfw", "nsfw, b"), "a, nsfw, b"),
            (("a /* x */ b", "// x", "c // y"), "a  b, c // y"),
            (("a /* b", "c */ d"), "a / * b, c */ d"),
            (("a /* b",), "a /* b"),
            # Only parsed separators are removed.
            (("blue", "hat\\,, blue"), "blue, hat\\,"),
            (("hat\\,", "hat\\,, hat"), "hat\\,, hat\\,, hat"),
            (("hat\\", "hat\\"), "hat\\, hat\\"),
            (("blue", "hat\r\nblue\r\ndog"), "blue, hat\r\ndog"),
            (("blue", "hat,, blue"), "blue, hat"),
            (("",), ""),
        ):
            with self.subTest(layers=layers):
                self.assertEqual(bot.merge_prompts(layers[:-1], layers[-1]), expected)

    def test_conversion_keeps_the_visible_prompt_of_every_layer(self):
        for layers, visible in (
            (("sharp // note", "style", "cat"), ["sharp", "style", "cat"]),
            (("see http://x.y", "style // b", "cat"), ["see http:", "style", "cat"]),
            (("a /* b", "c */ d", "e"), ["a / * b", "c */ d", "e"]),
            (("a /* b */", "c // */", "d"), ["a", "c", "d"]),
            (("a /*/ b", "c /* d */ e"), ["a / */ b", "c  e"]),
            (("a //* b", "c */ d"), ["a", "c */ d"]),
            (("a \\// b", "c"), ["a \\", "c"]),
        ):
            with self.subTest(layers=layers):
                converted = process_dynamic_prompt(
                    bot.merge_prompts(layers[:-1], layers[-1])
                )
                self.assertEqual(
                    [term.strip() for term in converted.split(",")], visible
                )

    def test_other_administrators_cannot_see_or_change_shared_prompts(self):
        self.shared.save_forced_prompts({"negative": "secret term"})
        before = self.path.read_bytes()
        (menu,) = self.update(ADMIN, text="/start")
        self.assertEqual(self.buttons(menu), [f"force:group:{GROUP}"])
        self.assertEqual(menu["text"], translate("zh-Hant", "forced_groups"))
        for data in ("force:group:all", "force:positive:all", "force:negative:all"):
            (reply,) = self.update(ADMIN, data=data)
            self.assertEqual(reply["text"], translate("zh-Hant", "forced_denied"))
            self.assertNotIn(ADMIN, self.settings.pending)
        self.settings.pending[ADMIN] = ("all", "negative", 4)
        (reply,) = self.update(ADMIN, text="-", reply=4)
        self.assertEqual(reply["text"], translate("zh-Hant", "forced_denied"))
        self.assertEqual(self.path.read_bytes(), before)

        group = self.groups[GROUP]
        note = translate("zh-Hant", "forced_shared_note")
        (screen,) = self.update(ADMIN, data=f"force:group:{GROUP}")
        self.assertIn(note, screen["text"])
        for fields in (
            screen,
            *self.update(ADMIN, data=f"force:negative:{GROUP}"),
            *self.edit(ADMIN, "negative", GROUP, "group edit"),
        ):
            self.assertNotIn("secret term", json.dumps(fields))
        self.assertEqual(group.forced_prompts, {"negative": "group edit"})
        self.assertEqual(self.path.read_bytes(), before)
        self.shared.save_forced_prompts({"positive": "", "negative": ""})
        (screen,) = self.update(ADMIN, data=f"force:group:{GROUP}")
        self.assertNotIn(note, screen["text"])

    def test_failed_save_keeps_the_current_prompts(self):
        self.shared.save_forced_prompts({"negative": "nsfw"})
        with (
            patch.object(Path, "replace", side_effect=PermissionError),
            self.assertLogs(level="WARNING"),
        ):
            (reply,) = self.edit(OWNER, "negative", "all", "-")
        self.assertIn(translate("zh-Hant", "forced_save_failed"), reply["text"])
        with self.assertLogs(level="WARNING"):
            (reply,) = self.edit(OWNER, "negative", "all", "\ud800")
        self.assertIn(translate("zh-Hant", "forced_save_failed"), reply["text"])
        self.assertEqual(self.shared.forced_prompts, {"negative": "nsfw"})
        self.assertEqual(
            bot.SharedPrompts(self.path).forced_prompts, {"negative": "nsfw"}
        )
        self.assertEqual(list(self.root.glob(".telechant-*")), [])

    def test_damaged_file_stops_startup_instead_of_dropping_prompts(self):
        for content in (
            b"",
            b"{",
            b"\xff",
            b"[]",
            b'{"negative": 3}',
            b'{"other": "x"}',
            b'{"negative": "\\ud800"}',
            b'{"negative": "a", "negative": "b"}',
            b"null",
            b'"ab"',
            b"[1]",
            b'[["negative", ""]]',
        ):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                with self.assertRaises(SystemExit) as raised:
                    bot.SharedPrompts(self.path)
                self.assertIn(self.path.name, str(raised.exception))
                self.assertEqual(self.path.read_bytes(), content)

    @unittest.skipIf(os.name == "nt", "Creating links can require extra rights")
    def test_symbolic_links_stop_startup_and_fail_saves(self):
        target = self.root / "target.json"
        self.shared.save_forced_prompts({"negative": "hat"})
        self.path.rename(target)
        for kind in ("valid", "dangling", "loop"):
            with self.subTest(kind=kind):
                self.path.unlink(missing_ok=True)
                if kind != "valid":
                    target.unlink(missing_ok=True)
                self.path.symlink_to(self.path if kind == "loop" else target)
                before = target.read_bytes() if target.exists() else None
                with self.assertRaises(SystemExit):
                    bot.SharedPrompts(self.path)
                with self.assertLogs(level="WARNING"):
                    (reply,) = self.edit(OWNER, "negative", "all", "-")
                self.assertIn(translate("zh-Hant", "forced_save_failed"), reply["text"])
                self.assertEqual(self.shared.prompt("negative"), "hat")
                self.assertTrue(self.path.is_symlink())
                after = target.read_bytes() if target.exists() else None
                self.assertEqual(after, before)
                self.assertEqual(list(self.root.glob(".telechant-*")), [])

    def test_unclosed_choices_in_saved_prompts_keep_the_later_layers(self):
        for saved, sent in (
            ("{a|b // note, }, sharp", "{a|b}"),
            ("sharp, {a|{b|c", "sharp, {a|{b|c}}"),
            ("{a|b\\", "{a|b\\ }"),
            ("{a|b\\\\", "{a|b\\\\}"),
            ("{a|b\\}", "{a|b\\}}"),
            ("a}, {b", "a}, {b}"),
            ("\\{a", "\\{a"),
            ("{a|b}", "{a|b}"),
        ):
            for level in ("bot", "group"):
                bot_text, group_text = (
                    (saved, "") if level == "bot" else ("best", saved)
                )
                self.path.write_text(
                    json.dumps({"positive": bot_text}), encoding="utf-8"
                )
                rooms = self.groups[GROUP].rooms_file
                room = {**json.loads(rooms.read_text(encoding="utf-8"))}
                room["forced_prompts"] = {"positive": group_text}
                rooms.write_text(json.dumps(room), encoding="utf-8")
                before = self.path.read_bytes(), rooms.read_bytes()
                shared = bot.SharedPrompts(self.path)
                group = bot.Bot(API, GROUP, None, None, None, shared_prompts=shared)
                layers = [text for text in group.forced_layers()["positive"] if text]
                merged = bot.merge_prompts(layers, "cat, {hat")
                with self.subTest(saved=saved, level=level):
                    prefix = "" if level == "bot" else "best, "
                    self.assertEqual(merged, f"{prefix}{sent}, cat, {{hat")
                    for pick in (0, -1):
                        with patch("random.choice", lambda options: options[pick]):
                            converted = process_dynamic_prompt(merged)
                        self.assertTrue(converted.endswith(", cat, hat"), converted)
                        self.assertTrue(converted.startswith(prefix))
                    self.assertEqual(
                        (self.path.read_bytes(), rooms.read_bytes()), before
                    )

    def test_edited_prompts_keep_everything_outside_comments_when_sent(self):
        for typed, saved in (
            ("{a|b // note\n}, Sharp", "{a|b, }, sharp"),
            ("sharp // x\nstyle", "sharp, style"),
            ("sharp, /* a\nb */ style", "sharp, style"),
            ("see http://x.y\nstyle", "see http:, style"),
            ("// only", ""),
        ):
            for chat, user in (("all", OWNER), (GROUP, ADMIN)):
                with self.subTest(typed=typed, chat=chat):
                    self.edit(user, "positive", chat, typed)
                    target = self.shared if chat == "all" else self.groups[GROUP]
                    self.assertEqual(target.prompt("positive"), saved)
                    for _ in range(20):  # The conversion picks options at random.
                        sent = process_dynamic_prompt(bot.merge_prompts([saved], "cat"))
                        self.assertTrue(sent.endswith("cat"))
                        self.assertEqual("sharp" in sent, "sharp" in typed.lower())
                        self.assertEqual("style" in sent, "style" in typed)

    def test_replies_to_earlier_prompts_or_after_losing_ownership_change_nothing(self):
        self.admins.add((GROUP, OWNER))
        self.update(OWNER, data="force:negative:all")
        earlier = self.settings.pending[OWNER][2]
        self.update(OWNER, data=f"force:negative:{GROUP}")
        current = self.settings.pending[OWNER][2]
        self.assertNotEqual(earlier, current)
        self.assertEqual(self.update(OWNER, text="wrong place", reply=earlier), [])
        self.assertEqual(self.shared.forced_prompts, {})
        self.update(OWNER, text="hat", reply=current)
        self.assertEqual(self.groups[GROUP].forced_prompts["negative"], "hat")
        self.assertFalse(self.path.exists())

        self.update(OWNER, data="force:negative:all")
        prompt = self.settings.pending[OWNER][2]
        self.owner = ADMIN
        (reply,) = self.update(OWNER, text="-", reply=prompt)
        self.assertEqual(reply["text"], translate("zh-Hant", "forced_denied"))
        self.assertFalse(self.path.exists())
        self.edit(ADMIN, "negative", "all", "-")
        self.assertEqual(self.shared.forced_prompts, {"negative": ""})

    def test_groups_receive_the_shared_prompts_from_the_poll_loop(self):
        self.shared.save_forced_prompts({"negative": "nsfw"})
        created = []

        class Stop(Exception):
            pass

        def create(*args, **kwargs):
            created.append(kwargs["shared_prompts"])
            raise Stop

        with (
            bot_files(self.root),
            patch.object(bot, "Bot", create),
            bot.ExitStack() as workers,
            self.assertRaises(Stop),
        ):
            bot.poll_bot(API, Mock(), workers)
        self.assertEqual(created[0].forced_prompts, {"negative": "nsfw"})


if __name__ == "__main__":
    unittest.main()
