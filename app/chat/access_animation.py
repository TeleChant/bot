"""Render and send the character clips used in the private access menu."""

import logging
import threading
from concurrent.futures import CancelledError, Future
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from http.client import HTTPException
from io import BytesIO
from time import monotonic
from urllib.error import HTTPError

from app.chat.group_join import PICK_GROUP, RECHECK_GROUP
from app.host.host_screen import current_actor, read_selection
from app.host.playback import HEIGHT, PICTURE, WIDTH, Actions
from app.messaging.private_menu import clear_buttons
from app.messaging.telegram_api import (
    button,
    delivery_uncertain,
    request,
    telegram_error,
    upload,
)
from app.messaging.topic_sessions import positive_id
from app.paths import ASSETS
from app.translations import translate

PEOPLE = ASSETS / "host" / "people"
LIMIT = 10
HOLD = 2
RETRY = 5
TRIES = 5
MENU_ERRORS = (OSError, HTTPException, KeyError, TypeError, ValueError)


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
    stage: str | None = None


@dataclass
class AccessUpload:
    view: AccessView
    key: tuple[str, str]
    file_id: str | None
    future: Future


@dataclass
class AccessScene:
    view: AccessView | None = None
    upload: AccessUpload | None = None
    language: str | None = None
    deadline: float | None = None
    return_at: float | None = None
    warned: bool = False
    restart_after_restore: bool | None = None
    retry_at: float = 0
    failures: int = 0
    notice: str | None = None
    revision: int = 0


