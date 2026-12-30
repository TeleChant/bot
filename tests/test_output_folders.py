import json
import re
import shutil
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch


from PIL import Image, PngImagePlugin

from tests.fake_telegram import FakeTransport
import bot
import output_folders
import workflow_defaults
import telegram_api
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


class OutputFolderTest(unittest.TestCase):
    """Runs real jobs with a fake ComfyUI that numbers files like the real one."""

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

    @staticmethod
    def name_of(photo):
        return next(
            entry["callback_data"].partition(":")[2]
            for row in photo["reply_markup"]["inline_keyboard"]
            for entry in row
            if entry["callback_data"].startswith("original:")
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

    def example_text(self):
        return (self.example / "text-to-image-hires.json").read_text(encoding="utf-8")

    def select_output(self, path):
        self.output = bot.OUTPUT = path

    @property
    def marker(self):
        return self.output / "TeleChant" / output_folders.LOCATION_FILE

    @property
    def location_record(self):
        return bot.DATA / output_folders.LOCATION_RECORD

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
