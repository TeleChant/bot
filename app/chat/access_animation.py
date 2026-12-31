"""Render and send the character clips used in the private access menu."""

import logging
import threading
from concurrent.futures import CancelledError, Future
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from time import monotonic
from urllib.error import HTTPError

from app.host.host_screen import current_actor, read_selection
from app.host.playback import HEIGHT, PICTURE, WIDTH, Actions
from app.messaging.private_menu import clear_buttons
from app.messaging.telegram_api import delivery_uncertain, request, upload
from app.messaging.topic_sessions import positive_id
from app.paths import ASSETS

PEOPLE = ASSETS / "host" / "people"
LIMIT = 10
HOLD = 2


@lru_cache(maxsize=4)
def gif(character, action):
    from PIL import GifImagePlugin, Image

    actions = Actions.load(PEOPLE / f"{character}.xz")
    if actions is None:
        raise ValueError("Missing character clip")
    segment = actions.states[action]["loop"]
    palette = bytes(
        component
        for color in ((24, 26, 32), *actions.colors[1:])
        for component in color
    ).ljust(768, b"\0")
    pictures = segment.rows[0]
    frame_ms = round(segment.interval * 1000)
    output = BytesIO()
    for index, picture in enumerate(pictures):
        offset = picture * PICTURE
        frame = Image.frombytes(
            "P", (WIDTH, HEIGHT), actions.pixels[offset : offset + PICTURE]
        )
        frame.putpalette(palette)
        frame = frame.crop((0, 0, 50, HEIGHT)).resize(
            (500, 400), Image.Resampling.NEAREST
        )
        duration = frame_ms
        if index == 0:
            header, _ = GifImagePlugin.getheader(
                frame, info={"loop": 0, "optimize": False}
            )
            output.writelines(header)
        if index == len(pictures) - 1 and action in ("ask_no", "ask_yes"):
            duration += HOLD * 1000
        # Write each frame so Pillow cannot merge repeated pictures.
        output.writelines(GifImagePlugin.getdata(frame, duration=duration))
    output.write(b";")
    return output.getvalue()


def edit(api, fields, key, file_id):
    try:
        if file_id is None:
            data = gif(*key)
            response = upload(
                api,
                "editMessageMedia",
                fields,
                "clip",
                "character.gif",
                data,
                retry=False,
                limit=LIMIT,
                background=True,
            )
        else:
            response = request(
                api,
                "editMessageMedia",
                fields,
                timeout=LIMIT,
                background=True,
            )
        message = response["result"]
        saved = next(
            (
                item["file_id"]
                for kind in ("animation", "document")
                if (item := message.get(kind)) and item.get("file_id")
            ),
            file_id,
        )
        return True, saved
    except CancelledError:
        return False, None
    except Exception as error:
        if isinstance(error, HTTPError):
            error.close()
        return (
            None
            if delivery_uncertain(error) or isinstance(error, TimeoutError)
            else False
        ), None


EMPTY_MARKUP = {"inline_keyboard": []}


def warn_access_animation():
    logging.warning("Could not add the group access animation", extra={"notice": False})


@dataclass(frozen=True)
class AccessView:
    action: str
    caption: str
    markup: dict


@dataclass
class AccessUpload:
    view: AccessView
    key: tuple[str, str]
    file_id: str | None
    future: Future


@dataclass
class AccessScene:
    view: AccessView
    upload: AccessUpload | None = None
    language: str | None = None
    deadline: float | None = None
    return_at: float | None = None
    warned: bool = False


