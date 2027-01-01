"""Private restart records for Telegram generation and delivery."""

import json
import logging
import math
import os
import re
import stat
import time
from copy import deepcopy
from functools import partial
from io import BytesIO
from pathlib import Path
from threading import Lock, RLock
from urllib.error import HTTPError
from uuid import uuid4

from PIL import Image

from app.chat.delivery import PreparedImage, PreparedReply
from app.chat.progress import Progress
from app.comfy import state
from app.comfy.api import ComfyError
from app.messaging.telegram_api import telegram_error
from app.storage.files import write_json
from app.storage.output_folders import (
    ROOT,
    behind_link,
    find_image,
    is_link,
    safe_path,
    split_output,
)
from app.workflow.canvas import graph_nodes
from app.workflow.workflow_defaults import get_widget, set_widget

MAX_AGE = 24 * 60 * 60
SAVE_ATTEMPT_DELAYS = (0, 0.02, 0.04, 0.08)
WINDOWS_LOCK_ERRORS = (32, 33)  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
WINDOWS_ACCESS_DENIED = 5
WINDOWS_PROBE_OPENED = 0
WINDOWS = os.name == "nt"
NAME = re.compile(r"[0-9]{20}-[0-9a-f]{32}\.json")
IMAGE_FIELDS = (
    "path",
    "output_ref",
    "digest",
    "buttons",
    "notice",
    "message_id",
    "uncertain_attempts",
    "telegram_photo",
)
RESULT_FIELDS = (
    "total",
    "unavailable",
    "can_upscale",
    "text",
    "message_id",
    "uncertain_attempts",
    "next_image",
)


def windows_delete_probe(path):
    """Return zero for an opened handle, a WinError, or None if unavailable."""
    from ctypes import WinDLL, get_last_error, wintypes

    kernel = WinDLL("kernel32", use_last_error=True)
    drive_type = kernel.GetDriveTypeW
    drive_type.argtypes = [wintypes.LPCWSTR]
    drive_type.restype = wintypes.UINT
    if drive_type(path.anchor) not in (2, 3, 5, 6):  # Local drive types only.
        return None

    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL

    handle = create(
        str(path),
        0x10000,  # DELETE access to check whether existing handles share it.
        0x7,  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        None,
        3,  # OPEN_EXISTING
        0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
        None,
    )
    if handle == wintypes.HANDLE(-1).value:  # INVALID_HANDLE_VALUE
        return get_last_error() or None
    close(handle)
    return WINDOWS_PROBE_OPENED