class AccessAnimation:
    def __init__(self, api, menu, data, confirmation, show_groups):
        self.api = api
        self.menu = menu
        self.data = data
        self.confirmation = confirmation
        self.show_groups = show_groups
        self.scenes = {}
        self.files = {}
        self.homes = {}

    def poll_timeout(self):
        return (
            1
            if any(
                self._active(user_id, message_id, scene)
                and (scene.upload is not None or scene.failures < TRIES)
                for (user_id, message_id), scene in self.scenes.items()
            )
            else 25
        )

    def _revision(self, user_id):
        return self.menu.revisions.get(user_id, 0)

    def _active(self, user_id, message_id, scene):
        return (
            self.menu.current.get(user_id) == message_id
            and self._revision(user_id) == scene.revision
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
        if query:
            action = query.get("data", "")
            if action.startswith(RECHECK_GROUP) or (
                action == PICK_GROUP and message["message_id"] == message_id
            ):
                self.leave(user_id)
        elif "chat_shared" in message or (
            message.get("text") or ""
        ).lstrip().startswith("/"):
            self.leave(user_id)
        previous = self.scenes.get((user_id, message_id))
        view = previous.view if previous else None
        try:
            # The menu stays current meanwhile, so that no older one is accepted.
            yield
        finally:
            if self.menu.current.get(user_id) == message_id:
                scene = self.scenes.get((user_id, message_id))
                if (
                    scene
                    and self._active(user_id, message_id, scene)
                    and scene.language is not None
                    and (
                        scene.return_at == 0
                        or (scene is previous and scene.view is view)
                    )
                ):
                    scene.return_at = 0
                    self._tick(user_id, message_id, scene)

    def question(self, user_id, message_id, action, text, markup, next_stage, language):
        view = AccessView(action, text, markup, next_stage)
        try:
            self.menu.show(
                user_id,
                text,
                markup,
                message_id=message_id,
                replace_old=True,
                question=True,
            )
        except MENU_ERRORS as error:
            scene = self.scenes.setdefault((user_id, message_id), AccessScene(view))
            self.homes[user_id] = message_id, language
            scene.view = view
            scene.revision = self._revision(user_id)
            scene.language = scene.deadline = scene.return_at = None
            scene.restart_after_restore = True
            self._retry(scene, error)
            return
        message_id = self.menu.current[user_id]
        self.confirmation[user_id] = message_id, next_stage
        scene = self.scenes.setdefault((user_id, message_id), AccessScene(view))
        self.homes[user_id] = message_id, language
        scene.view = view
        scene.revision = self._revision(user_id)
        scene.language = scene.deadline = scene.return_at = None
        scene.restart_after_restore = None
        scene.retry_at = scene.failures = 0
        self._start(user_id, message_id, scene)

    def leave(self, user_id):
        self.confirmation.pop(user_id, None)
        home = self.homes.pop(user_id, None)
        if home is None:
            return
        message_id, language = home
        if self.menu.current.get(user_id) == message_id:
            self._schedule_return(user_id, message_id, language)

    def _schedule_return(self, user_id, message_id, language):
        scene = self.scenes.setdefault((user_id, message_id), AccessScene())
        if scene.return_at != 0:
            scene.language, scene.return_at = language, 0
            scene.revision = self._revision(user_id)
            scene.restart_after_restore = None
            scene.retry_at = scene.failures = 0
        return scene

    def return_to_groups(self, user_id, message_id, language, notice):
        scene = self._schedule_return(user_id, message_id, language)
        scene.notice = notice  # Also none, when a new answer worked after an error.
        self._tick(user_id, message_id, scene)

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
        scene.revision = self._revision(user_id)
        scene.language = language
        scene.deadline = monotonic() + 6
        scene.return_at = None
        scene.warned = False
        scene.restart_after_restore = None
        scene.retry_at = scene.failures = 0
        self._start(user_id, message_id, scene)
        return True

    def _start(self, user_id, message_id, scene):
        if scene.upload is not None:
            return
        scene.upload = self.start_clip(user_id, message_id, scene.view)
        if scene.upload is not None:
            self.menu.media_edits[user_id] = message_id

    def start_clip(self, user_id, message_id, view):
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
        return AccessUpload(view, key, file_id, future)

    def finish_clip(self, upload):
        success, saved_id, completed = upload.future.result()
        if saved_id:
            self.files[upload.key] = saved_id
        elif upload.file_id and self.files.get(upload.key) == upload.file_id:
            del self.files[upload.key]
        return success, completed

    def tick(self):
        for (user_id, message_id), scene in list(self.scenes.items()):
            self._tick(user_id, message_id, scene)

    def _retry(self, scene, error):
        delay = RETRY
        if isinstance(error, HTTPError):
            with error:
                if error.code == 429:
                    delay = telegram_error(error)[1]
        scene.retry_at = monotonic() + delay
        scene.failures += 1
        logging.warning(
            "Could not update the group access menu", extra={"notice": False}
        )

    def _tick(self, user_id, message_id, scene):
        active = self._active(user_id, message_id, scene)
        if scene.upload is not None and scene.upload.future.done():
            self._finish(user_id, message_id, scene, active)
        now = monotonic()
        if active and now >= scene.retry_at:
            try:
                if scene.failures >= TRIES:
                    if scene.language is not None and scene.upload is None:
                        self._leave_back_button(user_id, message_id, scene.language)
                        scene.language = None
                elif scene.restart_after_restore is not None and scene.upload is None:
                    self._restore(user_id, message_id, scene)
                elif scene.language is not None:
                    self._return_to_groups(user_id, message_id, scene, now)
            except MENU_ERRORS as error:
                self._retry(scene, error)
        if scene.upload is None and (
            not self._active(user_id, message_id, scene)
            or (scene.failures >= TRIES and scene.language is None)
            or (scene.language is None and scene.restart_after_restore is None)
        ):
            self.scenes.pop((user_id, message_id), None)

    def _return_to_groups(self, user_id, message_id, scene, now):
        if scene.return_at is not None:
            if now < scene.return_at:
                return
        elif now >= scene.deadline:
            if not scene.warned:
                warn_access_animation()
                scene.warned = True
        elif scene.upload is not None:
            return
        self.show_groups(
            user_id, scene.language, message_id=message_id, notice=scene.notice
        )

    def _leave_back_button(self, user_id, message_id, language):
        try:
            self.menu.request(
                self.api,
                "editMessageReplyMarkup",
                {
                    "chat_id": user_id,
                    "message_id": message_id,
                    "reply_markup": {
                        "inline_keyboard": [
                            [button(translate(language, "back"), "force:groups")]
                        ]
                    },
                },
            )
        except HTTPError as error:
            if error.code != 400:
                raise
            with error:
                description, _ = telegram_error(error)
            if "message is not modified" not in description:
                raise

    def _finish(self, user_id, message_id, scene, active):
        upload = scene.upload
        sent = upload.view
        success, completed = self.finish_clip(upload)
        scene.upload = None
        if not success and not scene.warned:
            warn_access_animation()
            scene.warned = scene.language is not None and sent is scene.view
        if active and success:
            self.menu.note_media(user_id, message_id)

        if not active or scene.return_at == 0 or scene.failures >= TRIES:
            if success is not None and self.menu.media_edits.get(user_id) == message_id:
                del self.menu.media_edits[user_id]
            return
        view = scene.view
        if active and success is None:
            # An edit with no response can still arrive at Telegram after the timeout.
            if scene.language is None:
                if sent is not view:
                    self._sync_question(user_id, message_id, view)
                scene.restart_after_restore = sent is not view
            return
        if self.menu.media_edits.get(user_id) == message_id:
            del self.menu.media_edits[user_id]
        if sent is not view:
            if scene.deadline is not None and monotonic() >= scene.deadline:
                return
            # Telegram can apply the upload after the immediate text or caption edit.
            if (
                success
                and not self._sync_question(user_id, message_id, view)
                and scene.language is None
            ):
                scene.restart_after_restore = True
            if scene.restart_after_restore is None:
                self._start(user_id, message_id, scene)
        elif scene.language is not None:
            if success and completed < scene.deadline:
                scene.return_at = completed + HOLD
        elif not success and self.menu.media.get(user_id) == message_id:
            scene.restart_after_restore = False

    def _sync_question(self, user_id, message_id, view):
        if not self.menu.edit_question(user_id, message_id, view.caption, view.markup):
            return False
        if view.stage is not None:
            self.confirmation[user_id] = message_id, view.stage
        return True

    def _restore(self, user_id, message_id, scene):
        view = scene.view
        if (
            scene.failures
            and scene.restart_after_restore
            and message_id
            in (self.menu.media_edits.get(user_id), self.menu.media.get(user_id))
        ):
            self._sync_question(user_id, message_id, view)
        self.menu.show(
            user_id, view.caption, view.markup, message_id=message_id, replace_old=True
        )
        current = self.menu.current[user_id]
        self.confirmation[user_id] = current, view.stage
        restart = scene.restart_after_restore
        scene.restart_after_restore = None
        if current != message_id and user_id in self.homes:
            self.homes[user_id] = current, self.homes[user_id][1]
        if restart:
            if current != message_id:
                scene = self.scenes[user_id, current] = AccessScene(view)
            scene.revision = self._revision(user_id)
            self._start(user_id, current, scene)
