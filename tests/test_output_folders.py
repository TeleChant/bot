import errno
import json
import os
import re
import shutil
import stat
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path, PureWindowsPath
from queue import SimpleQueue
from unittest.mock import Mock, patch


from PIL import Image, PngImagePlugin

import bot
import output_folders
import workflow_defaults
import telegram_api
from tests.fake_telegram import FakeTransport
from tests.workflows import filled_example

API = "https://telegram.test/api"
GROUP, OTHER = -1001234567890, -1001234567891
BOT, ALICE = 42, 7
TITLES = {GROUP: "畫圖群", OTHER: "畫圖群"}


def comfy_save(output, prefix):
    """Choose the path that ComfyUI's Save Image node would use."""
    folder = (output / prefix).parent
    folder.mkdir(parents=True, exist_ok=True)
    name = Path(prefix).name.replace("%month%", "12")
    pattern = re.compile(re.escape(name) + r"_(\d+)_\.png")
    used = [int(m[1]) for p in folder.iterdir() if (m := pattern.fullmatch(p.name))]
    return folder / f"{name}_{max(used, default=0) + 1:05}_.png"


class NameTest(unittest.TestCase):
    def test_names_work_on_every_system_and_keep_their_number(self):
        for name, expected in (
            ("貓咪", "貓咪 (33)"),
            ("  Cats   and\ndogs ", "Cats and dogs (33)"),
            ('a<b>c:d"e/f\\g|h?i*j%year%', "a b c d e f g h i j year (33)"),
            ("../../etc", "etc (33)"),
            ("...", "(33)"),
            ("", "(33)"),
            (" . ", "(33)"),
            ("CON", "_CON (33)"),
            ("nul.txt", "_nul.txt (33)"),
            ("COM1 .a.b", "_COM1 .a.b (33)"),
            ("lpt¹", "_lpt¹ (33)"),
            ("Console", "Console (33)"),
            ("COM10", "COM10 (33)"),
            ("x. ", "x (33)"),
            ("a (12)", "a (12) (33)"),
            ("evil\u202egnp.exe", "evilgnp.exe (33)"),
            ("\x00\ud800x", "x (33)"),
            ("e\u0301", "\u00e9 (33)"),
            ("👩‍🎨 art", "👩‍🎨 art (33)"),
            ("長" * 100, "長" * 40 + " (33)"),
        ):
            with self.subTest(name=name):
                folder = output_folders.folder_name(name, 33)
                self.assertEqual(folder, expected)
                self.assertEqual(output_folders.folder_number(folder), 33)
                self.assertLess(len(folder.encode()), 255)
                self.assertNotRegex(folder, r'[<>:"/\\|?*%\x00-\x1f]|[ .]$|^[ .]')
        for name in ("Cats(33)", "貓(33)", "(33)", "Cats (33) ", "a (1)(33)"):
            with self.subTest(name=name):
                self.assertEqual(output_folders.folder_number(name), 33)
        for name in ("33", "a 33", "a (x)", "a (33) copy", "(33", "(3 3)", "(３３)"):
            with self.subTest(name=name):
                self.assertIsNone(output_folders.folder_number(name))

    def test_prefix_always_stays_in_the_folder(self):
        folder = "TeleChant/A (1)/B (2)"
        for prefix, rest in (
            ("TeleChant", "TeleChant"),
            ("mine/%year%/cat", "mine/%year%/cat"),
            ("mine\\cat", "mine/cat"),
            ("../../cat", "cat"),
            ("a/../../../cat", "cat"),
            ("/etc/cat", "cat"),
            ("C:\\x\\cat", "cat"),
            ("C:cat", "C:cat"),
            ("", "ComfyUI"),
            ("..", "ComfyUI"),
            ("a/..", "ComfyUI"),
            ("TeleChant/Old (9)/Name (8)/cat", "cat"),
            # Only the exact default of the earlier version gets the new name.
            ("TeleComfy", "TeleChant"),
            ("TeleComfy/Old (9)/Name (8)/TeleComfy", "TeleChant"),
            ("TeleComfy/Old (9)/Name (8)/cat", "cat"),
            ("TeleComfy/Old (9)/Name (8)/cats/TeleComfy", "cats/TeleComfy"),
            ("TeleComfy_cats", "TeleComfy_cats"),
            ("cats/TeleComfy", "cats/TeleComfy"),
            ("TeleComfy/cats", "TeleComfy/cats"),
            ("TeleComfy-%year%", "TeleComfy-%year%"),
            ("%date:yyyy%/TeleComfy", "%date:yyyy%/TeleComfy"),
            ("telecomfy", "telecomfy"),
            ("TELECOMFY", "TELECOMFY"),
            ("TeleChant/Old (9)/Name (8)/x/../../../cat", "cat"),
            ("TeleChant/mine/deep/cat", "TeleChant/mine/deep/cat"),
        ):
            with self.subTest(prefix=prefix):
                placed = output_folders.place_prefix(prefix, folder)
                self.assertEqual(placed, f"{folder}/{rest}")
                # Rerolls start from the placed prefix.
                self.assertEqual(output_folders.place_prefix(placed, folder), placed)