def windows_replace_denial_probe(error, path):
    if not (
        WINDOWS
        and getattr(error, "winerror", None) == WINDOWS_ACCESS_DENIED
        and error.filename2 == str(path)
        and NAME.fullmatch(path.name)
    ):
        return None
    path = path.absolute()
    try:
        if behind_link(path.parent):
            return None
        info = path.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        if (
            not stat.S_ISREG(info.st_mode)
            or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return None
        if attributes & stat.FILE_ATTRIBUTE_READONLY:
            return WINDOWS_ACCESS_DENIED
        return windows_delete_probe(path)
    except OSError:
        return None


def remove(path):
    try:
        if not is_link(path.parent):
            path.unlink(missing_ok=True)
            return True
    except OSError:
        logging.warning("Could not remove a saved job")
    return False


def numbered_path(name):
    if place := split_output(name):
        group, topic, rest = place
        return f"{ROOT}/({group})/({topic})/{rest}"
    return name


def saved_workflow(workflow):
    """Keep output references by number, without group and topic names."""
    workflow = deepcopy(workflow)
    if "nodes" in workflow:
        for node in workflow["nodes"]:
            if node["type"] == "SaveImage":
                prefix = get_widget(node, "filename_prefix")
                if isinstance(prefix, str):
                    set_widget(node, "filename_prefix", numbered_path(prefix))
    else:
        for key in graph_nodes(workflow, "SaveImage"):
            inputs = workflow[key]["inputs"]
            if isinstance(prefix := inputs.get("filename_prefix"), str):
                inputs["filename_prefix"] = numbered_path(prefix)
        for key in graph_nodes(workflow, "LoadImage"):
            inputs = workflow[key]["inputs"]
            if isinstance(name := inputs.get("image"), str) and name.endswith(
                " [output]"
            ):
                inputs["image"] = (
                    numbered_path(name.removesuffix(" [output]")) + " [output]"
                )
    return workflow


def saved_image(image):
    fields = {key: getattr(image, key) for key in IMAGE_FIELDS}
    if image.path is not None:
        path = Path(image.path)
        if path.is_absolute():
            fields["path"] = (
                numbered_path(path.relative_to(state.OUTPUT).as_posix())
                if path.is_relative_to(state.OUTPUT)
                else None
            )
    return fields


class SavedJob:
    # Set when the Bot leaves at once. What fails because of it is not a result.
    # A signal can come at any time, so this is not an Event, which has a lock.
    leaving = False

    def __init__(self, path, data, *, persisted=True, store=None):
        self.path, self.data = path, data
        self.store = store
        self.persisted_stage = data["stage"] if persisted else None
        self.lock = RLock()
        self.done = False
        self.counted_interruption = False
        self.unsaved_changes = False

    def save(self, *, receipt=False, **changes):
        """Save a job, allowing a confirmed delivery one attempt during forced exit."""
        with self.lock:
            if self.done or (SavedJob.leaving and not receipt):
                return
            self.data.update(changes)
            self.unsaved_changes = True
            try:
                folder = self.path.parent
                folder.mkdir(mode=0o700, exist_ok=True)
                for delay in SAVE_ATTEMPT_DELAYS:
                    if delay:
                        if SavedJob.leaving:
                            return
                        time.sleep(delay)
                    if is_link(folder):
                        raise OSError
                    if SavedJob.leaving and (delay or not receipt):
                        return
                    try:
                        write_json(self.path, self.data)
                    except OSError as error:
                        if SavedJob.leaving and receipt:
                            return
                        winerror = getattr(error, "winerror", None)
                        if winerror in WINDOWS_LOCK_ERRORS:
                            continue
                        probe = windows_replace_denial_probe(error, self.path)
                        if probe == WINDOWS_PROBE_OPENED:
                            # The reader may have closed after the failed replace.
                            logging.warning("Could not replace a saved job for restart")
                            return
                        if probe not in WINDOWS_LOCK_ERRORS:
                            raise
                    else:
                        self.persisted_stage = self.data["stage"]
                        self.unsaved_changes = False
                        return
            except (OSError, TypeError, ValueError):
                if SavedJob.leaving and receipt:
                    return
                logging.warning("Could not save a job for restart")
                if self.persisted_stage is None:
                    self.done = True
            else:
                logging.warning(
                    "Could not save a job for restart while its file was locked"
                )

    def remove(self):
        if SavedJob.leaving:
            return
        with self.lock:
            self.done = True
            if remove(self.path):
                self.persisted_stage = None

    def confirmed_delivery(self):
        if self.data["stage"] != "rendered":
            return False
        result = self.result()
        if result.text is not None:
            return result.message_id is not None
        return (
            not result.unavailable
            and result.total > 0
            and result.sent_count == result.total
        )

    def complete(self):
        if self.store is None:
            self.remove()
        else:
            self.store.complete(self)

    def cover(self, message_id, covered):
        """Keep the choice for a sent photo, because its edit can still wait."""
        with self.lock:
            self.save(covers=self.data["covers"] | {str(message_id): covered})

    def begin_attempt(self, stage="running", **changes):
        with self.lock:
            interruptions = self.data["interruptions"] + 1
            self.save(
                stage=stage,
                interruptions=interruptions,
                **changes,
            )
            if self.data["interruptions"] == interruptions:
                self.counted_interruption = not self.done

    def checkpoint_submission(self, workflow):
        with self.lock:
            before = self.data.copy()
            changes = (
                dict(argument=saved_workflow(workflow), fixed_models=True)
                if self.data["kind"] == "image"
                else {}
            )
            self.begin_attempt(**changes)
            if self.persisted_stage == "queued":
                # A later save (such as a cover change) must leave this job queued.
                self.data.update(before)
                self.counted_interruption = False
                return False
            return not self.leaving

    def undo_interruption(self):
        """Best effort during a forced terminal exit."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            # A failed save leaves pending changes in memory. Preserve the last
            # committed record if forced exit arrives before another save.
            if (
                self.done
                or self.unsaved_changes
                or not self.counted_interruption
                or not self.data["interruptions"]
                or is_link(self.path.parent)
            ):
                return
            data = self.data | {"interruptions": self.data["interruptions"] - 1}
            write_json(self.path, data)
            self.data = data
            self.counted_interruption = False
        except (OSError, TypeError, ValueError):
            pass
        finally:
            self.lock.release()

    def rendered(self, result, *, receipt=False):
        with self.lock:
            self.save(
                receipt=receipt,
                stage="rendered",
                interruptions=0,
                prompt_id=(
                    self.data["prompt_id"]
                    if result.unavailable
                    or any(
                        image.path is None
                        and image.message_id is None
                        and image.uncertain_attempts < 2
                        for image in result.images
                    )
                    else None
                ),
                result={
                    **{key: getattr(result, key) for key in RESULT_FIELDS},
                    "images": [saved_image(image) for image in result.images],
                },
            )

    def result(self):
        data = self.data["result"]
        if data is None:
            return None
        images = [
            PreparedImage(
                **(
                    {key: image[key] for key in IMAGE_FIELDS}
                    | {
                        "output_ref": (
                            tuple(image["output_ref"])
                            if image["output_ref"] is not None
                            else None
                        )
                    }
                )
            )
            for image in data["images"]
        ]
        return PreparedReply(images=images, **{key: data[key] for key in RESULT_FIELDS})


class SavedJobs:
    def __init__(self, folder):
        self.folder = folder
        self.order = time.time_ns()
        self.update_id = None
        self.lock = Lock()
        self.acknowledged_offset = 0
        self.awaiting_ack = {}

    def complete(self, record):
        # Keep the last checkpoint while Telegram can still replay the update.
        # A failed rendered write leaves the running checkpoint as recovery evidence.
        with self.lock, record.lock:
            if record.done or SavedJob.leaving:
                return
            update_id = record.data["update_id"]
            if (
                update_id is not None
                and update_id >= self.acknowledged_offset
                and time.time() - record.data["queued_at"] < MAX_AGE
                and (
                    record.persisted_stage == "rendered"
                    or record.persisted_stage == "running"
                    and record.data["stage"] == "rendered"
                )
            ):
                record.done = True
                self.awaiting_ack[record.path] = record
            else:
                record.remove()

    def acknowledge(self, offset):
        if not offset:
            return
        with self.lock:
            self.acknowledged_offset = max(self.acknowledged_offset, offset)
            for path, record in list(self.awaiting_ack.items()):
                if record.data["update_id"] < offset:
                    record.remove()
                    del self.awaiting_ack[path]

    def expire_completed(self):
        with self.lock:
            now = time.time()
            for path, record in list(self.awaiting_ack.items()):
                if now - record.data["queued_at"] >= MAX_AGE:
                    record.remove()
                    del self.awaiting_ack[path]

    def count(self):
        try:
            if not is_link(self.folder):
                return sum(1 for _ in self.folder.glob("*.json"))
        except OSError:
            pass
        return 0

    def create(
        self, reply, kind, argument, options, progress, forced, *, display_prompt=None
    ):
        self.order = max(self.order + 1, time.time_ns())
        record = SavedJob(
            self.folder / f"{self.order:020d}-{uuid4().hex}.json",
            dict(
                version=1,
                update_id=self.update_id,
                kind=kind,
                reply=reply,
                argument=saved_workflow(argument) if kind == "image" else argument,
                options=options,
                forced=forced,
                progress_id=progress.message_id,
                owner=progress.owner,
                spoiler=None if progress.cover is None else progress.cover.covered,
                covers={},
                stage="queued",
                prompt_id=None,
                result=None,
                queued_at=time.time(),
                interruptions=0,
                fixed_models=False,
            ),
            persisted=False,
            store=self,
        )
        if kind == "image" and display_prompt:
            record.data["display_prompt"] = display_prompt
        record.save()
        return record

    def read(self):
        try:
            if is_link(self.folder):
                return
        except OSError:
            logging.warning("Could not read saved jobs")
            return
        for path in self.folder.glob(".telechant-*"):
            remove(path)
        for path in sorted(self.folder.glob("*.json")):
            try:
                if not NAME.fullmatch(path.name) or not stat.S_ISREG(
                    path.lstat().st_mode
                ):
                    raise ValueError
                record = SavedJob(
                    path, json.loads(path.read_text(encoding="utf-8")), store=self
                )
                validate(record)
            except (
                OSError,
                KeyError,
                IndexError,
                TypeError,
                ValueError,
                AttributeError,
                RecursionError,
                OverflowError,
            ):
                logging.warning("Could not read a saved job")
                remove(path)
            else:
                self.order = max(self.order, int(path.name.split("-", 1)[0]))
                yield record


def integer(value, *, optional=False, minimum=None):
    return (optional and value is None) or (
        type(value) is int and (minimum is None or value >= minimum)
    )


def validate(record):
    data = record.data
    reply, argument, options = data["reply"], data["argument"], data["options"]
    kind, stage = data["kind"], data["stage"]
    if not (
        type(data["version"]) is int
        and data["version"] == 1
        and integer(data["update_id"], optional=True)
        and kind in ("image", "tags")
        and stage in ("queued", "running", "rendered")
        and integer(reply["chat_id"])
        and reply["chat_id"] < 0
        and integer(reply.get("message_thread_id"), optional=True, minimum=1)
        and integer(reply["reply_parameters"]["message_id"], minimum=1)
        and integer(data["progress_id"], optional=True, minimum=1)
        and integer(data["owner"], optional=True)
        and (data["spoiler"] is None or type(data["spoiler"]) is bool)
        and isinstance(data["covers"], dict)
        and all(
            key.isdecimal() and type(value) is bool
            for key, value in data["covers"].items()
        )
        and (data["prompt_id"] is None or isinstance(data["prompt_id"], str))
        and type(data["queued_at"]) in (int, float)
        and math.isfinite(data["queued_at"])
        and integer(data["interruptions"], minimum=0)
        and type(data["fixed_models"]) is bool
        and isinstance(data["forced"], list)
        and all(isinstance(item, str) for item in data["forced"])
        and isinstance(options, dict)
        and set(options) <= {"detail", "can_upscale"}
        and all(type(value) is bool for value in options.values())
        and (
            isinstance(argument, dict)
            if kind == "image"
            else isinstance(argument, list)
            and len(argument) == 2
            and isinstance(argument[0], str)
            and type(argument[1]) in (int, float)
            and 0.05 <= argument[1] <= 1
        )
    ):
        raise ValueError
    result = record.result()
    if result is None:
        if stage == "rendered":
            raise ValueError
        return
    if not (
        integer(result.total, minimum=0)
        and integer(result.unavailable, minimum=0)
        and type(result.can_upscale) is bool
        and (isinstance(result.text, str) if kind == "tags" else result.text is None)
        and integer(result.message_id, optional=True, minimum=1)
        and integer(result.next_image, minimum=0)
        and result.next_image <= len(result.images) <= result.total
        and result.uncertain_attempts in (0, 1, 2)
    ):
        raise ValueError
    for image in result.images:
        if not (
            integer(image.message_id, optional=True, minimum=1)
            and image.uncertain_attempts in (0, 1, 2)
            and (image.telegram_photo is None or valid_photo(image.telegram_photo))
            and type(image.buttons) is bool
            and image.notice
            in (None, "image_buttons_unavailable", "image_location_unknown")
            and (image.path is None or isinstance(image.path, str))
            and (
                image.path is None
                and image.digest is None
                or isinstance(image.digest, str)
                and re.fullmatch(r"[0-9a-f]{64}", image.digest)
            )
            and (
                image.output_ref is None
                or len(image.output_ref) == 3
                and isinstance(image.output_ref[0], str)
                and all(integer(item, minimum=0) for item in image.output_ref[1:])
            )
        ):
            raise ValueError


def valid_photo(photo):
    return (
        type(photo["has_media_spoiler"]) is bool
        and isinstance(photo["photo"][-1]["file_id"], str)
        and isinstance(photo["reply_markup"]["inline_keyboard"], list)
    )


def reusable(result):
    if result is None or result.unavailable or len(result.images) != result.total:
        return False
    for image in result.images:
        if image.message_id is not None or image.uncertain_attempts == 2:
            continue
        if image.path is None or image.digest is None:
            return False
        try:
            place = split_output(image.path)
            path = (
                find_image(state.OUTPUT, *place)
                if place
                else safe_path(state.OUTPUT, image.path)
            )
            if path is None or not path.is_file():
                return False
            image.path = str(path)
            check_image(image)
        except (
            ComfyError,
            OSError,
            SyntaxError,
            ValueError,
            Image.DecompressionBombError,
        ):
            return False
    return True


def check_image(image):
    with Image.open(BytesIO(image.read())) as picture:
        picture.load()


def preserve_receipts(result, previous):
    if previous is None:
        return
    for index, old in enumerate(previous.images):
        if old.message_id is None and not old.uncertain_attempts:
            continue
        for position, image in enumerate(result.images):
            if (image.output_ref or position) == (old.output_ref or index):
                image.message_id = old.message_id
                image.uncertain_attempts = old.uncertain_attempts
                image.telegram_photo = old.telegram_photo
                break
        else:
            if old.message_id is not None or old.uncertain_attempts == 2:
                result.images.append(
                    PreparedImage(
                        None,
                        old.output_ref,
                        message_id=old.message_id,
                        uncertain_attempts=old.uncertain_attempts,
                        telegram_photo=old.telegram_photo,
                    )
                )
    result.total = max(result.total, len(result.images))


def restore_job(saved, group, request, bot_id, membership, fallback):
    """Register a saved job before the first batch of Telegram updates."""
    data = saved.data
    reply = data["reply"]
    chat_id = reply["chat_id"]
    progress_id = data["progress_id"]
    tr = group.tr if group is not None else fallback
    message = dict(reply)
    message["reply_parameters"] = {
        **reply["reply_parameters"],
        "allow_sending_without_reply": True,
    }

    def reject(reason):
        explained = False
        if progress_id is not None:
            try:
                request(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": progress_id,
                        "text": tr(reason),
                        "reply_markup": {"inline_keyboard": []},
                    },
                )
            except HTTPError as error:
                if error.code not in (400, 403, 404):
                    raise
                with error:
                    description, _ = telegram_error(error)
                explained = "not modified" in description
            else:
                explained = True
        if not explained and reason not in ("saved_job_group", "saved_job_topic"):
            try:
                request(
                    "sendMessage",
                    {**message, "text": tr(reason), "disable_notification": True},
                )
            except HTTPError as error:
                if error.code not in (400, 403, 404):
                    raise
                error.close()
        saved.remove()

    if group is None:
        return reject("saved_job_group")
    if any(
        progress.saved is not None and progress.saved.path == saved.path
        for _, progress in group.running.values()
    ):
        return
    if time.time() - data["queued_at"] >= MAX_AGE:
        return reject("saved_job_expired")
    if data["interruptions"] >= 2:
        return reject("saved_job_interrupted")
    if chat_id not in membership:
        try:
            member = request("getChatMember", {"chat_id": chat_id, "user_id": bot_id})
        except HTTPError as error:
            if error.code not in (400, 403, 404):
                raise
            error.close()
            membership[chat_id] = False
        else:
            membership[chat_id] = member["status"] not in ("left", "kicked") and (
                member["status"] != "restricted" or member.get("is_member") is True
            )
    if not membership[chat_id]:
        return reject("saved_job_group")

    argument = data["argument"]
    if data["kind"] == "image":
        try:
            job = group.prepare_render(argument, forced=data["forced"])
        except ComfyError as error:
            return reject(str(error))
        job = partial(job, **data["options"])
    else:
        job = group.describe_and_reply
    progress = Progress(
        group.api,
        reply,
        tr("received"),
        tr,
        spoiler=data["spoiler"],
        owner=data["owner"],
        restored=saved,
    )

    if progress_id is not None:
        try:
            edited = request(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": progress_id,
                    "reply_markup": progress.keyboard(),
                },
            )
            progress.verify_display_route(edited)
        except HTTPError as error:
            if error.code not in (400, 403, 404, 429):
                raise
            with error:
                if error.code != 429:
                    description, _ = telegram_error(error)
                    if "not modified" not in description:
                        progress.message_id = None

    if progress.message_id is None:
        try:
            sent = request(
                "sendMessage",
                {
                    **message,
                    "text": tr("received"),
                    "disable_notification": True,
                    "reply_markup": progress.keyboard(),
                },
            )
        except HTTPError as error:
            if error.code not in (400, 403, 404):
                raise
            with error:
                description, _ = telegram_error(error)
            if error.code in (403, 404) or "chat not found" in description:
                return reject("saved_job_group")
            if "thread" in description or "topic" in description:
                return reject("saved_job_topic")
            # The group can forbid messages independently of a topic's existence.
            return reject("telegram_failed")
        progress.message_id = sent["message_id"]
        progress.verify_display_route(sent)
        saved.save(progress_id=progress.message_id)
    result = saved.result()
    if result is not None and progress.cover is not None:
        for image in result.images:
            if image.message_id is not None and image.telegram_photo is not None:
                message = {
                    **image.telegram_photo,
                    "chat": {"id": chat_id},
                    "message_id": image.message_id,
                    "message_thread_id": reply.get("message_thread_id"),
                }
                group.covers.restore_photo(
                    group,
                    message,
                    progress.cover,
                    message["has_media_spoiler"],
                    data["covers"].get(str(image.message_id)),
                )
    group.submit_job(reply, job, argument, progress, restored=True)
    if progress_id is not None and progress_id != progress.message_id:
        group.running[progress_id] = group.running[progress.message_id]