class AccessAnimation:
    def __init__(self, api, menu, data, confirmation, show_groups):
        self.api = api
        self.menu = menu
        self.data = data
        self.confirmation = confirmation
        self.show_groups = show_groups
        self.scenes = {}
        self.files = {}

    def poll_timeout(self):
        return (
            1
            if any(
                self.menu.current.get(user_id) == message_id
                for user_id, message_id in self.scenes
            )
            else 25
        )

    @contextmanager
    def observe(self, update):
        query = update.get("callback_query")
        message = (query.get("message") if query else update.get("message")) or {}
        sender = (query or message).get("from") or {}
        chat = message.get("chat") or {}
        user_id = sender.get("id")
        if (
            chat.get("type") != "private"
            or not positive_id(user_id)
            or chat.get("id") != user_id
            or sender.get("is_bot")
            or message.get("sender_chat")
            or message.get("message_thread_id") is not None
        ):
            yield
            return
        if query and (message.get("animation") or message.get("document")):
            self.menu.note_media(user_id, message["message_id"])
        message_id = self.menu.current.get(user_id)
        scene = self.scenes.get((user_id, message_id))
        if scene is None or scene.language is None:
            yield
            return
        self.menu.remove(user_id, message_id)
        try:
            yield
        finally:
            if self.menu.current.get(user_id) in (None, message_id):
                self.show_groups(user_id, scene.language)

    def question(self, user_id, message_id, action, text, markup, next_stage):
        self.menu.show(
            user_id,
            text,
            markup,
            message_id=message_id,
            replace_old=True,
            question=True,
        )
        message_id = self.menu.current[user_id]
        self.confirmation[user_id] = message_id, next_stage
        view = AccessView(action, text, markup)
        scene = self.scenes.setdefault((user_id, message_id), AccessScene(view))
        scene.view = view
        self._start(user_id, message_id, scene)

    def result(self, user_id, message_id, action, caption, language):
        scene = self.scenes.get((user_id, message_id))
        if scene and scene.upload:
            future = scene.upload.future
            if future.done() and future.result()[0]:
                self.menu.note_media(user_id, message_id)
        if self.menu.media.get(user_id) != message_id:
            return False
        clear_buttons(
            self.api, self.menu.request, {"chat_id": user_id, "message_id": message_id}
        )
        view = AccessView(action, caption, EMPTY_MARKUP)
        if scene is None:
            scene = self.scenes[user_id, message_id] = AccessScene(view)
        scene.view = view
        scene.language = language
        scene.deadline = monotonic() + 6
        self._start(user_id, message_id, scene)
        return True

    def _start(self, user_id, message_id, scene):
        if scene.upload is not None:
            return
        view = scene.view
        try:
            character = read_selection(self.data) or current_actor(self.data).character
        except (OSError, ValueError, TypeError, KeyError):
            warn_access_animation()
            return
        key = character.id, view.action
        file_id = self.files.get(key)
        fields = {
            "chat_id": user_id,
            "message_id": message_id,
            "media": {
                "type": "animation",
                "media": file_id or "attach://clip",
                "caption": view.caption,
            },
            "reply_markup": view.markup,
        }
        future = Future()

        def send():
            success, saved_id = edit(self.api, fields, key, file_id)
            future.set_result((success, saved_id, monotonic()))

        worker = threading.Thread(target=send, name="access-animation", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            warn_access_animation()
            return
        scene.upload = AccessUpload(view, key, file_id, future)
        self.menu.media_edits[user_id] = message_id

    def tick(self):
        for (user_id, message_id), scene in list(self.scenes.items()):
            active = self.menu.current.get(user_id) == message_id
            if scene.upload is not None and scene.upload.future.done():
                self._finish(user_id, message_id, scene, active)
            if active and scene.language is not None:
                now = monotonic()
                waiting = (
                    now < scene.return_at
                    if scene.return_at is not None
                    else scene.upload is not None and now < scene.deadline
                )
                if not waiting:
                    if (
                        scene.return_at is None
                        and now >= scene.deadline
                        and not scene.warned
                    ):
                        warn_access_animation()
                        scene.warned = True
                    self.show_groups(user_id, scene.language, message_id=message_id)
            if scene.upload is None and (
                scene.return_at is None or self.menu.current.get(user_id) != message_id
            ):
                del self.scenes[user_id, message_id]

    def _finish(self, user_id, message_id, scene, active):
        upload = scene.upload
        sent, key, file_id = upload.view, upload.key, upload.file_id
        success, saved_id, completed = upload.future.result()
        scene.upload = None
        if not success and not scene.warned:
            warn_access_animation()
            scene.warned = scene.language is not None and sent is scene.view
        if saved_id:
            self.files[key] = saved_id
        elif file_id and self.files.get(key) == file_id:
            del self.files[key]
        if active and success:
            self.menu.note_media(user_id, message_id)

        view = scene.view
        if active and success is None:
            # An edit with no response can still arrive at Telegram after the timeout.
            if scene.language is None:
                current = self._restore(user_id, message_id, view)
                if sent is not view:
                    replacement = self.scenes[user_id, current] = AccessScene(view)
                    self._start(user_id, current, replacement)
            return
        superseded = (
            active
            and sent is not view
            and (scene.deadline is None or monotonic() < scene.deadline)
        )
        # Telegram can apply the upload after the immediate text or caption edit.
        if superseded and success:
            self.menu.edit_question(user_id, message_id, view.caption, view.markup)
        if self.menu.media_edits.get(user_id) == message_id:
            del self.menu.media_edits[user_id]
        if superseded:
            self._start(user_id, message_id, scene)
        elif active and sent is view:
            if scene.language is not None:
                if success and completed < scene.deadline:
                    scene.return_at = completed + HOLD
            elif not success and self.menu.media.get(user_id) == message_id:
                self._restore(user_id, message_id, view)

    def _restore(self, user_id, message_id, view):
        self.menu.show(
            user_id, view.caption, view.markup, message_id=message_id, replace_old=True
        )
        current = self.menu.current[user_id]
        stage = self.confirmation.get(user_id)
        if stage is not None and stage[0] == message_id:
            self.confirmation[user_id] = current, stage[1]
        return current