class OutputFolderTest(unittest.TestCase):
    """Runs real jobs with a fake ComfyUI that numbers files like the real one."""

    def test_filename_dots_are_normalized_without_renaming_the_folder(self):
        self.assertEqual(
            output_folders.place_prefix("folder..name/a...b", "target"),
            "target/folder..name/a.b",
        )
        self.assertEqual(output_folders.place_prefix("...", "target"), "target/ComfyUI")
        self.assertEqual(
            output_folders.place_prefix("folder..name/...", "target"),
            "target/folder..name/ComfyUI",
        )

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.output = root / "comfy" / "output"
        self.output.mkdir(parents=True)
        data = root / "data"
        data.mkdir()
        self.example = Path(bot.__file__).with_name("examples")
        for name, value in {
            "ROOMS_FILE": root / "rooms.json",
            "WORKFLOW": filled_example(root),
            "TAG_WORKFLOW": Path("no-tagger.json"),
            "OUTPUT": self.output,
            "DATA": data,
            "render": self.render,
            "fetch_render_image": self.fetch_render_image,
            "upload": self.upload,
            "comfy_queue": lambda: False,
            "use_comfy_folders": lambda: None,
        }.items():
            stack.enter_context(patch.object(bot, name, value))
        requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(requests))
        )
        self.photos, self.sent, self.files, self.next_id = [], [], [], 100
        self.title_error = None
        self.admins = set()
        self.idle = bot.IdleTimer(5)
        self.renderer = stack.enter_context(ThreadPoolExecutor(1))
        self.groups = {}
        for chat in (GROUP, OTHER):
            group = self.groups[chat] = self.open_group(chat)
            group.initialized = True
            group.rooms = {bot.SETTINGS: {"thread": 17}}
            group.save_rooms()

    def open_group(self, chat):
        group = bot.Bot(API, chat, self.idle, self.renderer, SimpleQueue())
        group.transfers = Mock(submit=lambda send, *args: send(*args))
        return group

    def request(self, url, fields=None, **kwargs):
        method = url.rpartition("/")[2]
        if method == "getChat":
            if self.title_error:
                raise self.title_error
            return {"result": {"title": TITLES[fields["chat_id"]]}}
        if method == "getChatMember":
            admin = (fields["chat_id"], fields["user_id"]) in self.admins
            return {"result": {"status": "administrator" if admin else "member"}}
        self.sent.append((method, fields))
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def render(self, workflow, progress):
        """Save an image with the prompt that ComfyUI would store in it."""
        if "nodes" in workflow:
            saves = [
                bot.get_widget(node, "filename_prefix")
                for node in workflow["nodes"]
                if node["type"] == "SaveImage"
            ]
        else:
            saves = [
                workflow[key]["inputs"]["filename_prefix"]
                for key in bot.graph_nodes(workflow, "SaveImage")
            ]
        (prefix,) = saves
        path = comfy_save(self.output, prefix)
        self.save(path, prefix)
        return [
            (
                {
                    "filename": path.name,
                    "subfolder": path.parent.relative_to(self.output).as_posix(),
                    "type": "output",
                },
                ("12", 0, 1),
            )
        ]

    def fetch_render_image(self, image, progress):
        return (self.output / image["subfolder"] / image["filename"]).read_bytes()

    def save(self, path, prefix="TeleChant"):
        path.parent.mkdir(parents=True, exist_ok=True)
        graph = json.loads(json.dumps(GRAPH))
        graph["12"]["inputs"]["filename_prefix"] = prefix
        info = PngImagePlugin.PngInfo()
        info.add_text("prompt", json.dumps(graph))
        self.color = getattr(self, "color", 0) + 1  # Every image is different.
        Image.new("RGB", (8, 8), (self.color, 0, 0)).save(path, pnginfo=info)

    def upload(self, api, method, fields, kind, name, data):
        if method == "sendDocument":
            self.files.append((name, fields))
            return {"result": {}}
        fields = fields()
        self.next_id += 1
        photo = {
            "message_id": self.next_id,
            "date": 1,
            "chat": {"id": fields["chat_id"], "type": "supergroup", "is_forum": True},
            "from": {"id": BOT, "is_bot": True},
            "photo": [{"file_id": "a"}],
            "reply_markup": fields["reply_markup"],
        }
        if "message_thread_id" in fields:
            photo["message_thread_id"] = fields["message_thread_id"]
        self.photos.append(photo)
        return {"result": photo}

    def dispatch(self, update):
        bot.handle_update(update, self.groups, self.open_group, API, "TestBot", BOT)
        for job in list(self.idle.jobs):
            job.result(5)

    def prompt(self, chat=GROUP, thread=33, *, topic="貓咪", text="a cat", **fields):
        message = {
            "message_id": 5,
            "date": 1,
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "from": {"id": ALICE},
            "text": text,
            **fields,
        }
        if thread is not None:
            message["message_thread_id"] = thread
            if topic is not None:
                message["reply_to_message"] = {
                    "message_id": thread,
                    "forum_topic_created": {"name": topic},
                }
        count = len(self.photos)
        self.dispatch({"message": message})
        self.assertEqual(len(self.photos), count + 1)
        return self.photos[-1]

    def press(self, photo, action):
        data = next(
            entry["callback_data"]
            for row in photo["reply_markup"]["inline_keyboard"]
            for entry in row
            if entry["callback_data"].startswith(f"{action}:")
        )
        self.sent.clear()
        self.dispatch(
            {
                "callback_query": {
                    "id": "tap",
                    "from": {"id": ALICE},
                    "message": photo,
                    "data": data,
                }
            }
        )
        return [
            fields["text"]
            for method, fields in self.sent
            if method == "sendMessage" and "disable_notification" not in fields
        ]

    def tree(self):
        return sorted(
            path.relative_to(self.output).as_posix()
            for path in self.output.rglob("*")
            if path.is_file() and path.name != output_folders.LOCATION_FILE
        )

    def test_each_group_and_topic_has_its_own_folder(self):
        self.prompt()
        self.prompt()
        self.prompt(thread=34)  # Another topic with the same name.
        self.prompt(chat=OTHER)  # Another group with the same names.
        self.prompt(thread=None)
        self.assertEqual(
            self.tree(),
            sorted(
                [
                    "TeleChant/畫圖群 (1234567890)/貓咪 (33)/TeleChant_00001_.png",
                    "TeleChant/畫圖群 (1234567890)/貓咪 (33)/TeleChant_00002_.png",
                    "TeleChant/畫圖群 (1234567890)/貓咪 (34)/TeleChant_00001_.png",
                    "TeleChant/畫圖群 (1234567890)/General (1)/TeleChant_00001_.png",
                    "TeleChant/畫圖群 (1234567891)/貓咪 (33)/TeleChant_00001_.png",
                ]
            ),
        )
        for photo in self.photos:
            for row in photo["reply_markup"]["inline_keyboard"]:
                for entry in row:
                    self.assertLessEqual(len(entry["callback_data"].encode()), 64)
        # The host's workflow file is only read.
        saved = json.loads(bot.WORKFLOW.read_text(encoding="utf-8"))
        node = next(n for n in saved["nodes"] if n["type"] == "SaveImage")
        self.assertEqual(node["widgets_values"], ["TeleChant"])

    def test_buttons_use_the_image_of_their_own_topic(self):
        """All four images have the same file name."""
        photos = [
            self.prompt(),
            self.prompt(thread=34),
            self.prompt(chat=OTHER),
            self.prompt(thread=None),
        ]
        folders = [path.rpartition("/")[0] for path in self.tree()]
        for photo in photos:
            chat, thread = photo["chat"]["id"], photo.get("message_thread_id")
            group, topic = output_folders.group_number(chat), thread or 1
            with self.subTest(group=group, topic=topic):
                for action, count in (("again", 1), ("again4", 4), ("hires", 1)):
                    before = set(self.tree())
                    self.assertEqual(self.press(photo, action), [])
                    new = set(self.tree()) - before
                    self.assertEqual(len(new), count)
                    for name in new:
                        self.assertIn(f"({group})/", name)
                        self.assertIn(f"({topic})/TeleChant_", name)
                        self.assertEqual(name.count("/"), 3)
                self.files.clear()
                self.assertEqual(self.press(photo, "original"), [])
                self.assertEqual(self.files[0][0], f"TeleChant_00001_ ({topic}).png")
        self.assertEqual({p.rpartition("/")[0] for p in self.tree()}, set(folders))

    def earlier_version(self):
        """Work like the version before the new name, with its own workflow file."""
        workflow = json.loads(bot.WORKFLOW.read_text("utf-8"))
        path = self.output.parent / "workflow.json"
        path.write_text(json.dumps(workflow_defaults.earlier_example(workflow)))
        patcher = patch.object(bot, "WORKFLOW", path)
        patcher.start()
        self.addCleanup(patcher.stop)
        return patch.object(output_folders, "ROOT", "TeleComfy")

    def test_every_button_works_after_the_folder_got_its_new_name(self):
        with self.earlier_version():
            old = [self.prompt(), self.prompt(thread=34), self.prompt(chat=OTHER)]
            self.press(old[0], "again4")
            old.append(self.photos[-1])
            # Hires starts from a saved image, and records its path.
            chosen = self.tree()[0]
            source = f"{chosen} [output]"
            with patch.dict(GRAPH, {"20": node("LoadImage", image=source)}):
                self.press(old[0], "hires")
                hires = self.photos[-1]
            kept = {p: (self.output / p).read_bytes() for p in self.tree()}
            names = [self.name_of(photo) for photo in (*old, hires)]
            contents = [
                self.groups[photo["chat"]["id"]].image_file(photo, name).read_bytes()
                for photo, name in zip((*old, hires), names)
            ]
        (self.output / "TeleComfy").rename(self.output / "TeleChant")
        for photo, name, content in zip((*old, hires), names, contents):
            group = self.groups[photo["chat"]["id"]]
            self.assertEqual(group.image_file(photo, name).read_bytes(), content)
            for action in ("again", "again4", "original", "cover"):
                self.assertEqual(self.press(photo, action), [])
            end = time.monotonic() + 5  # Another thread changes the spoiler.
            while time.monotonic() < end and not any(
                method == "editMessageMedia" for method, _ in self.sent
            ):
                time.sleep(0.01)
            self.assertIn("editMessageMedia", [method for method, _ in self.sent])
        self.assertFalse((self.output / "TeleComfy").exists())
        for path, content in kept.items():
            path = path.replace("TeleComfy/", "TeleChant/", 1)
            self.assertEqual((self.output / path).read_bytes(), content)
        # The recorded path leads to the same image.
        graph = {"20": node("LoadImage", image=source)}
        bot.place_images(graph, "TeleChant/A (1)/B (2)")
        moved = chosen.replace("TeleComfy/", "TeleChant/", 1)
        self.assertEqual(graph["20"]["inputs"]["image"], f"{moved} [output]")

    def test_the_host_s_own_prefix_counts_on_in_the_renamed_folder(self):
        workflow = json.loads(bot.WORKFLOW.read_text("utf-8"))
        bot.set_widget(bot.find_node(workflow, "SaveImage"), "filename_prefix", "cat")
        path = self.output.parent / "own.json"
        path.write_text(json.dumps(workflow))
        with patch.object(bot, "WORKFLOW", path):
            with patch.object(output_folders, "ROOT", "TeleComfy"):
                old = [self.prompt(), self.prompt()]
            (self.output / "TeleComfy").rename(self.output / "TeleChant")
            new = self.prompt()
        self.assertEqual(self.name_of(new), "@cat_00003_.png")
        for photo in (*old, new):
            self.assertEqual(self.press(photo, "original"), [])

    def test_a_recorded_path_only_leads_to_the_new_place(self):
        """An image recorded this path before the folder got its new name."""
        recorded = "TeleComfy/g (1)/t (2)/a.png"
        image, copy = "TeleChant/g (1)/t (2)/a.png", "TeleChant/copy (1)/t (2)/a.png"
        old = self.output / "TeleComfy"
        for name, files, prepare, expected in (
            ("usual", {image: "mine"}, None, "mine"),
            ("other image there", {image: "mine", recorded: "other"}, None, "mine"),
            (
                "empty folder there",
                {image: "mine"},
                lambda: (old / "g (1)/t (2)").mkdir(parents=True),
                "mine",
            ),
            (
                "link there",
                {image: "mine"},
                lambda: old.symlink_to(self.output / "TeleChant"),
                "mine",
            ),
            ("copy of the group", {image: "mine", copy: "other"}, None, "mine"),
            (
                "deleted, but in a copy",
                {copy: "other"},
                lambda: (self.output / image).parent.mkdir(parents=True),
                None,
            ),
            ("new topic name", {"TeleChant/g (1)/new (2)/a.png": "mine"}, None, "mine"),
            ("only there", {recorded: "mine"}, None, None),
        ):
            with self.subTest(name=name):
                if old.is_symlink():
                    old.unlink()
                shutil.rmtree(self.output)
                self.output.mkdir()
                for path, text in files.items():
                    (self.output / path).parent.mkdir(parents=True, exist_ok=True)
                    (self.output / path).write_text(text)
                if prepare:
                    prepare()
                found = bot.output_file(recorded)
                self.assertEqual(found and found.read_text(), expected)
                graph = {"20": node("LoadImage", image=f"{recorded} [output]")}
                exists = bot.TunePanels.selected_exists(f"{recorded} [output]")
                self.assertEqual(exists, expected is not None)
                if expected is None:
                    with self.assertRaisesRegex(bot.ComfyError, "image_missing"):
                        bot.place_images(graph, "TeleChant/A (1)/B (2)")
                    continue
                bot.place_images(graph, "TeleChant/A (1)/B (2)")
                source = graph["20"]["inputs"]["image"]
                self.assertTrue(source.startswith("TeleChant/"))

    @unittest.skipIf(os.name == "nt", "Windows has no such names")
    def test_a_folder_name_with_a_backslash_keeps_its_images(self):
        for group, topic in (("a\\b", "t"), ("g", "c\\d"), ("a\\b", "c\\d")):
            rest = f"{group} (1)/{topic} (2)/x.png"
            path = self.output / "TeleChant" / rest
            path.parent.mkdir(parents=True)
            path.write_text(rest)
            # Another folder has these numbers, and the same file name.
            other = self.output / "TeleChant/copy (1)/copy (2)/x.png"
            other.parent.mkdir(parents=True)
            other.write_text("other")
            for root in ("TeleComfy", "TeleChant"):
                with self.subTest(group=group, topic=topic, root=root):
                    recorded = f"{root}/{rest}"
                    self.assertEqual(bot.output_file(recorded), path)
                    graph = {"20": node("LoadImage", image=f"{recorded} [output]")}
                    bot.place_images(graph, "TeleChant/A (1)/B (2)")
                    source = graph["20"]["inputs"]["image"]
                    self.assertEqual(source, f"TeleChant/{rest} [output]")
            shutil.rmtree(self.output / "TeleChant")

    def test_new_images_only_use_the_new_name(self):
        with self.earlier_version():
            photo = self.prompt()
        self.prompt()
        folders = {p.rpartition("/")[0] for p in self.tree()}
        self.assertEqual(
            folders,
            {
                f"{root}/畫圖群 (1234567890)/貓咪 (33)"
                for root in ("TeleComfy", "TeleChant")
            },
        )
        self.assertIsNone(self.groups[GROUP].image_file(photo, self.name_of(photo)))

    @staticmethod
    def name_of(photo):
        return next(
            entry["callback_data"].partition(":")[2]
            for row in photo["reply_markup"]["inline_keyboard"]
            for entry in row
            if entry["callback_data"].startswith("original:")
        )

    def old_photo(self, name, thread=33):
        """Return a photo that was sent before images had folders."""
        self.save(self.output / name)
        photo = json.loads(json.dumps(self.prompt(thread=thread)))
        for row in photo["reply_markup"]["inline_keyboard"]:
            for entry in row:
                action, _, value = entry["callback_data"].partition(":")
                if action in ("again", "again4", "hires", "original"):
                    entry["callback_data"] = f"{action}:{name}"
        return photo

    def test_old_and_new_buttons_work_side_by_side(self):
        old = self.old_photo("TeleChant_00001_.png")
        new = self.photos[-1]
        used = []
        real = bot.load_graph_with_base

        def load(source):
            if isinstance(source, Path):
                used.append(source.relative_to(self.output).as_posix())
            return real(source)

        with patch.object(bot, "load_graph_with_base", load):
            for photo, name in (
                (old, "TeleChant_00001_.png"),
                (new, "TeleChant/畫圖群 (1234567890)/貓咪 (33)/TeleChant_00001_.png"),
            ):
                for action in ("again", "hires"):
                    with self.subTest(name=name, action=action):
                        used.clear()
                        count = len(self.photos)
                        with self.assertNoLogs(level="ERROR"):
                            self.assertEqual(self.press(photo, action), [])
                        self.assertEqual(used, [name])
                        self.assertEqual(len(self.photos), count + 1)
                        self.assertNotIn(
                            self.groups[GROUP].tr("job_failed"),
                            [fields.get("text") for _, fields in self.sent],
                        )
        self.press(old, "original")
        self.assertEqual(self.files[-1][0], "TeleChant_00001_.png")
        # Images made from an old one go to the topic's folder.
        self.assertEqual(
            [p for p in self.tree() if "/" not in p], ["TeleChant_00001_.png"]
        )

    def test_forwarded_photos_never_open_another_image(self):
        missing = self.groups[GROUP].tr("image_missing")
        photo = self.prompt()
        self.prompt(thread=34)
        self.prompt(chat=OTHER)
        for chat, thread, changes in (
            (GROUP, 34, {"from": {"id": ALICE}}),
            (GROUP, 34, {"forward_origin": {"type": "user"}}),
            (OTHER, 33, {"from": {"id": ALICE}}),
            (GROUP, 33, {"sender_chat": {"id": GROUP}}),
        ):
            copy = {**photo, "message_thread_id": thread, **changes}
            copy["chat"] = {**photo["chat"], "id": chat}
            for action in ("again", "original"):
                with self.subTest(chat=chat, thread=thread, action=action):
                    before = self.tree()
                    self.files.clear()
                    self.assertEqual(self.press(copy, action), [missing])
                    self.assertEqual((self.tree(), self.files), (before, []))

    def test_folders_follow_their_number_when_names_change(self):
        photo = self.prompt()
        group = self.output / "TeleChant" / "畫圖群 (1234567890)"
        with patch.dict(TITLES, {GROUP: "New title"}):
            edited = {"forum_topic_edited": {"name": "狗狗"}}
            self.dispatch({"message": {**photo, "photo": None, **edited}})
            self.prompt(topic="狗狗")
        self.assertEqual([p.name for p in group.iterdir()], ["貓咪 (33)"])

        # The host renames both folders.
        (group / "貓咪 (33)").rename(group / "My cats (33)")
        group.rename(group.with_name("Art (1234567890)"))
        self.assertEqual(self.press(photo, "again"), [])
        self.assertEqual(self.press(photo, "original"), [])
        self.prompt()
        self.assertEqual(
            self.tree(),
            [
                f"TeleChant/Art (1234567890)/My cats (33)/TeleChant_0000{n}_.png"
                for n in range(1, 5)
            ],
        )

    def test_missing_or_ambiguous_images_show_a_notice(self):
        missing = self.groups[GROUP].tr("image_missing")
        photo = self.prompt()
        group = self.output / "TeleChant" / "畫圖群 (1234567890)"
        topic = group / "貓咪 (33)"
        # Another number, no number, and a deleted folder.
        topic.rename(group / "Cats(33)")
        self.assertEqual(self.press(photo, "original"), [])
        self.prompt()
        self.assertEqual([p.name for p in group.iterdir()], ["Cats(33)"])
        (group / "Cats(33)").rename(topic)
        for name in ("貓咪 (35)", "貓咪"):
            topic.rename(group / name)
            self.assertEqual(self.press(photo, "again"), [missing])
            (group / name).rename(topic)
        self.assertEqual(self.press(photo, "again"), [])

        # A copy of the folder is harmless, but a different image is not.
        copy = group / "Copy (33)"
        copy.mkdir()
        image = topic / "TeleChant_00001_.png"
        (copy / image.name).write_bytes(image.read_bytes())
        self.assertEqual(self.press(photo, "original"), [])
        self.save(copy / image.name)
        self.assertEqual(self.press(photo, "original"), [missing])
        (copy / image.name).unlink()
        image.unlink()
        self.assertEqual(self.press(photo, "original"), [missing])

    def test_button_names_cannot_leave_the_folder(self):
        photo = self.prompt()
        self.prompt(thread=34)
        self.save(self.output / "secret.png")
        outside = self.output.parent / "outside.png"
        self.save(outside)
        group = self.groups[GROUP]
        for name in (
            "@../貓咪 (34)/TeleChant_00001_.png",
            "@../../../secret.png",
            f"@{self.output / 'secret.png'}",
            f"@{outside}",
            "@C:/secret.png",
            "@",
            "@.",
            "../secret.png",
        ):
            with self.subTest(name=name):
                self.assertIsNone(group.image_file(photo, name))
        self.assertIsNotNone(group.image_file(photo, "@TeleChant_00001_.png"))

    def test_links_are_never_read_or_written(self):
        group = self.groups[GROUP]
        photo = self.prompt()
        folder = self.output / "TeleChant" / "畫圖群 (1234567890)"
        outside = self.output.parent / "outside"
        (outside / "貓咪 (36)").mkdir(parents=True)
        self.save(outside / "TeleChant_00001_.png")
        self.save(outside / "貓咪 (36)" / "TeleChant_00001_.png")
        cats = folder / "貓咪 (33)"
        (folder / "貓咪 (34)").symlink_to(cats, target_is_directory=True)
        (folder / "貓咪 (35)").symlink_to(outside, target_is_directory=True)
        (cats / "link.png").symlink_to(outside / "TeleChant_00001_.png")
        (cats / "sub").symlink_to(outside, target_is_directory=True)
        for thread, name in (
            (34, "TeleChant_00001_.png"),
            (35, "TeleChant_00001_.png"),
            (33, "link.png"),
            (33, "sub/TeleChant_00001_.png"),
        ):
            with self.subTest(thread=thread, name=name):
                photo["message_thread_id"] = thread
                self.assertIsNone(group.image_file(photo, f"@{name}"))

        def refused(prefix="TeleChant", thread=33):
            workflow = json.loads(self.example_text())
            node = next(n for n in workflow["nodes"] if n["type"] == "SaveImage")
            bot.set_widget(node, "filename_prefix", prefix)
            with self.assertRaisesRegex(bot.ComfyError, "output_link"):
                place = group.output_folder({"message_thread_id": thread})
                bot.place_images(workflow, place)

        group.topic_names.update({34: "貓咪", 35: "貓咪"})
        year = str(time.localtime().tm_year)
        (cats / year).symlink_to(outside, target_is_directory=True)
        for prefix, thread in (
            ("TeleChant", 34),
            ("TeleChant", 35),
            ("sub/cat", 33),
            ("%year%/cat", 33),
        ):
            with self.subTest(prefix=prefix, thread=thread):
                refused(prefix, thread)

        # A linked group folder or top folder is refused as well.
        moved = self.output.parent / "moved"
        for path in (folder, self.output / "TeleChant"):
            with self.subTest(path=path.name):
                path.rename(moved)
                path.symlink_to(moved, target_is_directory=True)
                photo["message_thread_id"] = 33
                self.assertIsNone(group.image_file(photo, "@TeleChant_00001_.png"))
                refused()
                path.unlink()
                moved.rename(path)
        self.assertIsNotNone(group.image_file(photo, "@TeleChant_00001_.png"))

    def test_old_paths_and_sources_never_follow_links_to_another_topic(self):
        self.prompt()
        (name,) = self.tree()
        cats = (self.output / name).parent
        linked = cats.with_name("貓咪 (34)")
        linked.symlink_to(cats, target_is_directory=True)
        (self.output / "cats").symlink_to(cats, target_is_directory=True)
        self.save(self.output / "plain" / "old.png")
        (self.output / "link").symlink_to(self.output / "plain")
        self.save(self.output / "root.png")
        for path, found in (
            (name, name),
            (name.replace("(33)", "(34)"), None),
            ("cats/TeleChant_00001_.png", None),
            ("root.png", "root.png"),
            ("plain/old.png", "plain/old.png"),
            ("link/old.png", None),
            (str(self.output / "root.png"), None),
            ("plain/../root.png", None),
            ("gone.png", None),
            (name.replace("貓咪", "Renamed"), name),
        ):
            with self.subTest(path=path):
                file = bot.output_file(path)
                self.assertEqual(
                    file and file.relative_to(self.output).as_posix(), found
                )

        graph = json.loads(json.dumps(GRAPH))
        for source in (name.replace("(33)", "(34)"), "link/old.png", "gone.png"):
            with self.subTest(source=source):
                graph["20"] = node("LoadImage", image=f"{source} [output]")
                with self.assertRaisesRegex(bot.ComfyError, "image_missing"):
                    bot.place_images(graph, "TeleChant/A (1)/B (2)")
        graph["20"] = node("LoadImage", image="plain/old.png [output]")
        graph["21"] = node("LoadImage", image="upload.png")  # Not an output image.
        bot.place_images(graph, "TeleChant/A (1)/B (2)")
        self.assertEqual(graph["20"]["inputs"]["image"], "plain/old.png [output]")
        self.assertEqual(graph["21"]["inputs"]["image"], "upload.png")

        # A full path still works if two folders have the same number.
        copy = cats.with_name("Copy (33)") / "TeleChant_00001_.png"
        self.save(copy)
        for path in (self.output / name, copy):
            found = bot.output_file(path.relative_to(self.output).as_posix())
            self.assertEqual(found, path)
        # The other folder's image is not a replacement for a deleted one.
        (self.output / name).unlink()
        self.assertIsNone(bot.output_file(name))

    def test_nothing_behind_a_link_is_queried(self):
        photo = self.prompt()
        (name,) = self.tree()
        image = self.output / name
        away = self.output.parent / "away"
        group = self.groups[GROUP]
        for linked in (
            self.output / "TeleChant",
            image.parent.parent,
            image.parent,
            image,
        ):
            queried = []

            def spy(real):
                def query(path, *args, **kwargs):
                    follows = kwargs.get("follow_symlinks", True)
                    path = Path(path)
                    inside = linked in path.parents or away in (path, *path.parents)
                    if inside or (path == linked and follows and real is not lstat):
                        queried.append(path)
                    return real(path, *args, **kwargs)

                return query

            lstat = os.lstat
            linked.rename(away)
            linked.symlink_to(away)
            with (
                self.subTest(linked=linked.name),
                patch.object(os, "stat", spy(os.stat)),
                patch.object(os, "lstat", spy(os.lstat)),
                patch.object(os, "listdir", spy(os.listdir)),
                patch.object(os, "scandir", spy(os.scandir)),
            ):
                if linked != image:
                    with self.assertRaisesRegex(bot.ComfyError, "output_link"):
                        group.output_folder({"message_thread_id": 33})
                self.assertIsNone(bot.output_file(name))
                self.assertIsNone(group.image_file(photo, "@TeleChant_00001_.png"))
                if linked != image:
                    folder = str(Path(name).parent)
                    self.assertTrue(
                        output_folders.has_links(self.output, f"{folder}/x")
                    )
            self.assertEqual(queried, [])
            linked.unlink()
            away.rename(linked)
        self.assertIsNotNone(group.image_file(photo, "@TeleChant_00001_.png"))

    def test_windows_paths_and_junctions_are_refused(self):
        for name in (
            "\\x.png",
            "C:x.png",
            "C:\\x.png",
            "\\\\host\\share\\x.png",
            "..\\x.png",
            "a/C:x.png",
            "a/C:/x.png",
            "a\\D:\\b\\x.png",
        ):
            with (
                self.subTest(name=name),
                patch.object(output_folders, "PurePath", PureWindowsPath),
            ):
                self.assertIsNone(output_folders.safe_path(self.output, name))
        junction = Mock(st_mode=stat.S_IFDIR, st_reparse_tag=0xA0000003)
        cloud = Mock(st_mode=stat.S_IFDIR, st_reparse_tag=0x9000001A)
        for info, linked in ((junction, True), (cloud, False)):
            with patch.object(output_folders.os, "lstat", return_value=info):
                self.assertIs(output_folders.is_link(self.output), linked)

    def test_paths_that_cannot_be_checked_are_refused(self):
        photo = self.prompt()
        (name,) = self.tree()
        group = self.output / "TeleChant" / "畫圖群 (1234567890)"
        real = os.lstat
        for error in (PermissionError(13, "no"), OSError(5, "io"), ValueError("null")):
            looked = []

            def lstat(path, *args, **kwargs):
                if Path(path) == group:
                    raise error
                if group in Path(path).parents:
                    looked.append(path)
                return real(path, *args, **kwargs)

            with (
                self.subTest(error=type(error).__name__),
                patch.object(os, "lstat", lstat),
            ):
                self.assertIsNone(bot.output_file(name))
                self.assertTrue(output_folders.has_links(self.output, name))
                with self.assertRaisesRegex(bot.ComfyError, "output_link"):
                    self.groups[GROUP].output_folder({"message_thread_id": 33})
                self.assertEqual(looked, [])
        self.assertFalse(
            output_folders.has_links(self.output, "TeleChant/New (1)/New (2)/x")
        )
        # The host does not allow the bot to list the folder.
        missing = self.groups[GROUP].tr("image_missing")
        with patch.object(Path, "iterdir", side_effect=PermissionError(13, "no")):
            for action in ("again", "original"):
                self.assertEqual(self.press(photo, action), [missing])
        self.assertEqual(self.press(photo, "original"), [])

    def test_an_unusable_folder_is_never_replaced_by_another(self):
        group = self.groups[GROUP]
        photo = self.prompt()
        (name,) = self.tree()
        image = self.output / name
        cats, reply = image.parent, {"message_thread_id": 33}
        group.topic_names[33] = "Renamed"

        def refused():
            with self.assertRaisesRegex(bot.ComfyError, "output_link"):
                group.output_folder(reply)

        def unreadable(blocked):
            real = os.lstat

            def lstat(path, *args, **kwargs):
                if Path(path) == blocked:
                    raise PermissionError(13, "no")
                return real(path, *args, **kwargs)

            return patch.object(os, "lstat", lstat)

        # The renamed topic must not start a new folder.
        with unreadable(cats):
            refused()
            self.assertIsNone(group.image_file(photo, "@TeleChant_00001_.png"))

        # Another folder with this number has a different image with the same name.
        other = cats.with_name("Other (33)")
        self.save(other / image.name)
        for blocked in (cats, image, other, other / image.name):
            with self.subTest(blocked=blocked), unreadable(blocked):
                self.assertIsNone(group.image_file(photo, "@TeleChant_00001_.png"))

        # The same applies if one of the images is a link.
        moved = self.output.parent / "moved.png"
        image.rename(moved)
        image.symlink_to(moved)
        self.assertIsNone(group.image_file(photo, "@TeleChant_00001_.png"))
        image.unlink()
        moved.rename(image)

        # The host moves the folder away and leaves a link.
        (other / image.name).unlink()
        other.rmdir()
        away = self.output.parent / "away"
        cats.rename(away)
        cats.symlink_to(away, target_is_directory=True)
        refused()
        self.save(other / image.name)
        self.assertIsNone(group.image_file(photo, "@TeleChant_00001_.png"))
        refused()
        (other / image.name).unlink()
        other.rmdir()
        cats.unlink()
        away.rename(cats)
        self.assertEqual(group.image_file(photo, "@TeleChant_00001_.png"), image)
        self.assertEqual(group.output_folder(reply), Path(name).parent.as_posix())

    def test_an_output_folder_that_became_a_link_is_refused(self):
        group = self.groups[GROUP]
        photo = self.prompt()
        (name,) = self.tree()
        self.save(self.output / "old.png")
        folder = Path(name).parent.as_posix()
        away = self.output.parent.parent / "away"
        for linked in (self.output, self.output.parent):
            with self.subTest(linked=linked.name):
                linked.rename(away)
                linked.symlink_to(away, target_is_directory=True)
                button = "@TeleChant_00001_.png"
                self.assertIsNone(group.image_file(photo, button))
                self.assertIsNone(bot.output_file("old.png"))
                self.assertIsNone(bot.output_file(name))
                self.assertTrue(output_folders.has_links(self.output, f"{folder}/x"))
                with self.assertRaisesRegex(bot.ComfyError, "output_link"):
                    group.output_folder({"message_thread_id": 33})
                linked.unlink()
                away.rename(linked)
                self.assertIsNotNone(group.image_file(photo, button))
                self.assertIsNotNone(bot.output_file("old.png"))

    def test_a_failed_folder_check_only_hides_the_image(self):
        self.prompt()
        (name,) = self.tree()
        renamed = name.replace("貓咪", "Renamed")
        self.assertIsNotNone(bot.output_file(renamed))
        with patch.object(Path, "is_dir", side_effect=PermissionError(13, "no")):
            self.assertIsNone(bot.output_file(renamed))

    def test_a_file_in_place_of_a_folder_is_refused(self):
        group = self.groups[GROUP]
        self.prompt()
        (name,) = self.tree()
        folder = Path(name).parent.as_posix()
        (self.output / folder / "sub").write_text("a file")
        self.assertTrue(output_folders.has_links(self.output, f"{folder}/sub/deep/x"))
        self.assertIsNone(bot.output_file(f"{folder}/sub/deep/x.png"))
        self.assertFalse(output_folders.has_links(self.output, f"{folder}/new/deep/x"))
        top = self.output / "TeleChant"
        top.rename(self.output.parent / "moved")
        top.write_text("a file")
        with self.assertRaisesRegex(bot.ComfyError, "output_link"):
            group.output_folder({"message_thread_id": 33})
        self.assertIsNone(bot.output_file(name))

    def test_a_refused_folder_ends_the_job_with_a_notice(self):
        group = self.groups[GROUP]
        folder = self.output / "TeleChant" / "畫圖群 (1234567890)"
        folder.mkdir(parents=True)
        outside = self.output.parent / "outside"
        outside.mkdir()
        (folder / "貓咪 (33)").symlink_to(outside, target_is_directory=True)
        with patch.object(bot, "render") as render, self.assertRaises(AssertionError):
            self.prompt()  # No photo arrives.
        render.assert_not_called()
        self.assertTrue(all(job.done() for job in self.idle.jobs))
        shown = [fields["text"] for method, fields in self.sent if "text" in fields]
        self.assertEqual(shown[-1], f"❌ {group.tr('output_link')}")
        self.assertEqual(list(outside.iterdir()), [])

    def test_the_first_start_message_names_its_topic(self):
        chat = -1001234567899
        message = {
            "message_id": 5,
            "date": 1,
            "message_thread_id": 33,
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "from": {"id": ALICE},
            "text": "/start",
            "reply_to_message": {"forum_topic_created": {"name": "Birds"}},
        }
        TITLES[chat] = "New"
        self.addCleanup(TITLES.pop, chat)
        status = {"result": {"status": "administrator"}}
        real = self.request

        def request(url, fields=None, **kwargs):
            if url.endswith("/getChatMember"):
                return status
            if url.endswith("/createForumTopic"):
                self.next_id += 1
                return {"result": {"message_thread_id": self.next_id}}
            return real(url, fields, **kwargs)

        bot.request_json.side_effect = request
        self.dispatch({"message": message})
        group = self.groups[chat]
        self.assertTrue(group.initialized)
        self.assertEqual(group.topic_names.get(33), "Birds")
        self.assertEqual(self.open_group(chat).topic_names.get(33), "Birds")

    def example_text(self):
        return (self.example / "text-to-image-hires.json").read_text(encoding="utf-8")

    def test_a_group_stores_nothing_before_the_host_approves_it(self):
        chat = -1001234567899
        message = {
            "message_id": 5,
            "message_thread_id": 33,
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "from": {"id": ALICE},
            "text": "/start",
            "reply_to_message": {"forum_topic_created": {"name": "Secret"}},
        }
        setup = Mock()
        self.admins.add((chat, ALICE))
        before = sorted(self.output.parent.iterdir())
        update = {"message": message}
        bot.handle_update(
            update, self.groups, self.open_group, API, "TestBot", BOT, host_setup=setup
        )
        setup.begin.assert_called_once()
        self.assertEqual(sorted(self.output.parent.iterdir()), before)
        self.assertEqual(setup.begin.call_args.args[0].topic_names, {})

    def test_topic_names_come_from_messages_and_survive_a_restart(self):
        group = self.groups[GROUP]
        self.prompt(topic=None)  # A reply to someone hides the name.
        self.assertIn(
            "話題 (33)" if group.language == "zh-Hant" else "(33)", self.tree()[0]
        )
        self.assertEqual(group.topic_names, {})
        chat = {"id": GROUP, "type": "supergroup", "is_forum": True}
        service = {"message_id": 34, "message_thread_id": 34, "chat": chat}
        for change, expected in (
            ({"forum_topic_created": {"name": "Birds"}}, "Birds"),
            ({"forum_topic_edited": {}}, "Birds"),  # Only the icon changed.
            ({"forum_topic_edited": {"name": "Big birds"}}, "Big birds"),
        ):
            self.dispatch({"message": {**service, **change, "from": {"id": ALICE}}})
            self.assertEqual(group.topic_names, {34: expected})
        self.groups[GROUP] = self.open_group(GROUP)
        self.prompt(thread=34, topic=None)
        self.prompt(thread=34, topic="Birds")  # The first name never replaces it.
        self.assertIn(
            "TeleChant/畫圖群 (1234567890)/Big birds (34)/TeleChant_00002_.png",
            self.tree(),
        )

    def test_unavailable_titles_and_failed_saves_do_not_stop_a_job(self):
        self.title_error = OSError("offline")
        with (
            patch.object(self.groups[GROUP], "save_rooms", side_effect=PermissionError),
            self.assertLogs(level="WARNING") as logs,
        ):
            self.prompt()
        self.assertNotIn("貓咪", "".join(logs.output))
        self.assertRegex(self.tree()[0], r"TeleChant/\S+ \(1234567890\)/貓咪 \(33\)/")

    def test_custom_prefixes_and_long_names(self):
        workflow = json.loads(bot.WORKFLOW.read_text(encoding="utf-8"))
        node = next(n for n in workflow["nodes"] if n["type"] == "SaveImage")
        custom = self.output.parent / "custom.json"
        for prefix, buttons in (
            ("mine/cat", True),
            ("n" * 43, True),  # original:@ and _00001_.png leave 43 bytes.
            ("n" * 44, False),
        ):
            with self.subTest(prefix=prefix), patch.object(bot, "WORKFLOW", custom):
                bot.set_widget(node, "filename_prefix", prefix)
                custom.write_text(json.dumps(workflow), encoding="utf-8")
                photo = self.prompt()
                rest = f"貓咪 (33)/{prefix}_00001_.png"
                self.assertTrue(any(p.endswith(rest) for p in self.tree()))
                data = [
                    entry["callback_data"]
                    for row in photo["reply_markup"]["inline_keyboard"]
                    for entry in row
                ]
                self.assertTrue(all(len(value.encode()) <= 64 for value in data))
                self.assertEqual(
                    any(value.startswith("original:@") for value in data), buttons
                )
                if buttons:
                    self.assertEqual(self.press(photo, "again"), [])
                    rest = f"貓咪 (33)/{prefix}_00002_.png"
                    self.assertTrue(any(p.endswith(rest) for p in self.tree()))

    def select_output(self, path):
        self.output = bot.OUTPUT = path

    @property
    def marker(self):
        return self.output / "TeleChant" / output_folders.LOCATION_FILE

    @property
    def location_record(self):
        return bot.DATA / output_folders.LOCATION_RECORD

    def test_unchanged_installation_keeps_names_and_buttons(self):
        host_file = self.marker.with_name("Location.txt")
        host_file.parent.mkdir()
        host_file.write_text("Host notes", encoding="utf-8")
        with patch("os.link", side_effect=OSError(errno.ENOTSUP, "no hard links")):
            first = self.prompt()
        marker = self.marker.read_bytes()
        self.assertTrue(marker.startswith(b"\n"))
        self.assertIs(json.loads(self.location_record.read_bytes()), True)
        if os.name != "nt":
            mode = stat.S_IMODE(host_file.stat().st_mode)
            self.assertEqual(stat.S_IMODE(self.marker.stat().st_mode), mode)
            self.assertEqual(stat.S_IMODE(self.location_record.stat().st_mode), mode)
        second = self.prompt()
        self.assertEqual(self.name_of(first), "@TeleChant_00001_.png")
        self.assertEqual(self.name_of(second), "@TeleChant_00002_.png")
        self.assertEqual(len(self.tree()), 3)
        self.assertEqual(host_file.read_text(encoding="utf-8"), "Host notes")
        self.assertEqual(self.press(first, "original"), [])
        self.assertEqual(self.files[-1][0], "TeleChant_00001_ (33).png")
        self.assertEqual(list(bot.DATA.iterdir()), [self.location_record])
        self.assertEqual(self.marker.read_bytes(), marker)
        self.assertFalse(
            any(
                "image_buttons_unavailable" in fields.get("text", "")
                for _, fields in self.sent
            )
        )
        workflow = json.loads(bot.WORKFLOW.read_text(encoding="utf-8"))
        save = bot.find_node(workflow, "SaveImage")
        photos = []
        for prefix, expected in (
            ("pic~%month%", "pic~12"),
            ("pic~a%month%", "pic~a12"),
            ("pic~512", "pic~512"),
            ("2026~artwork", "2026~artwork"),
            ("foo~abc", "foo~abc"),
        ):
            with self.subTest(prefix=prefix):
                bot.set_widget(save, "filename_prefix", prefix)
                bot.WORKFLOW.write_text(json.dumps(workflow), encoding="utf-8")
                photo = self.prompt()
                photos.append(photo)
                name = f"{expected}_00001_.png"
                self.assertTrue(any(Path(path).name == name for path in self.tree()))
                self.assertEqual(self.name_of(photo), f"@{name}")
                self.assertEqual(self.press(photo, "original"), [])
                self.assertEqual(self.files[-1][0], f"{expected}_00001_ (33).png")

        topic = next(self.output.rglob("TeleChant_00001_.png")).parent
        legacy = topic / "legacy~abc_00001_.png"
        self.save(legacy)
        group = self.groups[GROUP]
        self.assertEqual(
            group.image_file(first, f"@{legacy.name}", strict=True), legacy
        )
        self.assertEqual(
            bot.output_file(legacy.relative_to(self.output).as_posix()), legacy
        )

        duplicate = self.output.with_name("other")
        shutil.copytree(self.output, duplicate)
        self.select_output(duplicate)
        self.marker.write_bytes(b"k7f\n")
        for photo in photos:
            self.assertEqual(
                self.press(photo, "original"), [group.tr("image_other_location")]
            )

    def test_unmarked_same_name_is_refused_after_restart_and_switching_back_works(self):
        first = self.prompt()
        old = self.output
        new = old.with_name("another output")
        shutil.copytree(
            old, new, ignore=shutil.ignore_patterns(output_folders.LOCATION_FILE)
        )
        self.select_output(new)
        group = self.groups[GROUP]
        with patch.object(output_folders, "pending_codes", {}):
            for action in ("original", "again", "hires", "tune"):
                self.assertEqual(
                    self.press(first, action), [group.tr("image_other_location")]
                )
            self.assertFalse(self.marker.exists())
            path = self.tree()[0]
            graph = {"20": node("LoadImage", image=f"{path} [output]")}
            with self.assertRaisesRegex(bot.ComfyError, "image_other_location"):
                bot.place_images(graph, str(Path(path).parent))
            self.save(new / "reference.png")
            graph["20"]["inputs"]["image"] = "reference.png [output]"
            bot.place_images(graph, str(Path(path).parent))
            self.assertEqual(graph["20"]["inputs"]["image"], "reference.png [output]")
            with self.assertRaisesRegex(bot.ComfyError, "image_other_location"):
                group.image_file(first, "reference.png", strict=True)
            fresh = self.prompt()
        self.assertRegex(self.name_of(fresh), r"@TeleChant~~[a-z0-9]{3}_00001_\.png")
        self.assertEqual(self.press(fresh, "again"), [])
        self.assertEqual(
            self.name_of(self.photos[-1]), self.name_of(fresh).replace("00001", "00002")
        )
        self.assertEqual(self.press(fresh, "original"), [])
        self.assertEqual(self.files[-1][0], "TeleChant_00001_ (33).png")
        tagged = next(new.rglob(self.name_of(fresh).removeprefix("@")))
        self.select_output(old)
        self.save(old / tagged.relative_to(new))
        self.assertEqual(self.press(first, "original"), [])
        downloads = len(self.files)
        self.assertEqual(
            self.press(fresh, "original"), [group.tr("image_other_location")]
        )
        self.assertEqual(len(self.files), downloads)
        self.select_output(new)
        self.assertEqual(self.press(fresh, "original"), [])

    def test_copy_move_fresh_data_and_marker_removal(self):
        photo = self.prompt()
        copy = self.output.with_name("copy")
        shutil.copytree(self.output, copy)
        self.select_output(copy)
        self.assertEqual(self.press(photo, "original"), [])
        moved = copy.with_name("different user")
        copy.rename(moved)
        self.select_output(moved)
        self.marker.write_bytes(b"\xef\xbb\xbf\r\nEdited note\r\n")
        fresh_data = bot.DATA.with_name("fresh data")
        fresh_data.mkdir()
        with patch.object(bot, "DATA", fresh_data):
            self.assertEqual(self.press(photo, "original"), [])
            self.assertFalse(self.location_record.exists())
            self.prompt()
            self.assertTrue(self.location_record.exists())
        self.marker.unlink()
        self.assertEqual(
            self.press(photo, "original"),
            [self.groups[GROUP].tr("image_other_location")],
        )

    def test_move_prior_to_first_render_and_mismatching_render_write_nothing(self):
        relative_guess = self.output.with_name("wrong guess")
        relative_guess.mkdir()
        with patch.object(bot, "OUTPUT", relative_guess):
            photo = self.prompt()
            self.assertNotIn("original:", str(photo["reply_markup"]))
        self.assertEqual(list(relative_guess.iterdir()), [])
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.location_record.exists())
        moved = self.output.with_name("moved before first matching render")
        self.output.rename(moved)
        self.select_output(moved)
        self.assertEqual(self.name_of(self.prompt()), "@TeleChant_00002_.png")
        self.assertTrue(self.marker.exists())
        self.assertTrue(self.location_record.exists())
        self.select_output(moved.with_name("missing drive"))
        self.assertEqual(
            self.press(self.photos[-1], "original"),
            [self.groups[GROUP].tr("image_missing")],
        )
        self.assertFalse(self.output.exists())

    def test_bad_identity_and_write_failures(self):
        real_open = Path.open
        denied = self.marker

        @contextmanager
        def fail_after_partial_write(file, path):
            with file:

                def partial(content):
                    file.write(content[:2])
                    raise OSError(errno.ENOSPC, "disk full", path)

                yield Mock(write=partial)

        def fail_write(path, mode="r", *args, **kwargs):
            file = real_open(path, mode, *args, **kwargs)
            if path == denied and mode == "xb":
                return fail_after_partial_write(file, path)
            return file

        with (
            patch.object(Path, "open", fail_write),
            self.assertLogs(level="WARNING") as logs,
        ):
            self.assertEqual(self.name_of(self.prompt()), "@TeleChant_00001_.png")
        self.assertNotIn(str(self.marker), "".join(logs.output))
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.location_record.exists())

        denied = self.location_record
        with (
            patch.object(Path, "open", fail_write),
            self.assertLogs(level="WARNING"),
        ):
            first = self.prompt()
            self.assertEqual(self.name_of(first), "@TeleChant_00002_.png")
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.location_record.exists())
        self.prompt()
        self.assertTrue(self.location_record.exists())
        for damaged in (b"garbled", b"BAD\n", b"\n" + b"x" * 1024):
            self.marker.write_bytes(damaged)
            with self.assertLogs(level="WARNING"):
                self.assertNotIn("original:", str(self.prompt()["reply_markup"]))
                self.assertEqual(
                    self.press(first, "original"),
                    [self.groups[GROUP].tr("image_location_unknown")],
                )
            self.assertEqual(self.marker.read_bytes(), damaged)

        self.select_output(self.output.with_name("new"))
        self.output.mkdir()
        denied = self.marker
        with (
            patch.object(Path, "open", fail_write),
            self.assertLogs(level="WARNING"),
        ):
            self.assertNotIn("original:", str(self.prompt()["reply_markup"]))
        self.assertFalse(self.marker.exists())
        self.assertRegex(self.name_of(self.prompt()), r"~~[a-z0-9]{3}_")
        self.assertEqual(list(self.marker.parent.glob(".telechant-*")), [])

    def test_pending_codes_are_per_folder_and_other_bot_can_win_publication(self):
        self.prompt()
        b, c = (self.output.with_name(name) for name in ("b", "c"))
        b.mkdir()
        c.mkdir()
        self.select_output(b)
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: bot.output_location(), range(2)))
        self.assertEqual(codes[0], codes[1])
        self.select_output(c)
        self.assertNotEqual(bot.output_location(), codes[0])
        self.select_output(b)
        create = output_folders.create
        winner = "k7f" if codes[0] != "k7f" else "z42"

        def publish_first(path, content):
            if path == self.marker:
                create(path, f"{winner}\n".encode())
            return create(path, content)

        with patch.object(output_folders, "create", publish_first):
            self.assertNotIn("original:", str(self.prompt()["reply_markup"]))
        self.assertEqual(bot.output_location(), winner)
        self.assertIn(f"~~{winner}_", self.name_of(self.prompt()))

        # Even a byte-for-byte match is insufficient if OUTPUT switched after saving.
        shutil.copytree(
            b,
            c,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(output_folders.LOCATION_FILE),
        )
        (c / "TeleChant" / output_folders.LOCATION_FILE).write_text(f"{codes[0]}\n")
        fetch = self.fetch_render_image

        def fetch_and_switch(image, progress):
            content = fetch(image, progress)
            path = Path(image["subfolder"]) / image["filename"]
            shutil.copyfile(b / path, c / path)
            bot.OUTPUT = c
            return content

        with patch.object(bot, "fetch_render_image", fetch_and_switch):
            self.assertNotIn("original:", str(self.prompt()["reply_markup"]))
        self.assertEqual(
            (c / "TeleChant" / output_folders.LOCATION_FILE).read_text(),
            f"{codes[0]}\n",
        )

    def test_reserved_suffix_and_windows_prefix_count_toward_button_limit(self):
        self.prompt()
        self.select_output(self.output.with_name("other"))
        self.output.mkdir()
        code = bot.output_location()
        workflow = json.loads(bot.WORKFLOW.read_text(encoding="utf-8"))
        save = bot.find_node(workflow, "SaveImage")
        for prefix, expected, buttons in (
            (r"folder\print~~a1b~~k7f", f"folder/print~~{code}", True),
            ("n" * 38, "n" * 38 + f"~~{code}", True),
            ("n" * 39, "n" * 39 + f"~~{code}", False),
        ):
            with self.subTest(prefix=prefix):
                bot.set_widget(save, "filename_prefix", prefix)
                bot.WORKFLOW.write_text(json.dumps(workflow), encoding="utf-8")
                photo = self.prompt()
                self.assertTrue(
                    any(p.endswith(f"/{expected}_00001_.png") for p in self.tree())
                )
                data = [
                    b["callback_data"]
                    for row in photo["reply_markup"]["inline_keyboard"]
                    for b in row
                ]
                self.assertEqual(
                    any(value.startswith("original:") for value in data), buttons
                )
                self.assertTrue(all(len(value.encode()) <= 64 for value in data))

    def test_source_images_are_found_after_a_rename(self):
        self.prompt()
        (name,) = self.tree()
        topic = (self.output / name).parent
        topic.rename(topic.with_name("Renamed (33)"))
        graph = json.loads(json.dumps(GRAPH))
        graph["20"] = {
            "class_type": "LoadImage",
            "inputs": {"image": f"{name} [output]"},
        }
        self.assertIsNotNone(bot.output_file(name))
        bot.place_images(graph, "TeleChant/A (1)/B (2)")
        renamed = name.replace("貓咪 (33)", "Renamed (33)")
        self.assertEqual(graph["20"]["inputs"]["image"], f"{renamed} [output]")


def node(kind, **inputs):
    return {"class_type": kind, "inputs": inputs}


GRAPH = {
    "4": node("CheckpointLoaderSimple", ckpt_name="a.safetensors"),
    "5": node("CLIPTextEncode", text="cat", clip=["4", 1]),
    "7": node("CLIPTextEncode", text="bad", clip=["4", 1]),
    "6": node(
        "KSampler",
        model=["4", 0],
        positive=["5", 0],
        negative=["7", 0],
        latent_image=["10", 0],
        sampler_name="euler",
        scheduler="normal",
        denoise=1,
        steps=20,
        cfg=5,
        seed=7,
    ),
    "8": node("VAEDecode", samples=["6", 0], vae=["4", 2]),
    "10": node("EmptyLatentImage", width=64, height=64, batch_size=1),
    "11": node("ImageScale", image=["8", 0], width=64, height=64),
    "12": node("SaveImage", images=["11", 0], filename_prefix="TeleChant"),
}


if __name__ == "__main__":
    unittest.main()
