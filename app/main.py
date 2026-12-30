import argparse
import html
import json
import logging
import os
import platform
import random
import re
import signal
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from http.client import HTTPException
from math import ceil
from pathlib import Path
from queue import Empty, SimpleQueue
from urllib.error import HTTPError
from uuid import uuid4
from zlib import crc32

from app.chat.covers import KEEP_SECONDS, CoverUpdates, cover_owner
from app.chat.group_join import GroupJoin, join_link, start_reply
from app.chat.photos import send_original, send_photo
from app.chat.progress import Progress
from app.comfy import state
from app.comfy.api import ComfyError, request_json, tagger_loaded
from app.comfy.comfy_launch import (
    DEFAULT_PORT,
    PROFILE_LABELS,
    LaunchError,
    configured_port,
    host_profiles,
    load_profile,
    save_profile,
)
from app.comfy.folders import apply_setup_config, comfy_configured, use_comfy_folders
from app.comfy.idle import IdleTimer
from app.comfy.images import add_hires, output_file, place_images
from app.comfy.jobs import (
    Cancelled,
    fetch_render_image,
    matching_render_path,
    render,
    render_image_name,
    submitter_id,
)
from app.comfy.models import (
    checkpoints,
    host_upscaler,
    load_workflow,
    online_upscalers,
    restore_hires_upscalers,
    selected_upscaler,
    upscaler_id,
    use_current_upscalers,
)
from app.comfy.process import (
    active_process_record,
    comfy_queue,
    ensure_comfy,
    own_comfy,
    restart_blocker,
    restart_comfy,
    start_comfy,
    stop_comfy,
)
from app.comfy.tagger import (
    describe,
    get_threshold,
    tag_image,
    tag_workflow_configured,
    tagger_readiness,
    verify_tagger,
)
from app.host.live import say
from app.messaging.limits import COPY_TEXT_LIMIT, TELEGRAM_TEXT_LIMIT
from app.messaging.private_menu import PrivateMenu, update_menu
from app.messaging.telegram_api import (
    button,
    copy_button,
    download,
    force_reply,
    reply_target,
    rows,
    target,
    telegram_error,
    telegram_transport,
    upload,
)
from app.messaging.telegram_api import request as telegram_request
from app.messaging.topic_sessions import (
    TopicSession,
    TopicSessions,
    forum_message_link,
    positive_id,
)
from app.setup.first_start import first_start, runtime_lock, setup_language
from app.setup.owner import OwnerRegistration
from app.setup.owner_language import CALLBACK as OWNER_LANGUAGE_CALLBACK
from app.setup.owner_language import language_row, picker
from app.setup.startup_checks import next_steps, setup_stage, startup_issues
from app.setup.telegram_setup import TelegramSetup
from app.setup.token_screen import check_token_permissions, interactive_terminal
from app.storage.data_files import DataFolderError, prepare_data
from app.storage.output_folders import (
    IMAGE_CODE,
    LOCATION_RECORD,
    group_number,
    topic_folder,
    topic_number,
    write_location,
)
from app.translations import DEFAULT_LANGUAGE, LANGUAGES, translate, user_language
from app.workflow.canvas import (
    HIRES_RESIZE,
    HIRES_SAMPLER,
    HIRES_SWITCH,
    PROMPT_COMMENT,
    TUNE_RESULT,
    graph_nodes,
    hires_node,
    load_graph_with_base,
    prompt_node,
)
from app.workflow.content_filter import ContentFilter, normalize_term, parse_terms
from app.workflow.prompts import (
    apply_group_prompts,
    build_workflow,
    positive_prompts,
    reroll,
    settle_bot_prompts,
    tidy_prompt,
)
from app.workflow.settings import (
    GENERATION_WIDGETS,
    NUMBERS,
    fill_settings,
    get_scale,
    set_size,
    workflow_size,
)
from app.workflow.tune_graph import FIELDS as TUNE_FIELDS
from app.workflow.tune_graph import (
    MissingSelectedImage,
    Source,
    inspect_output,
    parse_input,
)
from app.workflow.upscale import (
    dynamic_upscaler,
    hires_size,
    hires_steps,
    sync_hires,
    upscale_names,
)
from app.workflow.workflow_defaults import (
    UPSCALER_PLACEHOLDER,
    find_node,
    get_widget,
    set_widget,
)

SETTINGS, STATUS, NEGATIVE, TAGGER = "settings", "bot status", "negative", "wd tagger"

TOPIC_FIELDS = {
    "ckpt_name": "model",
    "sampler_name": "sampler",
    "cfg": "CFG",
    "steps": "Steps",
    "resolution": "size",
    "scale": "scale",
    "batch_size": "batch_size",
    "direct": "direct",
    "negative": "topic_negative",
    "upscale_model": "upscale_model",
    "spoiler": "spoiler",
}
TOPIC_CONTROLS = {
    "model": "ckpt_name",
    "sampler": "sampler_name",
    "size": "resolution",
    "scale": "scale",
    "direct": "direct",
    "clear": "negative",
    "chat_mode": "chat_mode",
    "um": "upscale_model",
    "spoiler": "spoiler",
}
SAMPLERS = [
    "euler",
    "euler_ancestral",
    "dpmpp_2m",
    "dpmpp_2m_sde",
    "dpmpp_sde",
    "dpmpp_3m_sde",
    "dpmpp_2s_ancestral",
    "dpm_2_ancestral",
    "heun",
    "ddim",
    "uni_pc",
    "lcm",
]
PAGE_SIZE = 12
SIZES = {
    "portrait": ["832x1216", "768x1152", "768x1344", "1024x1536"],
    "square": ["1024x1024"],
    "landscape": ["1216x832", "1152x768", "1344x768", "1536x1024"],
}
THRESHOLDS = ["0.15", "0.25", "0.35", "0.45", "0.55", "0.7"]
SCALES = ["1", "1.5", "2", "3", "4"]

COMMAND_RETRY_DELAYS = (1, 3, 10)
TOPIC_PANEL_DELETE_WINDOW = 48 * 60 * 60
# Leave room for the heading and card number.
FILTER_CARD_LIMIT = TELEGRAM_TEXT_LIMIT - 96
TUNE_PROMPT_FIELDS = ("positive", "negative")
TUNE_OPTION_FIELDS = ("ckpt_name", "sampler_name")
TUNE_PAGED_FIELDS = (*TUNE_PROMPT_FIELDS, *TUNE_OPTION_FIELDS)
TUNE_SOURCE_PROMPTS = ("source:positive", "source:negative")


def all_samplers():
    """常用的排前面，其餘照 ComfyUI 的順序；ComfyUI 沒開時只有常用的。"""
    try:
        info = request_json(
            f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/object_info/KSampler",
            timeout=5,
        )
        names = info["KSampler"]["input"]["required"]["sampler_name"][0]
    except (OSError, KeyError, ValueError):
        return SAMPLERS, False
    return [n for n in SAMPLERS if n in names] + [
        n for n in names if n not in SAMPLERS
    ], True


def sampler_view(tr, current, page):
    names, complete = all_samplers()
    if current not in names:
        names = [current, *names]
    if page is None:  # 剛打開時停在目前選的那一頁
        page = names.index(current) // PAGE_SIZE
    pages = -(-len(names) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    shown = names[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    text = (
        tr("sampler_page", page=page + 1, pages=pages)
        + "\n"
        + tr("current", value=current)
    )
    if not complete:
        text += "\n" + tr("sampler_offline")
    turn = []
    if page > 0:
        turn.append(button(tr("previous"), f"menu:sampler:{page - 1}"))
    if page < pages - 1:
        turn.append(button(tr("next"), f"menu:sampler:{page + 1}"))
    keyboard = rows([button(n, f"sampler:{n}", n == current) for n in shown], 2)
    return text, [*keyboard, turn] if turn else keyboard


def settings_view(tr, workflow, page="main"):
    page, _, number = page.partition(":")
    sampler = find_node(workflow, "KSampler")
    current = get_widget(sampler, "sampler_name")
    latent = find_node(workflow, "EmptyLatentImage")
    width, height = get_widget(latent, "width"), get_widget(latent, "height")
    scale = get_scale(workflow)
    model = get_widget(find_node(workflow, "CheckpointLoaderSimple"), "ckpt_name")
    back = [button(tr("back"), "menu:main")]
    if page == "sampler":
        text, keyboard = sampler_view(tr, current, int(number) if number else None)
    elif page == "model":
        text = tr("pick_model")
        keyboard = [
            [button(Path(n).stem, f"model:{key}", n == model)]
            for key, n in checkpoints().items()
        ]
    elif page == "size":
        text = tr("pick_size")
        keyboard = []
        for label, sizes in SIZES.items():
            keyboard += rows(
                [
                    button(
                        f"{tr(label)} {size.replace('x', '×')}",
                        f"size:{size}",
                        size == f"{width}x{height}",
                    )
                    for size in sizes
                ],
                2,
            )
    elif page == "scale":
        text = tr("pick_scale")
        keyboard = [
            [
                button(
                    f"{n}× → {round(width * float(n))}×{round(height * float(n))}",
                    f"scale:{n}",
                    float(n) == scale,
                )
            ]
            for n in SCALES
        ]
    else:
        text = tr("settings")
        switch = hires_node(workflow, HIRES_SWITCH)
        direct = switch and get_widget(switch, "switch")
        return text, [
            [button(f"{tr('model')}: {Path(model).stem}", "menu:model")],
            [
                button(f"CFG：{get_widget(sampler, 'cfg'):g}", "ask:CFG"),
                button(f"Steps：{get_widget(sampler, 'steps')}", "ask:Steps"),
            ],
            [button(f"{tr('sampler')}: {current}", "menu:sampler")],
            [button(f"{tr('size')}: {width}×{height}", "menu:size")],
            [
                button(
                    f"{tr('batch_size')}: {get_widget(latent, 'batch_size')}",
                    "ask:batch_size",
                )
            ],
            [
                button(
                    f"{tr('scale')}: {scale:g}× → {round(width * scale)}×{round(height * scale)}",
                    "menu:scale",
                )
            ],
            *(
                [
                    [
                        button(
                            f"{tr('direct')}: {tr('on' if direct else 'off')}",
                            f"direct:{'off' if direct else 'on'}",
                        )
                    ]
                ]
                if switch
                else []
            ),
            [button(f"🌐 {tr('language')}", "menu:language")],
        ]
    return text, [*keyboard, back]


def group_rooms_file(chat_id):
    return state.ROOMS_FILE.with_name(f"rooms.{chat_id}.json")


def queue_commands(updates, language=DEFAULT_LANGUAGE, chat_id=None):
    scope = {"type": "all_group_chats"}
    if chat_id is not None:
        scope = {"type": "chat", "chat_id": chat_id}
    updates.put(
        (
            "setMyCommands",
            {
                "scope": scope,
                "commands": [
                    {
                        "command": command,
                        "description": translate(language, f"{command}_command"),
                    }
                    for command in (
                        "start",
                        "topic_settings",
                        "help",
                    )
                ],
            },
        )
    )


def run_command_updates(api, updates, stopping):
    pending = {}
    while not stopping.is_set():
        next_scope = min(pending, key=lambda scope: pending[scope][0], default=None)
        timeout = None
        if next_scope is not None:
            timeout = max(0, pending[next_scope][0] - time.monotonic())
        try:
            update = updates.get(timeout=timeout)
        except Empty:
            scope = next_scope
            _, attempt, update = pending.pop(scope)
            if update is None:
                continue
        else:
            if update is None:
                return
            target_scope = update[1].get("scope", {})
            scope = target_scope.get("type", "default"), target_scope.get("chat_id")
            if scope in pending:
                deadline, attempt, _ = pending[scope]
                pending[scope] = deadline, attempt, update
                continue
            attempt = 0

        if stopping.is_set():
            return
        method, fields = update
        retry_after = 0
        try:
            telegram_request(api, method, fields, timeout=5)
        except HTTPError as error:
            with error:
                failure = f"HTTP {error.code}"
                retryable = error.code in (408, 429) or 500 <= error.code < 600
                if error.code == 429:
                    try:
                        retry_after = max(
                            1, int(json.load(error)["parameters"]["retry_after"])
                        )
                    except (
                        HTTPException,
                        KeyError,
                        OSError,
                        OverflowError,
                        TypeError,
                        ValueError,
                    ):
                        retry_after = 5
        except (HTTPException, OSError, ValueError) as error:
            failure = type(error).__name__
            retryable = isinstance(
                error, (HTTPException, OSError, json.JSONDecodeError)
            )
        else:
            continue

        if retryable and attempt < len(COMMAND_RETRY_DELAYS):
            delay = max(retry_after, COMMAND_RETRY_DELAYS[attempt])
            pending[scope] = time.monotonic() + delay, attempt + 1, update
            logging.warning(
                "Telegram %s for scope %s failed (%s). Retrying in %s seconds.",
                method,
                scope,
                failure,
                delay,
            )
        else:
            logging.warning(
                "Telegram %s for scope %s failed (%s)", method, scope, failure
            )
            if retry_after:
                # 重試已用完，仍須等 Telegram 的限流期限後才能發送新設定。
                pending[scope] = time.monotonic() + retry_after, 0, None


@dataclass
class TuneDraft:
    route: TopicSession
    image_name: str
    source: Source | None
    values: dict
    batch: bool
    revision: int = 0
    issued_revision: int = 0
    page: str = "main"
    option_page: int = 0
    template: dict | None = None
    prompt_id: int | None = None
    field: str | None = None
    source_hidden: bool = False


@dataclass(frozen=True)
class FilterInput:
    owner: int
    destination: int | None
    panel: int
    revision: int


@dataclass(frozen=True)
class FilterProbe:
    owner: int
    panel: int
    revision: int
    future: Future[None]


@dataclass
class TopicInput:
    source: int
    owner: int
    field: str
    version: str
    panel: int
    destination: int
    saved: bool = False
    updating: bool = False


def split_text(text, limit):
    """Split at line breaks, counting UTF-16 units as Telegram does."""
    parts = []
    while text:
        end = used = 0
        for char in text:
            used += 2 if char > "\uffff" else 1
            if used > limit:
                break
            end += 1
        if end < len(text) and (line := text.rfind("\n", 0, end + 1)) > 0:
            parts.append(text[:line])
            text = text[line + 1 :]
        else:
            parts.append(text[:end])
            text = text[end:]
    return parts


class TunePanels:
    """Owns per-user drafts and rate-limited panel requests on the polling thread."""

    option_page_size = 8
    prompt_page_size = 1800

    def __init__(self, group):
        self.group = group
        self.drafts = {}
        self.pending_edits = {}
        self.opening_triggers = set()
        self.requests = deque()
        self.not_before = 0
        self.draining = False

    def tr(self, key, **values):
        return self.group.tr(key, **values)

    def request(
        self,
        method,
        fields,
        *,
        valid=None,
        success=None,
        failure=None,
        retry_gateway=False,
    ):
        self.requests.append(
            (method, fields, valid, success, failure, retry_gateway, 0)
        )
        self.pump()

    def pump(self):
        if self.draining:
            return
        self.draining = True
        try:
            while self.requests and time.monotonic() >= self.not_before:
                method, fields, valid, success, failure, retry_gateway, attempt = (
                    self.requests.popleft()
                )
                if valid is not None and not valid():
                    if failure is not None:
                        failure()
                    continue
                try:
                    result = telegram_request(
                        self.group.api,
                        method,
                        fields() if callable(fields) else fields,
                        timeout=5,
                    )["result"]
                except HTTPError as error:
                    with error:
                        if method == "editMessageText" and error.code == 400:
                            description, _ = telegram_error(error)
                            if description.startswith(
                                "bad request: message is not modified"
                            ):
                                if success is not None:
                                    success(True)
                                continue
                        limited = error.code == 429
                        if limited:
                            _, delay = telegram_error(error)
                            self.not_before = time.monotonic() + delay
                        if (limited and attempt < 3) or (
                            retry_gateway
                            and attempt == 0
                            and error.code in (502, 503, 504)
                        ):
                            self.requests.appendleft(
                                (
                                    method,
                                    fields,
                                    valid,
                                    success,
                                    failure,
                                    retry_gateway,
                                    attempt + 1,
                                )
                            )
                            continue
                        logging.warning(
                            "Telegram tune %s failed (HTTP %s)", method, error.code
                        )
                except (
                    HTTPException,
                    OSError,
                    KeyError,
                    TypeError,
                    ValueError,
                ) as error:
                    logging.warning(
                        "Telegram tune %s failed (%s)", method, type(error).__name__
                    )
                else:
                    if success is not None:
                        success(result)
                    continue
                if failure is not None:
                    failure()
        finally:
            self.draining = False

    def poll_timeout(self):
        if self.requests:
            return max(0, ceil(self.not_before - time.monotonic()))
        return 25

    def prune(self):
        self.drafts = {
            token: draft
            for token, draft in self.drafts.items()
            if self.group.topic_sessions.usable(draft.route)
        }
        self.pending_edits = {
            token: draft
            for token, draft in self.pending_edits.items()
            if token in self.drafts
        }

    def current(self, token, revision):
        draft = self.drafts.get(token)
        return (
            draft is not None
            and self.group.topic_sessions.usable(draft.route)
            and draft.revision == revision
            and self.group.is_generation_topic(draft.route.source)
        )

    def send(self, reply, key):
        self.request("sendMessage", {**reply, "text": self.tr(key)})

    def answer(self, query, key=None):
        fields = {"callback_query_id": query["id"]}
        if key:
            fields["text"] = self.tr(key)
        self.request("answerCallbackQuery", fields)

    def reply(self, draft):
        return {
            "chat_id": self.group.chat_id,
            "message_thread_id": draft.route.source,
            "reply_parameters": {"message_id": draft.route.source_image},
        }

    def own_message(self, message):
        sender = message.get("from") or {}
        return (
            self.group.bot_id is not None
            and sender.get("id") == self.group.bot_id
            and not message.get("sender_chat")
            and not message.get("forward_origin")
        )

    @staticmethod
    def toolbar(message):
        data = [
            entry.get("callback_data", "")
            for row in message.get("reply_markup", {}).get("inline_keyboard", [])
            for entry in row
        ]
        paths = [
            value.removeprefix("original:")
            for value in data
            if value.startswith("original:")
        ]
        output_ref = None
        for value in data:
            match = re.fullmatch(r"tune:([0-9]+):([0-9]+):([0-9]+)", value)
            if match:
                node, index, count = match.groups()
                output_ref = node, int(index), int(count)
                break
        return (paths[0] if len(paths) == 1 else None), output_ref

    @staticmethod
    def selected_exists(image):
        if image is None:
            return True
        return (
            isinstance(image, str)
            and image.endswith(" [output]")
            and output_file(image.removesuffix(" [output]"), workflow_source=True)
            is not None
        )

    def open(self, source, user, reply, request_key):
        self.prune()
        thread = reply.get("message_thread_id")
        owner = user.get("id")
        if (
            type(owner) is not int
            or owner <= 0
            or user.get("is_bot")
            or not self.group.is_generation_topic(thread)
            or not self.own_message(source)
            or not source.get("photo")
            or target(source)
            != {"chat_id": self.group.chat_id, "message_thread_id": thread}
        ):
            self.send(reply, "tune_source")
            return
        trigger = ":".join(map(str, request_key))
        registry = self.group.topic_sessions
        image_id = source["message_id"]
        if trigger in self.opening_triggers or any(
            route.trigger == trigger for route in registry.sessions.values()
        ):
            return
        if not forum_message_link(self.group.chat_id, thread, image_id):
            self.send(reply, "tune_source")
            return
        name, output_ref = self.toolbar(source)
        try:
            path = self.group.image_file(source, name, strict=True) if name else None
        except ComfyError as error:
            self.send(reply, str(error))
            return
        if path is None:
            self.send(reply, "image_missing")
            return
        name = path.relative_to(state.OUTPUT).as_posix()

        try:
            graph, base, _ = load_graph_with_base(path)
            plan = inspect_output(graph, base, output_ref, self.selected_exists)
        except MissingSelectedImage:
            self.send(reply, "tune_selected_missing")
            return
        except (
            OSError,
            KeyError,
            StopIteration,
            IndexError,
            TypeError,
            ValueError,
            AttributeError,
            RecursionError,
        ):
            plan = None

        token = uuid4().hex[:16]
        self.opening_triggers.add(trigger)
        draft = None

        def fields(route):
            nonlocal draft
            values = (
                plan.values.copy() if plan is not None else dict.fromkeys(TUNE_FIELDS)
            )
            draft = TuneDraft(
                route,
                name,
                plan,
                values,
                plan is not None and plan.batch,
                source_hidden=source.get("has_media_spoiler") is True,
            )
            return self.view(token, draft)

        opening = registry.opening(
            thread,
            owner,
            self.group.bot_id,
            fields,
            source_image=image_id,
            trigger=trigger,
        )

        def valid():
            return (
                self.group.is_generation_topic(thread) and output_file(name) is not None
            )

        def failed():
            opening.close()
            self.opening_triggers.discard(trigger)
            if self.group.is_generation_topic(thread):
                self.send(reply, "tune_session_unavailable")

        def advance(result=None):
            try:
                method, fields = opening.send(result)
            except StopIteration as complete:
                if complete.value is None:
                    failed()
                    return
                self.opening_triggers.discard(trigger)
                self.drafts[token] = draft
                registry.opened(complete.value)
            except (HTTPException, OSError, KeyError, TypeError, ValueError) as error:
                logging.warning(
                    "Could not open temporary tune Topic (%s)", type(error).__name__
                )
                failed()
            else:
                self.request(
                    method,
                    {"chat_id": self.group.chat_id, **fields},
                    valid=valid,
                    success=advance,
                    failure=failed,
                )

        advance()

    def label(self, field):
        return self.tr("tune_" + field)

    def display(self, field, value):
        if value is None:
            return self.tr("tune_unknown")
        if value == "":
            return self.tr("none")
        if field == "seed" and value == "random":
            return self.tr("tune_random")
        if field == "size":
            return " × ".join(map(str, value))
        return str(value)

    def parameter_text(self, values):
        lines = []
        for field in TUNE_FIELDS:
            value = self.display(field, values.get(field))
            preview = value[:100] + ("…" if len(value) > 100 else "")
            lines.append(f"{self.label(field)}: {preview}")
        return "\n".join(lines)

    def view(self, token, draft):
        def action(label, operation):
            return button(label, f"u:{token}:{draft.revision:x}:{operation}")

        source_values = draft.source.values if draft.source is not None else {}
        source_link = {
            "text": self.tr("tune_origin_link"),
            "url": forum_message_link(
                self.group.chat_id, draft.route.source, draft.route.source_image
            ),
        }
        if draft.page == "seed":
            keyboard = [
                [
                    action(self.tr("tune_random"), "random"),
                    action(self.tr("tune_type"), "ask:seed"),
                ]
            ]
            if draft.source is not None and draft.source.values["seed"] is not None:
                keyboard.append([action(self.tr("tune_keep"), "keep")])
            text = self.label("seed")
        elif draft.page == "source":
            text = (
                self.tr("tune_origin_values")
                + "\n\n"
                + self.parameter_text(source_values)
            )
            keyboard = [[source_link]]
            for field in TUNE_PROMPT_FIELDS:
                if source_values.get(field):
                    keyboard.append([action(self.label(field), f"menu:source:{field}")])
            if draft.batch:
                text += "\n\n" + self.tr("tune_batch")
            if draft.source is not None and draft.source.hires:
                text += "\n\n" + self.tr("tune_hires_stage")
        elif draft.page in (*TUNE_PAGED_FIELDS, *TUNE_SOURCE_PROMPTS):
            field = draft.page.removeprefix("source:")
            text = self.label(field)
            if field in TUNE_PROMPT_FIELDS:
                original = draft.page in TUNE_SOURCE_PROMPTS
                values = source_values if original else draft.values
                value = self.display(field, values.get(field))
                size = self.prompt_page_size
                start = draft.option_page * size
                pages = ceil(len(value) / size)
                if pages > 1:
                    text += f" ({draft.option_page + 1}/{pages})"
                text += "\n\n" + value[start : start + size]
                keyboard = (
                    [] if original else [[action(self.tr("tune_edit"), f"ask:{field}")]]
                )
            else:
                options = self.options(draft.page)
                size = self.option_page_size
                start = draft.option_page * size
                pages = ceil(len(options) / size)
                entries = list(options.items())[start : start + size]
                keyboard = [
                    [action(value[:60], f"pick:{key}")] for key, value in entries
                ]
            navigation = []
            if draft.option_page:
                navigation.append(action("‹", f"page:{draft.option_page - 1}"))
            if draft.option_page + 1 < pages:
                navigation.append(action("›", f"page:{draft.option_page + 1}"))
            if navigation:
                keyboard.append(navigation)
        else:
            text = self.tr("tune_title") + "\n\n" + self.parameter_text(draft.values)
            entries = []
            for field in TUNE_FIELDS:
                operation = (
                    f"menu:{field}"
                    if field in (*TUNE_PAGED_FIELDS, "seed")
                    else f"ask:{field}"
                )
                entries.append(action(self.label(field), operation))
            if draft.batch:
                text += "\n\n" + self.tr("tune_batch")
            if draft.source is not None and draft.source.hires:
                text += "\n\n" + self.tr("tune_hires_stage")
            if draft.source is None and draft.template is None:
                text += "\n\n" + self.tr("tune_unknown_source")
            elif any(draft.values[side] is None for side in ("positive", "negative")):
                text += "\n\n" + self.tr("tune_prompt_unknown")
            keyboard = rows(entries, 2)
            keyboard.insert(
                0, [source_link, action(self.tr("tune_origin_values"), "menu:source")]
            )
            keyboard.append([action(self.tr("tune_defaults"), "defaults")])
            keyboard.append(
                [
                    action(self.tr("tune_generate"), "submit"),
                    action(self.tr("tune_cancel"), "cancel"),
                ]
            )
            return {"text": text, "reply_markup": {"inline_keyboard": keyboard}}
        back = "menu:source" if draft.page in TUNE_SOURCE_PROMPTS else "menu:main"
        keyboard.append([action(self.tr("back"), back)])
        return {"text": text, "reply_markup": {"inline_keyboard": keyboard}}

    def options(self, field):
        if field == "ckpt_name":
            return checkpoints()
        names, _ = all_samplers()
        return {f"{crc32(name.encode()):08x}": name for name in names}

    def panel_edit(self, token, draft):
        return {
            "chat_id": self.group.chat_id,
            "message_id": draft.route.panel,
            **self.view(token, draft),
        }

    def restore_panel(self, token, draft):
        fields = self.panel_edit(token, draft)
        fields["text"] = self.tr("tune_panel_retry") + "\n\n" + fields["text"]
        self.request(
            "editMessageText",
            fields,
            valid=lambda: self.current(token, draft.revision)
            and token not in self.pending_edits,
        )

    def publish(self, token, candidate, *, note="", on_success=None, on_failure=None):
        visible = self.drafts[token]
        visible.issued_revision += 1
        candidate.revision = candidate.issued_revision = visible.issued_revision
        fields = self.panel_edit(token, candidate)
        if note:
            fields["text"] = note + "\n\n" + fields["text"]
        self.pending_edits[token] = candidate

        def pending():
            return self.pending_edits.get(token) is candidate and self.current(
                token, visible.revision
            )

        def failed():
            if self.pending_edits.get(token) is candidate:
                del self.pending_edits[token]
                if self.current(token, visible.revision):
                    self.restore_panel(token, visible)
                    if on_failure is not None:
                        on_failure()

        def delivered(result):
            if not result or not pending():
                failed()
                return
            del self.pending_edits[token]
            self.drafts[token] = candidate
            if on_success is not None:
                on_success()

        self.request(
            "editMessageText", fields, valid=pending, success=delivered, failure=failed
        )

    def ask(self, token, draft, user, field):
        name = html.escape(user.get("first_name") or str(draft.route.owner))
        mention = f'<a href="tg://user?id={draft.route.owner}">{name}</a>'
        hint = self.tr("tune_hint_" + field)
        revision = draft.revision

        def delivered(result):
            if type(message_id := result.get("message_id")) is int and message_id > 0:
                draft.prompt_id = message_id
                draft.field = field

        self.request(
            "sendMessage",
            {
                "chat_id": self.group.chat_id,
                "message_thread_id": draft.route.workspace,
                "text": f"{self.tr('tune_input')}\n{mention}\n{html.escape(hint)}",
                "parse_mode": "HTML",
                "reply_markup": force_reply(selective=True),
            },
            valid=lambda: self.current(token, revision)
            and token not in self.pending_edits,
            success=delivered,
        )

    def defaults(self, draft):
        template = self.group.generation_workflow(draft.route.source)
        sampler = find_node(template, "KSampler")
        seed = get_widget(sampler, "seed")
        if get_widget(sampler, "control_after_generate") == "randomize":
            seed = "random"
        defaults = {
            "ckpt_name": get_widget(
                find_node(template, "CheckpointLoaderSimple"), "ckpt_name"
            ),
            "sampler_name": get_widget(sampler, "sampler_name"),
            "steps": get_widget(sampler, "steps"),
            "cfg": get_widget(sampler, "cfg"),
            "seed": seed,
            "size": tuple(workflow_size(template)[:2]),
        }
        for field, value in defaults.items():
            if draft.values[field] is None:
                draft.values[field] = value
        if draft.source is None:
            draft.template = template

    def workflow(self, draft):
        values = draft.values.copy()
        if values["seed"] == "random":
            values["seed"] = random.randrange(2**64)
        if draft.source is not None:
            workflow = draft.source.workflow(values)
            if draft.source.standby_hires:
                source = workflow[draft.source.sampler]["inputs"]
                standby = workflow[str(HIRES_SAMPLER)]["inputs"]
                for field in (
                    "model",
                    "positive",
                    "negative",
                    "seed",
                    "cfg",
                    "sampler_name",
                    "scheduler",
                ):
                    if field in source:
                        standby[field] = source[field]
                standby["steps"] = hires_steps(values["steps"])
                resize = workflow[str(HIRES_RESIZE)]["inputs"]
                resize["width"], resize["height"] = hires_size(*values["size"])
            for key in graph_nodes(workflow, "KSampler"):
                workflow[key]["_meta"] = {
                    **(workflow[key].get("_meta") or {}),
                    TUNE_RESULT: True,
                }
        else:
            workflow = deepcopy(draft.template)
            if workflow.get("extra") is None:
                workflow["extra"] = {}
            workflow["extra"][TUNE_RESULT] = True
            sampler = find_node(workflow, "KSampler")
            for name in ("sampler_name", "steps", "cfg", "seed"):
                set_widget(sampler, name, values[name])
            set_widget(
                find_node(workflow, "CheckpointLoaderSimple"),
                "ckpt_name",
                values["ckpt_name"],
            )
            set_widget(find_node(workflow, "EmptyLatentImage"), "batch_size", 1)
            scale = get_scale(workflow)
            set_size(workflow, *values["size"], scale)
            for stage in (sampler, hires_node(workflow, HIRES_SAMPLER)):
                if stage is not None:
                    set_widget(
                        prompt_node(workflow, "positive", stage),
                        "text",
                        values["positive"],
                    )
            sync_hires(workflow)
        apply_group_prompts(
            workflow,
            values["negative"],
            self.group.forced_layers(),
            record_base=("positive", "negative"),
        )
        return workflow

    def close(self, token, draft, *, submitted=False):
        if self.group.topic_sessions.close(draft.route, submitted=submitted):
            del self.drafts[token]
            return True
        return False

    def callback(self, query, data, session):
        self.prune()
        message = query["message"]
        user = query["from"]
        token, _, rest = data.partition(":")
        revision, _, operation = rest.partition(":")
        draft = self.drafts.get(token)
        if (
            draft is None
            or draft.route is not session
            or draft.route.owner != user.get("id")
            or draft.route.panel != message["message_id"]
            or not self.own_message(message)
            or target(message)
            != {
                "chat_id": self.group.chat_id,
                "message_thread_id": draft.route.workspace,
            }
            or not self.group.is_generation_topic(draft.route.source)
        ):
            self.answer(query, "tune_stale")
            return
        version = self.parse_revision(revision)
        if token in self.pending_edits:
            self.answer(query, "tune_panel_retry")
            return
        if version != draft.revision:
            self.answer(query, "tune_stale")
            if version is not None and version > draft.revision:
                self.restore_panel(token, draft)
            return

        action, _, argument = operation.partition(":")
        if action == "submit":
            if not all(value is not None for value in draft.values.values()) or (
                draft.source is None and draft.template is None
            ):
                self.answer(query, "tune_incomplete")
                return
            if output_file(draft.image_name) is None or (
                draft.source is not None
                and not self.selected_exists(draft.source.selected_image)
            ):
                self.answer(query, "tune_selected_missing")
                return
            try:
                workflow = self.workflow(draft)
                reply = self.reply(draft)
                model, _ = self.group.upscale_selection(reply.get("message_thread_id"))
                use_current_upscalers(workflow, model)
                job = self.group.prepare_render(workflow)
            except ComfyError as error:
                self.answer(query, str(error))
                return
            except (
                OSError,
                KeyError,
                IndexError,
                TypeError,
                ValueError,
                StopIteration,
            ):
                self.answer(query, "workflow_failed")
                return
            if not self.close(token, draft, submitted=True):
                self.answer(query, "tune_stale")
                return
            self.answer(query)
            # Someone may have changed the source image since the panel was opened.
            hidden = self.group.covers.state(
                self.group.chat_id, draft.route.source_image
            )
            if hidden is None:
                hidden = draft.source_hidden
            spoiler = hidden or self.group.spoiler_default(draft.route.source)
            self.group.queue_image_reply(
                reply, workflow, job, spoiler=spoiler, owner=user["id"]
            )
            return
        if action == "cancel":
            self.answer(query, None if self.close(token, draft) else "tune_stale")
            return

        draft = replace(draft, values=draft.values.copy())
        if action == "menu" and argument in (
            "main",
            "seed",
            "source",
            *TUNE_SOURCE_PROMPTS,
            *TUNE_PAGED_FIELDS,
        ):
            draft.page, draft.option_page = argument, 0
        elif (
            action == "page"
            and draft.page in (*TUNE_PAGED_FIELDS, *TUNE_SOURCE_PROMPTS)
            and argument.isdecimal()
        ):
            draft.option_page = int(argument)
        elif action == "pick" and draft.page in TUNE_OPTION_FIELDS:
            if choice := self.options(draft.page).get(argument):
                draft.values[draft.page] = choice
                draft.page = "main"
            else:
                self.answer(query, "tune_stale")
                return
        elif action == "defaults":
            try:
                self.defaults(draft)
            except (
                OSError,
                KeyError,
                IndexError,
                TypeError,
                ValueError,
                StopIteration,
            ):
                self.answer(query, "workflow_failed")
                return
        elif action == "random":
            draft.values["seed"], draft.page = "random", "main"
        elif action == "keep" and draft.source is not None:
            draft.values["seed"], draft.page = draft.source.values["seed"], "main"
        elif action != "ask" or argument not in (
            "positive",
            "negative",
            "steps",
            "cfg",
            "seed",
            "size",
        ):
            self.answer(query, "tune_stale")
            return

        if not self.group.topic_sessions.record_activity(draft.route):
            self.answer(query, "tune_stale")
            return
        draft.prompt_id = draft.field = None
        self.answer(query)
        self.publish(
            token,
            draft,
            on_success=(
                (lambda: self.ask(token, draft, user, argument))
                if action == "ask"
                else None
            ),
        )

    @staticmethod
    def parse_revision(text):
        try:
            return int(text, 16)
        except ValueError:
            return None

    def handle_input(self, message, text, reply, session=None):
        original = message.get("reply_to_message") or {}
        if not self.own_message(original):
            return False
        self.prune()
        prompt_id = original.get("message_id")
        for token, draft in self.drafts.items():
            if draft.prompt_id != prompt_id or prompt_id is None:
                continue
            sender = message.get("from") or {}
            if (
                draft.route.owner != sender.get("id")
                or message.get("sender_chat")
                or draft.route is not session
                or message.get("message_thread_id") != draft.route.workspace
                or not self.group.is_generation_topic(draft.route.source)
            ):
                self.send(reply, "tune_stale")
                return True
            if token in self.pending_edits:
                self.send(reply, "tune_panel_retry")
                return True
            value = parse_input(draft.field, text)
            if value is None:
                self.send(reply, "tune_hint_" + draft.field)
                return True
            if not self.group.topic_sessions.record_activity(draft.route):
                self.send(reply, "tune_stale")
                return True
            candidate = replace(
                draft,
                values={**draft.values, draft.field: value},
                prompt_id=None,
                field=None,
                page="main",
            )
            self.publish(
                token,
                candidate,
                note=self.group.input_confirmation(self.label(draft.field), value),
                on_success=lambda: self.group.clean_input(prompt_id, message),
                on_failure=lambda: self.send(reply, "tune_panel_retry"),
            )
            return True
        heading = original.get("text", "").partition("\n")[0]
        if any(heading == translate(language, "tune_input") for language in LANGUAGES):
            self.send(reply, "tune_stale")
            return True
        return False


class SharedPrompts:
    """Forced prompts that the Bot owner applies to every group.

    Only sides the owner has edited are saved. An empty string means cleared.
    """

    DEFAULTS = {"positive": "", "negative": "NSFW"}

    def __init__(self, path):
        self.path = path
        self.forced_prompts = {}
        try:
            if path.is_symlink():
                raise ValueError("Links are not supported")
            saved = json.loads(path.read_bytes(), object_pairs_hook=self.unique_keys)
            if (
                not isinstance(saved, dict)
                or not saved.keys() <= self.DEFAULTS.keys()
                or not all(isinstance(text, str) for text in saved.values())
            ):
                raise ValueError("Unexpected forced prompts")
            "".join(saved.values()).encode()  # Reject text that cannot be saved again.
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            # These prompts can restrict content, so never continue without them.
            raise SystemExit(
                f"Could not read the forced prompts for all groups in {path}. "
                "Restore it as a regular file, or delete it to return to the defaults, "
                "then restart."
            ) from None
        self.forced_prompts = saved

    @staticmethod
    def unique_keys(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("Repeated key")
        return dict(pairs)

    def prompt(self, side):
        return self.forced_prompts.get(side, self.DEFAULTS[side])

    def forced_title(self, tr):
        lines = [tr("forced_all")]
        for side, default in self.DEFAULTS.items():
            saved = self.forced_prompts.get(side)
            if saved is None:
                status_text = tr("forced_state_default") + " "
                status_text += default or tr("none")
            else:
                status_text = tr(f"forced_state_{'custom' if saved else 'cleared'}")
            lines.append(f"{tr(f'forced_{side}')}: {status_text}")
        return "\n".join(lines)

    def save_forced_prompts(self, prompts):
        if self.path.is_symlink():
            raise OSError("The forced prompts file must be a regular file")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=self.path.parent,
                prefix=".telechant-",
                encoding="utf-8",
                delete=False,
            ) as file:
                temporary = Path(file.name)
                json.dump(prompts, file, ensure_ascii=False, indent=2)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.forced_prompts = prompts


class Bot:
    def __init__(
        self,
        api,
        chat_id,
        idle,
        renderer,
        command_updates,
        *,
        transfers=None,
        shared_prompts=None,
        covers=None,
    ):
        self.api = api
        self.chat_id = chat_id
        self.idle = idle
        self.asking = None  # settings 房間正在等使用者輸入的數字欄位
        self.booting = False
        self.running = {}  # 進度訊息 ID：（Future, Progress）
        self.renderer = renderer
        self.transfers = transfers
        self.shared_prompts = shared_prompts
        self.covers = covers or CoverUpdates(telegram_request)
        self.command_updates = command_updates
        self.status_lock = threading.Lock()
        self.status_text = None
        self.image_buttons_notice = False
        self.rooms_file = group_rooms_file(chat_id)
        saved = (
            json.loads(self.rooms_file.read_text(encoding="utf-8"))
            if self.rooms_file.exists()
            else {}
        )
        self.rooms = saved.get("rooms", {})
        self.chat_only_topics = set(saved.get("chat_only_topics", []))
        self.forced_prompts = saved.get("forced_prompts", {})
        self.default_negative = saved.get("default_negative")
        self.generation_settings = saved.get("generation_settings", {})
        self.topic_settings = saved.get("topic_settings") or {}
        self.topic_names = {
            int(key): name for key, name in (saved.get("topic_names") or {}).items()
        }
        self.topic_inputs = {}
        self.filter_inputs = {}
        self.filter_probe = None
        self.filter_verified = False
        self.topic_panels = {}
        self.bot_id = None
        self.topic_sessions = TopicSessions(
            api,
            chat_id,
            state.ROOMS_FILE.with_name(f"topic-sessions.{chat_id}.local.json"),
            telegram_request,
            self.tr,
        )
        self.tuning = TunePanels(self)
        self.initialized = saved.get(
            "initialized", {SETTINGS, STATUS, NEGATIVE}.issubset(self.rooms)
        )
        self.start_panel_pending = saved.get("start_panel_pending", False)
        progress_id = saved.get("start_progress_id")
        self.start_progress_id = progress_id if positive_id(progress_id) else None
        self.language = saved.get("language", DEFAULT_LANGUAGE)
        self.has_saved_language = saved.get("language") in LANGUAGES
        if self.language not in LANGUAGES:
            self.language = DEFAULT_LANGUAGE

    def tr(self, key, **values):
        return translate(self.language, key, **values)

    def refresh_commands(self):
        queue_commands(self.command_updates, self.language, self.chat_id)

    def is_admin(self, user_id):
        return self.admin_status(user_id) is True

    def admin_status(self, user_id):
        """Return whether a member is an administrator, or None if Telegram fails."""
        if user_id is None:
            return False
        try:
            member = telegram_request(
                self.api,
                "getChatMember",
                {"chat_id": self.chat_id, "user_id": user_id},
                timeout=5,
            )["result"]
            return member["status"] in ("administrator", "creator")
        except (HTTPException, OSError, KeyError, TypeError, ValueError) as error:
            logging.warning(
                "Could not check Telegram administrator status (%s)",
                type(error).__name__,
            )
            return None

    def is_message_admin(self, message):
        return message.get("sender_chat", {}).get(
            "id"
        ) == self.chat_id or self.is_admin(message.get("from", {}).get("id"))

    # 房間

    def save_rooms(
        self,
        *,
        chat_only_topics=None,
        forced_prompts=None,
        default_negative=None,
        generation_settings=None,
        topic_settings=None,
        initialized=None,
        start_panel_pending=None,
        start_progress_id=...,
    ):
        if chat_only_topics is None:
            chat_only_topics = self.chat_only_topics
        if forced_prompts is None:
            forced_prompts = self.forced_prompts
        if default_negative is None:
            default_negative = self.default_negative
        if generation_settings is None:
            generation_settings = self.generation_settings
        if topic_settings is None:
            topic_settings = self.topic_settings
        if initialized is None:
            initialized = self.initialized
        if start_panel_pending is None:
            start_panel_pending = self.start_panel_pending
        if start_progress_id is ...:
            start_progress_id = self.start_progress_id
        temporary = self.rooms_file.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "chat_id": self.chat_id,
                    "rooms": self.rooms,
                    "chat_only_topics": sorted(chat_only_topics),
                    "forced_prompts": forced_prompts,
                    "default_negative": default_negative,
                    "generation_settings": generation_settings,
                    "topic_settings": topic_settings,
                    "topic_names": self.topic_names,
                    "language": self.language,
                    "initialized": initialized,
                    "start_panel_pending": start_panel_pending,
                    "start_progress_id": start_progress_id,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        temporary.replace(self.rooms_file)
        self.has_saved_language = True

    def forced_title(self, tr=None):
        return (tr or self.tr)("forced_group", chat_id=self.chat_id)

    def save_forced_prompts(self, prompts):
        self.save_rooms(forced_prompts=prompts)
        self.forced_prompts = prompts

    def prompt(self, side):
        return self.forced_prompts.get(side, "")

    def forced_layers(self):
        """Put the prompts for all groups before this group's own prompts."""
        sources = [self] if self.shared_prompts is None else [self.shared_prompts, self]
        return {
            side: [source.prompt(side) for source in sources]
            for side in ("positive", "negative")
        }

    def save_start_progress(self, message_id):
        try:
            self.save_rooms(start_progress_id=message_id)
        except OSError as error:
            logging.warning(
                "Could not save start progress record (%s)", type(error).__name__
            )
        else:
            self.start_progress_id = message_id

    def open_rooms(self):
        for name, show in (
            (SETTINGS, self.show_settings),
            (STATUS, self.show_status),
            (NEGATIVE, self.show_negative),
            (TAGGER, self.show_threshold),
        ):
            if name == TAGGER and not tag_workflow_configured():
                continue
            if name in self.rooms:
                if name == STATUS and not self.rooms[STATUS].get("panel"):
                    self.show_status()
                continue
            if name == STATUS:
                self.rooms[STATUS] = {"thread": None}  # 群組的 General，訊息不帶話題 ID
            else:
                self.create_room(name)
            show()
            self.unpin(name)

    def create_room(self, name):
        topic = telegram_request(
            self.api, "createForumTopic", {"chat_id": self.chat_id, "name": name}
        )["result"]
        self.rooms[name] = {"thread": topic["message_thread_id"]}
        self.save_rooms()

    def send_room(self, name, fields):
        def send():
            place = {"chat_id": self.chat_id}
            if self.rooms[name]["thread"]:
                place["message_thread_id"] = self.rooms[name]["thread"]
            return telegram_request(self.api, "sendMessage", {**place, **fields})[
                "result"
            ]

        try:
            sent = send()
        except HTTPError as error:
            if (
                error.code != 400
                or "thread not found"
                not in error.read().decode(errors="replace").lower()
            ):
                raise
            self.create_room(name)  # 房間被刪掉了，重建
            sent = send()
            self.unpin(name)
        if name == SETTINGS:
            self.clear_settings()
            self.remember(sent["message_id"])
        return sent

    def unpin(self, name):
        """新房間的選單不要留在釘選列。"""
        thread = self.rooms[name]["thread"]
        if not thread:
            return
        try:
            telegram_request(
                self.api,
                "unpinAllForumTopicMessages",
                {
                    "chat_id": self.chat_id,
                    "message_thread_id": thread,
                },
            )
        except OSError as error:  # 沒有釘選權限時不影響使用
            logging.warning(
                "Could not unpin topic messages (%s)",
                getattr(error, "code", type(error).__name__),
            )

    def remember(self, message_id):
        """記下 settings 房間的訊息，下次傳新選單時刪掉。"""
        messages = self.rooms[SETTINGS].setdefault("messages", [])
        if message_id not in messages:
            messages.append(message_id)
            try:
                self.save_rooms()
            except OSError as error:
                messages.pop()
                logging.warning(
                    "Could not track settings messages for chat %s (%s)",
                    self.chat_id,
                    type(error).__name__,
                )

    def clear_settings(self):
        messages = self.rooms[SETTINGS].get("messages", [])
        try:
            while messages:
                telegram_request(
                    self.api,
                    "deleteMessages",
                    {"chat_id": self.chat_id, "message_ids": messages[:100]},
                )
                del messages[:100]
        except OSError as error:  # 刪不掉不影響設定，留到下次再刪
            logging.warning(
                "Could not delete old settings messages (%s)",
                getattr(error, "code", type(error).__name__),
            )
            del messages[:-300]

    def room_of(self, message):
        thread = message.get("message_thread_id")
        return next(
            (name for name, room in self.rooms.items() if room["thread"] == thread),
            None,
        )

    def edit(self, message_id, text, keyboard):
        try:
            telegram_request(
                self.api,
                "editMessageText",
                {
                    "chat_id": self.chat_id,
                    "message_id": message_id,
                    "text": text,
                    "reply_markup": {"inline_keyboard": keyboard},
                },
            )
        except HTTPError as error:
            if error.code != 400:  # 內容沒變或訊息已刪除時 Telegram 回 400
                raise

    # settings 房間

    def initialize_generation_settings(self, *, activate=False, start_progress_id=None):
        settings = self.generation_settings.copy()
        negative = self.default_negative
        try:
            if (
                negative is None
                or (set(GENERATION_WIDGETS) | {"size", "direct"}) - settings.keys()
            ):
                workflow = load_workflow()
                for widget, node_type in GENERATION_WIDGETS.items():
                    if widget not in settings:
                        settings[widget] = get_widget(
                            find_node(workflow, node_type), widget
                        )
                if "size" not in settings:
                    settings["size"] = workflow_size(workflow)
                if "direct" not in settings:
                    switch = hires_node(workflow, HIRES_SWITCH)
                    settings["direct"] = (
                        get_widget(switch, "switch") if switch else None
                    )
                if negative is None:
                    negative = self.get_default_negative(workflow)
            if state.TAG_WORKFLOW.is_file() and "tag_threshold" not in settings:
                try:
                    settings["tag_threshold"] = get_threshold()
                except (OSError, KeyError, IndexError, TypeError, ValueError) as error:
                    logging.warning(
                        "Could not initialize tag threshold for chat %s (%s)",
                        self.chat_id,
                        type(error).__name__,
                    )
            if (
                not activate
                and settings == self.generation_settings
                and negative == self.default_negative
            ):
                return True
            self.save_rooms(
                generation_settings=settings,
                default_negative=negative,
                initialized=True if activate else None,
                start_panel_pending=True if activate else None,
                start_progress_id=start_progress_id if activate else ...,
            )
        except (
            OSError,
            KeyError,
            IndexError,
            StopIteration,
            TypeError,
            ValueError,
        ) as error:
            logging.warning(
                "Could not initialize generation settings for chat %s (%s)",
                self.chat_id,
                type(error).__name__,
            )
            return False
        self.generation_settings = settings
        self.default_negative = negative
        if activate:
            self.initialized = True
            self.start_panel_pending = True
            self.start_progress_id = start_progress_id
        return True

    def topic_overrides(self, thread_id):
        if self.is_settings_topic(thread_id):
            return self.topic_settings.get(str(thread_id), {}).get("values", {})
        return {}

    def topic_version(self, thread_id, field):
        versions = self.topic_settings.get(str(thread_id), {}).get("versions", {})
        return str(versions.get(field, 0))

    def is_settings_topic(self, thread_id):
        return (
            type(thread_id) is int
            and thread_id > 1
            and self.topic_sessions.available
            and thread_id not in self.topic_sessions.sessions
            and all(room["thread"] != thread_id for room in self.rooms.values())
        )

    def is_generation_topic(self, thread_id):
        return (
            self.is_settings_topic(thread_id) and thread_id not in self.chat_only_topics
        )

    def is_unresolved_topic(self, thread_id):
        return (
            not self.topic_sessions.ready()
            and type(thread_id) is int
            and thread_id > 1
            and all(room["thread"] != thread_id for room in self.rooms.values())
        )

    def generation_workflow(self, thread_id=None):
        workflow = load_workflow()
        overrides = self.topic_overrides(thread_id)
        settings = {**self.generation_settings, **overrides}
        model, _ = self.upscale_selection(thread_id)
        fill_settings(workflow, settings, model)
        if "resolution" in overrides or "scale" in overrides:
            width, height = overrides.get("resolution", workflow_size(workflow)[:2])
            scale = overrides.get("scale", get_scale(workflow))
            set_size(workflow, width, height, scale)
        return workflow

    def save_generation_settings(self, **changes):
        settings = {**self.generation_settings, **changes}
        try:
            self.save_rooms(generation_settings=settings)
        except OSError as error:
            logging.warning(
                "Could not save generation settings for chat %s (%s)",
                self.chat_id,
                type(error).__name__,
            )
            return False
        self.generation_settings = settings
        return True

    def upscale_selection(self, thread_id=None):
        if model := self.topic_overrides(thread_id).get("upscale_model"):
            return model, "upscale_source_topic"
        if model := self.generation_settings.get("upscale_model"):
            return model, "upscale_source_group"
        return None, None

    def upscale_effective(self, thread_id):
        selected, source = self.upscale_selection(thread_id)
        if selected:
            return (selected,), source
        workflow = load_workflow()
        names = set(upscale_names(workflow)) - {UPSCALER_PLACEHOLDER}
        if not names and (default := dynamic_upscaler(workflow)):
            names = {default}
        if names:
            return tuple(sorted(names)), "upscale_source_workflow"
        return (), "upscale_source_none"

    def spoiler_default(self, thread_id=None):
        settings = {**self.generation_settings, **self.topic_overrides(thread_id)}
        return settings.get("spoiler") is True

    def spoiler_entry(self, thread_id=None):
        enabled = self.spoiler_default(thread_id)
        return [
            button(
                f"{self.tr('spoiler')}: {self.tr('on' if enabled else 'off')}",
                f"spoiler:{'off' if enabled else 'on'}",
            )
        ]

    def upscale_entry(self, thread_id):
        names, source = self.upscale_effective(thread_id)
        value = ", ".join(names)[:80] if names else self.tr("none")
        return [
            button(
                f"{self.tr('upscale_model')} · {value} ({self.tr(source)})",
                "menu:upscale",
            )
        ]

    def upscale_view(self, thread_id, page):
        effective, source = self.upscale_effective(thread_id)
        models = online_upscalers()
        text = "\n".join(
            (
                self.tr("upscale_model"),
                self.tr(
                    "current", value=", ".join(effective)[:1200] or self.tr("none")
                ),
                self.tr("upscale_source", value=self.tr(source)),
            )
        )
        if models is None:
            text += "\n\n" + self.tr("upscale_catalog_offline")
        elif effective and not set(effective).issubset(models):
            text += "\n\n" + self.tr("upscale_model_missing")
        elif not models:
            text += "\n\n" + self.tr("upscale_catalog_empty")
        keyboard = []
        if models:
            pages = (len(models) + PAGE_SIZE - 1) // PAGE_SIZE
            page = min(max(page, 0), pages - 1)
            keyboard = [
                [button(name[:80], "um:" + upscaler_id(name), name in effective)]
                for name in models[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
            ]
            turn = []
            if page:
                turn.append(button(self.tr("previous"), f"menu:upscale:{page - 1}"))
            if page + 1 < pages:
                turn.append(button(self.tr("next"), f"menu:upscale:{page + 1}"))
            if turn:
                keyboard.append(turn)
        own = (
            self.topic_overrides(thread_id)
            if thread_id is not None
            else self.generation_settings
        )
        if own.get("upscale_model"):
            action = "inherit:upscale_model" if thread_id is not None else "um:inherit"
            keyboard.append([button(self.tr("upscale_inherit"), action)])
        keyboard.append([button(self.tr("back"), "menu:main")])
        return text, keyboard

    def settings_view(self, page="main"):
        menu, _, number = page.partition(":")
        if menu == "upscale":
            return self.upscale_view(
                None, int(number) if number.isascii() and number.isdecimal() else 0
            )
        text, keyboard = settings_view(self.tr, self.generation_workflow(), page)
        if page == "main":
            keyboard.insert(-1, self.upscale_entry(None))
            keyboard.insert(-1, self.spoiler_entry())
            keyboard.append(
                [button(self.tr("filter_title"), f"filter:{self.chat_id:x}:menu")]
            )
        return text, keyboard

    def filter_output_enabled(self):
        # Settings from the combined toggle still enable both checks.
        return self.generation_settings.get(
            "content_filter_output_enabled",
            self.generation_settings.get("content_filter_enabled", False),
        )

    def filter_view(self, note=None):
        scope = f"filter:{self.chat_id:x}:"
        enabled = self.generation_settings.get("content_filter_enabled") is True
        output_enabled = self.filter_output_enabled() is True
        terms = self.generation_settings.get("content_filter_terms") or []
        preview = "\n".join(term for term in terms if isinstance(term, str))
        if len(preview) > 1400:
            preview = preview[:1400] + "…"
        mode = self.tr("on" if enabled else "off")
        output_mode = self.tr("on" if output_enabled else "off")
        if self.filter_probe is not None:
            status = "filter_probe_running"
        else:
            status = tagger_readiness()
            if status is None:
                status = (
                    "filter_probe_ready"
                    if self.filter_verified
                    else "filter_probe_available"
                )
        text = "\n".join(
            (
                self.tr("filter_status", mode=mode),
                self.tr("filter_output_status", mode=output_mode),
                self.tr(status),
                self.tr("filter_help"),
            )
        )
        text += "\n\n" + (preview or self.tr("none"))
        if note and note != status:
            text = self.tr(note) + "\n\n" + text
        keyboard = [
            [
                button(
                    self.tr("filter_turn_off" if enabled else "filter_turn_on"),
                    scope + ("off" if enabled else "on"),
                )
            ]
        ]
        if output_enabled or self.filter_probe is not None:
            label = (
                "filter_probe_cancel"
                if self.filter_probe is not None
                else "filter_output_turn_off"
            )
            keyboard.append([button(self.tr(label), scope + "image-off")])
        elif status in ("filter_probe_ready", "filter_probe_available"):
            keyboard.append(
                [button(self.tr("filter_output_turn_on"), scope + "image-on")]
            )
        return text, [
            *keyboard,
            [button(self.tr("filter_show"), scope + "show")],
            [button(self.tr("filter_edit"), scope + "edit")],
            [button(self.tr("back"), scope + "back")],
        ]

    def show_filter_terms(self, message):
        terms = self.generation_settings.get("content_filter_terms") or []
        text = "\n".join(term for term in terms if isinstance(term, str))
        heading = self.tr("filter_terms")
        parts = split_text(text, FILTER_CARD_LIMIT)
        cards = [f"{heading}\n{self.tr('filter_terms_unset')}"]
        if parts:
            cards = [
                f"{heading} ({self.tr('copy')})"
                + (f" {number}/{len(parts)}" if len(parts) > 1 else "")
                + f"\n<pre>{html.escape(part)}</pre>"
                for number, part in enumerate(parts, 1)
            ]
        for card in cards:
            self.tuning.request(
                "sendMessage", {**target(message), "text": card, "parse_mode": "HTML"}
            )

    def cancel_filter_input(self, owner, message):
        destination = message.get("message_thread_id")
        panel = message["message_id"]
        prompts = [
            prompt
            for prompt, pending in self.filter_inputs.items()
            if (pending.owner, pending.destination, pending.panel)
            == (owner, destination, panel)
        ]
        for prompt in prompts:
            del self.filter_inputs[prompt]
        for prompt in prompts:
            self.tuning.request(
                "deleteMessage", {"chat_id": self.chat_id, "message_id": prompt}
            )

    def handle_filter_callback(self, query, data):
        scope, _, action = data.partition(":")
        message = query["message"]
        user = query["from"]
        user_id = user.get("id")
        if (
            scope != f"{self.chat_id:x}"
            or message.get("chat", {}).get("id") != self.chat_id
            or not self.tuning.own_message(message)
            or not self.is_admin(user_id)
        ):
            return
        if action == "back":
            self.cancel_filter_input(user_id, message)
            self.edit(message["message_id"], *self.settings_view())
            return
        if action == "show":
            self.show_filter_terms(message)
            return
        if action == "edit":
            name = html.escape(user.get("first_name") or str(user_id))
            mention = f'<a href="tg://user?id={user_id}">{name}</a>'
            result = telegram_request(
                self.api,
                "sendMessage",
                {
                    **target(message),
                    "text": f"{self.tr('filter_input_title')}\n{mention}\n{html.escape(self.tr('filter_input_hint'))}",
                    "parse_mode": "HTML",
                    "reply_markup": force_reply(selective=True),
                },
            )["result"]
            self.cancel_filter_input(user_id, message)
            self.filter_inputs[result["message_id"]] = FilterInput(
                user_id,
                message.get("message_thread_id"),
                message["message_id"],
                self.generation_settings.get("content_filter_revision", 0),
            )
            return
        note = None
        if action in ("on", "image-on") and not self.generation_settings.get(
            "content_filter_terms"
        ):
            note = "filter_empty"
        elif action in ("on", "off"):
            if not self.save_generation_settings(
                content_filter_enabled=action == "on",
                content_filter_output_enabled=self.filter_output_enabled(),
            ):
                note = "settings_save_failed"
        elif (
            action == "image-on"
            and self.filter_probe is None
            and not self.filter_output_enabled()
        ):
            note = tagger_readiness()
            if note is None:
                try:
                    threshold = self.tagging_threshold()
                except (
                    OSError,
                    KeyError,
                    IndexError,
                    StopIteration,
                    TypeError,
                    ValueError,
                ):
                    note = "filter_requires_tagger"
                else:
                    if (
                        type(threshold) not in (int, float)
                        or not 0.05 <= threshold <= 1
                    ):
                        note = "filter_requires_tagger"
                    else:
                        future = self.renderer.submit(verify_tagger, threshold)
                        self.idle.jobs.append(future)
                        self.filter_probe = FilterProbe(
                            user_id,
                            message["message_id"],
                            self.generation_settings.get("content_filter_revision", 0),
                            future,
                        )
        elif action == "image-off":
            if self.filter_probe is not None:
                self.filter_probe.future.cancel()
                self.filter_probe = None
            if not self.save_generation_settings(content_filter_output_enabled=False):
                note = "settings_save_failed"
        elif action not in ("menu", "image-on"):
            return
        self.edit(message["message_id"], *self.filter_view(note))

    def tick_filter_probe(self):
        probe = self.filter_probe
        if probe is None or not probe.future.done():
            return
        self.filter_probe = None
        try:
            probe.future.result()
        except Exception as error:
            self.filter_verified = False
            logging.warning("Output tagger check failed (%s)", type(error).__name__)
            note = "filter_probe_failed"
        else:
            if probe.revision != self.generation_settings.get(
                "content_filter_revision", 0
            ) or not self.is_admin(probe.owner):
                note = "filter_probe_stale"
            else:
                self.filter_verified = True
                note = (
                    None
                    if self.save_generation_settings(content_filter_output_enabled=True)
                    else "settings_save_failed"
                )
        self.edit(probe.panel, *self.filter_view(note))

    def has_split_filter_term(self, terms):
        """Find a term too long for one card, or the pasted parts of a saved one."""
        if any(len(split_text(term, FILTER_CARD_LIMIT)) > 1 for term in terms):
            return True
        for saved in self.generation_settings.get("content_filter_terms") or []:
            if not isinstance(saved, str):
                continue
            cards = split_text(saved, FILTER_CARD_LIMIT)
            if len(cards) > 1:
                # Older versions could save longer terms. Parse the cards as a reply.
                parts = parse_terms("\n".join(cards))
                if len(parts) > 1 and set(parts) <= set(terms):
                    return True
        return False

    def handle_filter_input(self, message, text, reply):
        original = message.get("reply_to_message") or {}
        if not self.tuning.own_message(original):
            return False
        prompt_id = original.get("message_id")
        pending = self.filter_inputs.get(prompt_id)
        if pending is None:
            heading = original.get("text", "").partition("\n")[0]
            stale = any(
                heading == translate(language, "filter_input_title")
                for language in LANGUAGES
            )
            if stale:
                self.tuning.send(reply, "filter_input_stale")
            return stale
        if (
            message.get("from", {}).get("id") != pending.owner
            or message.get("message_thread_id") != pending.destination
            or message.get("sender_chat")
            or not self.is_admin(pending.owner)
        ):
            self.tuning.send(reply, "topic_input_denied")
            return True
        revision = self.generation_settings.get("content_filter_revision", 0)
        if revision != pending.revision:
            del self.filter_inputs[prompt_id]
            self.tuning.send(reply, "filter_input_stale")
            return True
        terms = parse_terms(text)
        if not terms and (
            text != "-"
            or self.generation_settings.get("content_filter_enabled")
            or self.filter_output_enabled()
        ):
            self.tuning.send(reply, "filter_empty")
            return True
        if self.has_split_filter_term(terms):
            text = self.tr("filter_term_too_long", limit=FILTER_CARD_LIMIT)
            self.tuning.request("sendMessage", {**reply, "text": text})
            return True
        if not self.save_generation_settings(
            content_filter_terms=terms,
            content_filter_revision=revision + 1,
        ):
            self.tuning.send(reply, "settings_save_failed")
            return True
        del self.filter_inputs[prompt_id]

        def confirmed_panel():
            heading, keyboard = self.filter_view("filter_saved")
            return {
                "chat_id": self.chat_id,
                "message_id": pending.panel,
                "text": heading,
                "reply_markup": {"inline_keyboard": keyboard},
            }

        self.tuning.request(
            "editMessageText",
            confirmed_panel,
            valid=lambda: self.generation_settings.get("content_filter_revision")
            == revision + 1,
            success=lambda result: (
                self.clean_input(prompt_id, message) if result else None
            ),
            failure=lambda: self.tuning.send(reply, "filter_saved"),
        )
        return True

    def topic_settings_view(self, thread_id, page="main", *, workspace=None):
        chat_only = thread_id in self.chat_only_topics
        mode = self.tr("on" if chat_only else "off")
        heading = f"{self.tr('topic_settings')}\n{self.tr('topic_chat_mode')}: {mode}"
        if chat_only:
            text = heading
            keyboard = [[button(self.tr("topic_chat_disable"), "chat_mode:off")]]
        elif page == "inherit":
            settings = self.topic_overrides(thread_id)
            keyboard = [
                [
                    button(
                        self.tr(
                            "topic_reset_field", field=self.topic_field_label(field)
                        ),
                        f"inherit:{field}",
                    )
                ]
                for field in settings
            ]
            if keyboard:
                keyboard.append(
                    [
                        button(
                            self.tr("topic_reset_all"),
                            "inherit:all",
                        )
                    ]
                )
            keyboard.append([button(self.tr("back"), "menu:main")])
            text = self.tr("topic_inherit")
        elif page == "negative":
            text, keyboard = self.topic_negative_view(thread_id)
        elif page == "upscale" or page.startswith("upscale:"):
            number = page.partition(":")[2]
            text, keyboard = self.upscale_view(thread_id, int(number) if number else 0)
        else:
            text, keyboard = settings_view(
                self.tr, self.generation_workflow(thread_id), page
            )
            keyboard = [
                [entry for entry in row if entry["callback_data"] != "menu:language"]
                for row in keyboard
            ]
            keyboard = [row for row in keyboard if row]
            if page == "main":
                text = heading
                keyboard.append(self.upscale_entry(thread_id))
                keyboard.append(self.spoiler_entry(thread_id))
                keyboard.extend(
                    (
                        [button(self.tr("topic_chat_enable"), "chat_mode:on")],
                        [button(self.tr("topic_negative"), "menu:negative")],
                        [button(self.tr("topic_inherit"), "menu:inherit")],
                    )
                )
        if workspace is not None:
            keyboard.append([button(self.tr("topic_session_close"), "close:")])
            scope = f"s:{self.chat_id:x}:{workspace:x}:"
        else:
            scope = f"t:{self.chat_id:x}:{thread_id:x}:"
        for row in keyboard:
            for entry in row:
                if (data := entry.get("callback_data")) is None:
                    continue
                action, _, value = data.partition(":")
                field = value if action == "inherit" else TOPIC_CONTROLS.get(action)
                if action == "ask":
                    field = value if value == "negative" else NUMBERS[value][1]
                if field is not None:
                    data += ":" + self.topic_version(thread_id, field)
                entry["callback_data"] = scope + data
        return {"text": text, "reply_markup": {"inline_keyboard": keyboard}}

    def refresh_topic_settings_panel(self, message_id, thread_id, *, workspace=None):
        fields = self.topic_settings_view(thread_id, workspace=workspace)
        self.edit(message_id, fields["text"], fields["reply_markup"]["inline_keyboard"])

    def topic_negative_view(self, thread_id):
        custom = "negative" in self.topic_overrides(thread_id)
        source = "topic_negative_custom" if custom else "topic_negative_inherited"
        negative = self.get_default_negative(thread_id=thread_id)
        preview = negative[:COPY_TEXT_LIMIT]
        if len(negative) > COPY_TEXT_LIMIT:
            preview += "…"
        text = f"{self.tr('topic_negative')}\n{self.tr(source)}\n\n{preview or self.tr('none')}"
        keyboard = []
        if 0 < len(negative) <= COPY_TEXT_LIMIT:
            keyboard.append([copy_button(self.tr("topic_negative_copy"), negative)])
        elif negative:
            keyboard.append([button(self.tr("topic_negative_full"), "negative:show")])
        keyboard.append(
            [
                button(self.tr("topic_negative_change"), "ask:negative"),
                button(self.tr("topic_negative_clear"), "clear:negative"),
            ]
        )
        if custom:
            keyboard.append([button(self.tr("topic_inherit"), "inherit:negative")])
        keyboard.append([button(self.tr("back"), "menu:main")])
        return text, keyboard

    def show_topic_settings(self, message, reply):
        thread_id = message.get("message_thread_id")
        if not self.is_settings_topic(thread_id):
            telegram_request(
                self.api,
                "sendMessage",
                {**reply, "text": self.tr("topic_settings_custom_only")},
            )
            return

        sender = message.get("from") or {}
        user_id = sender.get("id")
        if (
            self.bot_id is not None
            and not message.get("sender_chat")
            and not sender.get("is_bot")
            and positive_id(user_id)
            and self.topic_sessions.open(
                thread_id,
                user_id,
                message["message_id"],
                self.bot_id,
                lambda workspace: self.topic_settings_view(
                    thread_id, workspace=workspace
                ),
            )
        ):
            return
        fields = self.topic_settings_view(thread_id)
        expires = time.monotonic() + TOPIC_PANEL_DELETE_WINDOW
        try:
            sent = telegram_request(self.api, "sendMessage", {**reply, **fields})
            panel_id = sent["result"]["message_id"]
        except (HTTPException, OSError, ValueError, KeyError, TypeError) as error:
            logging.warning(
                "Could not send Topic settings panel (%s)", type(error).__name__
            )
            return

        if (
            message.get("sender_chat") is not None
            or sender.get("is_bot")
            or type(user_id) is not int
            or user_id <= 0
            or type(panel_id) is not int
            or panel_id <= 0
        ):
            return

        now = time.monotonic()
        self.topic_panels = {
            key: panel for key, panel in self.topic_panels.items() if panel[1] > now
        }
        key = (thread_id, user_id)
        previous = self.topic_panels.get(key)
        self.topic_panels[key] = panel_id, expires
        if previous is None or previous[0] == panel_id:
            return
        try:
            telegram_request(
                self.api,
                "deleteMessage",
                {"chat_id": self.chat_id, "message_id": previous[0]},
                timeout=5,
            )
        except (HTTPException, OSError, ValueError) as error:
            logging.warning(
                "Could not delete old Topic settings panel (%s)",
                getattr(error, "code", type(error).__name__),
            )

    def topic_field_label(self, field):
        label = TOPIC_FIELDS[field]
        return label if field in ("cfg", "steps") else self.tr(label)

    def input_confirmation(self, name, value):
        return self.tr("input_cleared" if value == "" else "input_updated", name=name)

    def clean_input(self, prompt_id, message):
        self.tuning.request(
            "deleteMessages",
            {
                "chat_id": self.chat_id,
                "message_ids": [prompt_id, message["message_id"]],
            },
        )

    def reply_topic_negative(self, message, negative):
        reply = reply_target(message)
        if len(negative) <= TELEGRAM_TEXT_LIMIT:
            telegram_request(self.api, "sendMessage", {**reply, "text": negative})
            return
        self.transfer_file(self.send_topic_negative_file, reply, negative)

    def transfer_file(self, send, *args):
        self.transfers.submit(send, *args)

    def send_topic_negative_file(self, reply, negative):
        try:
            upload(
                self.api,
                "sendDocument",
                reply,
                "document",
                "negative-prompt.txt",
                negative.encode("utf-8"),
            )
        except (HTTPException, OSError, ValueError) as error:
            logging.warning(
                "Could not send Topic negative prompt file (%s)",
                getattr(error, "code", type(error).__name__),
            )

    def save_topic_settings(self, thread_id, settings, field=None, *, chat_mode=None):
        topics = self.topic_settings.copy()
        key = str(thread_id)
        versions = topics.get(key, {}).get("versions", {}).copy()
        modes = None
        if chat_mode is None:
            revision = versions.get("all", 0) + 1
            if field is None:
                versions.update(dict.fromkeys(TOPIC_FIELDS, revision))
            else:
                versions[field] = revision
            versions["all"] = revision
        else:
            versions["chat_mode"] = versions.get("chat_mode", 0) + 1
            modes = self.chat_only_topics.copy()
            if chat_mode:
                modes.add(thread_id)
            else:
                modes.discard(thread_id)
        topics[key] = {"values": settings, "versions": versions}
        try:
            self.save_rooms(topic_settings=topics, chat_only_topics=modes)
        except OSError as error:
            logging.warning(
                "Could not save topic settings for chat %s (%s)",
                self.chat_id,
                type(error).__name__,
            )
            return False
        self.topic_settings = topics
        if modes is not None:
            self.chat_only_topics = modes
        return True

    def handle_topic_callback(self, query, data, session=None):
        message = query["message"]
        user = query["from"]
        user_id = user.get("id")
        if session is not None and (
            session.owner != user_id
            or session.panel != message["message_id"]
            or not self.topic_sessions.usable(session)
        ):
            return
        thread_id = (
            session.source if session is not None else message.get("message_thread_id")
        )
        if type(thread_id) is not int:
            return
        workspace = session.workspace if session is not None else None
        view_thread = thread_id if workspace is None else workspace
        scope = f"{self.chat_id:x}:{view_thread:x}:"
        if not data.startswith(scope):
            return
        action, _, value = data.removeprefix(scope).partition(":")
        page = "main"
        note = ""
        if action == "close" and not value and session is not None:
            if self.topic_sessions.close(session):
                self.topic_inputs = {
                    key: pending
                    for key, pending in self.topic_inputs.items()
                    if pending.panel != session.panel
                }
            return
        if not self.is_settings_topic(thread_id):
            return
        chat_only = thread_id in self.chat_only_topics
        if chat_only:
            if not self.is_admin(user_id):
                return
            if action != "chat_mode":
                self.refresh_topic_settings_panel(
                    message["message_id"], thread_id, workspace=workspace
                )
                return
        if any(
            pending.panel == message["message_id"] and pending.updating
            for pending in self.topic_inputs.values()
        ):
            return

        def record_activity():
            return session is None or self.topic_sessions.record_activity(session)

        if action == "menu":
            menu, _, menu_page = value.partition(":")
            if value not in (
                "main",
                "model",
                "sampler",
                "size",
                "scale",
                "upscale",
                "inherit",
                "negative",
            ) and not (
                menu in ("sampler", "upscale")
                and menu_page.isascii()
                and menu_page.isdecimal()
            ):
                return
            if not record_activity():
                return
            page = value
        elif action == "negative" and value == "show":
            negative = self.get_default_negative(thread_id=thread_id)
            if len(negative) > COPY_TEXT_LIMIT and record_activity():
                self.reply_topic_negative(message, negative)
            return
        elif not chat_only and not self.is_admin(user_id):
            return
        elif action == "ask":
            value, separator, version = value.partition(":")
            if value == "negative":
                field, text = value, self.tr("topic_negative_edit")
            elif value in NUMBERS:
                _, field, _, low, high, hint = NUMBERS[value]
                text = self.tr(
                    "ask_number",
                    name=self.topic_field_label(field),
                    low=low,
                    high=high,
                    hint=hint,
                )
            else:
                return
            if (session is not None or separator) and version != self.topic_version(
                thread_id, field
            ):
                return
            if not record_activity():
                return
            if username := user.get("username"):
                mention = html.escape(f"@{username}")
            else:
                name = html.escape(user.get("first_name") or str(user_id))
                mention = f'<a href="tg://user?id={user_id}">{name}</a>'
            result = telegram_request(
                self.api,
                "sendMessage",
                {
                    **target(message),
                    "text": f"{self.tr('topic_input_title')}\n{mention}\n{html.escape(text)}",
                    "parse_mode": "HTML",
                    "reply_markup": force_reply(selective=True),
                },
            )["result"]
            self.topic_inputs = {
                key: pending
                for key, pending in self.topic_inputs.items()
                if (pending.source, pending.owner) != (thread_id, user_id)
            }
            self.topic_inputs[result["message_id"]] = TopicInput(
                thread_id,
                user_id,
                field,
                self.topic_version(thread_id, field),
                message["message_id"],
                message["message_thread_id"],
            )
            return
        else:
            settings = self.topic_overrides(thread_id).copy()
            chat_mode = None
            if action in TOPIC_CONTROLS or action == "inherit":
                value, _, version = value.rpartition(":")
                field = value if action == "inherit" else TOPIC_CONTROLS[action]
                if action == "inherit" and field != "all" and field not in TOPIC_FIELDS:
                    return
                if field == "negative":
                    page = "negative"
                elif field == "upscale_model":
                    page = "upscale"
                if version != self.topic_version(thread_id, field):
                    if page == "main" and action == "inherit":
                        page = "inherit"
                    fields = self.topic_settings_view(
                        thread_id, page, workspace=workspace
                    )
                    self.edit(
                        message["message_id"],
                        self.tr("topic_settings_changed") + "\n\n" + fields["text"],
                        fields["reply_markup"]["inline_keyboard"],
                    )
                    return
            if action == "inherit":
                if value == "all":
                    if not settings:
                        return
                    settings.clear()
                    field = None
                else:
                    if value not in settings:
                        return
                    settings.pop(value)
            elif action == "model":
                if name := checkpoints().get(value):
                    settings[field] = name
                else:
                    fields = self.topic_settings_view(
                        thread_id, "model", workspace=workspace
                    )
                    self.edit(
                        message["message_id"],
                        fields["text"],
                        fields["reply_markup"]["inline_keyboard"],
                    )
                    return
            elif action == "um":
                if name := selected_upscaler(value):
                    settings[field] = name
                else:
                    fields = self.topic_settings_view(
                        thread_id, "upscale", workspace=workspace
                    )
                    self.edit(
                        message["message_id"],
                        self.tr("upscale_model_missing") + "\n\n" + fields["text"],
                        fields["reply_markup"]["inline_keyboard"],
                    )
                    return
            elif action == "size":
                settings[field] = [int(side) for side in value.split("x")]
            elif action == "scale":
                settings[field] = float(value)
            elif action == "sampler":
                settings[field] = value
            elif action in ("direct", "spoiler") and value in ("on", "off"):
                settings[field] = value == "on"
            elif action == "clear" and value == "negative":
                settings[field] = ""
            elif action == "chat_mode" and value in ("on", "off"):
                chat_mode = value == "on"
                if chat_mode == chat_only:
                    return
            else:
                return
            if not record_activity():
                return
            if not self.save_topic_settings(
                thread_id, settings, field, chat_mode=chat_mode
            ):
                error = (
                    "settings_save_failed" if chat_mode is None else "chat_save_failed"
                )
                note = self.tr(error) + "\n\n"
        fields = self.topic_settings_view(thread_id, page, workspace=workspace)
        self.edit(
            message["message_id"],
            note + fields["text"],
            fields["reply_markup"]["inline_keyboard"],
        )

    def handle_topic_input(self, message, text, reply, session=None):
        original = message.get("reply_to_message", {})
        prompt_id = original.get("message_id")
        pending = self.topic_inputs.get(prompt_id)
        if pending is None:
            # A completed or replaced editor reply must not become an image prompt.
            heading = original.get("text", "").partition("\n")[0]
            stale = original.get("from", {}).get("is_bot") and any(
                heading == translate(language, "topic_input_title")
                for language in LANGUAGES
            )
            if stale:
                telegram_request(
                    self.api,
                    "sendMessage",
                    {**reply, "text": self.tr("topic_settings_changed")},
                )
            return bool(stale)
        thread_id, user_id, field = pending.source, pending.owner, pending.field
        if (
            message.get("from", {}).get("id") != user_id
            or message.get("message_thread_id") != pending.destination
            or message.get("sender_chat")
            or (self.bot_id is not None and not self.tuning.own_message(original))
            or (
                session is not None
                and (
                    session.source != thread_id
                    or session.owner != user_id
                    or session.panel != pending.panel
                    or not self.topic_sessions.usable(session)
                )
            )
            or not self.is_settings_topic(thread_id)
            or not self.is_message_admin(message)
        ):
            telegram_request(
                self.api,
                "sendMessage",
                {**reply, "text": self.tr("topic_input_denied")},
            )
            return True
        if thread_id in self.chat_only_topics:
            self.topic_inputs.pop(prompt_id)
            self.refresh_topic_settings_panel(
                pending.panel,
                thread_id,
                workspace=session.workspace if session is not None else None,
            )
            return True
        if pending.version != self.topic_version(thread_id, field):
            self.topic_inputs.pop(prompt_id)
            telegram_request(
                self.api,
                "sendMessage",
                {**reply, "text": self.tr("topic_settings_changed")},
            )
            return True
        if pending.updating:
            self.tuning.send(reply, "tune_panel_retry")
            return True
        if field == "negative":
            value = "" if text == "-" else tidy_prompt(text)
            if not value and text != "-":
                telegram_request(
                    self.api,
                    "sendMessage",
                    {**reply, "text": self.tr("topic_negative_edit")},
                )
                return True
        else:
            _, _, kind, low, high, _ = next(
                entry for entry in NUMBERS.values() if entry[1] == field
            )
            try:
                value = kind(text)
            except ValueError:
                value = None
            if value is None or not low <= value <= high:
                telegram_request(
                    self.api, "sendMessage", {**reply, "text": self.tr("bad_number")}
                )
                return True
        settings = self.topic_overrides(thread_id)
        if pending.saved and settings[field] != value:
            self.tuning.send(reply, "topic_input_panel_retry")
            return True
        if session is not None and not self.topic_sessions.record_activity(session):
            self.tuning.send(reply, "topic_input_retry")
            return True
        if not pending.saved and not self.save_topic_settings(
            thread_id, {**settings, field: value}, field
        ):
            self.tuning.send(reply, "settings_save_failed")
            return True
        pending.saved = pending.updating = True
        pending.version = self.topic_version(thread_id, field)

        def current():
            return (
                self.topic_inputs.get(prompt_id) is pending
                and pending.version == self.topic_version(thread_id, field)
                and self.is_settings_topic(thread_id)
                and (session is None or self.topic_sessions.usable(session))
            )

        def panel():
            card = self.topic_settings_view(
                thread_id,
                "negative" if field == "negative" else "main",
                workspace=session.workspace if session is not None else None,
            )
            if thread_id not in self.chat_only_topics:
                note = self.input_confirmation(self.topic_field_label(field), value)
                card["text"] = note + "\n\n" + card["text"]
            return {"chat_id": self.chat_id, "message_id": pending.panel, **card}

        def failed():
            pending.updating = False
            if self.topic_inputs.get(prompt_id) is pending and (
                session is None or self.topic_sessions.usable(session)
            ):
                self.tuning.send(
                    reply,
                    (
                        "topic_input_panel_retry"
                        if current()
                        else "topic_settings_changed"
                    ),
                )

        def delivered(result):
            if not result or not current():
                failed()
                return
            del self.topic_inputs[prompt_id]
            self.clean_input(prompt_id, message)

        self.tuning.request(
            "editMessageText",
            panel,
            valid=current,
            success=delivered,
            failure=failed,
            retry_gateway=True,
        )
        return True

    def language_view(self, from_settings=False):
        prefix = "lang:settings:" if from_settings else "lang:"
        keyboard = rows(
            [
                button(name, f"{prefix}{code}", code == self.language)
                for code, name in LANGUAGES.items()
            ],
            2,
        )
        if from_settings:
            keyboard.append([button(self.tr("back"), "menu:main")])
        return self.tr("choose_language"), keyboard

    def show_settings(self, note=""):
        text, keyboard = self.settings_view()
        self.send_room(
            SETTINGS,
            {
                "text": f"{note}\n\n{text}".strip(),
                "reply_markup": {"inline_keyboard": keyboard},
            },
        )

    def ask(self, name, user_id, problem=""):
        _, _, _, low, high, hint = NUMBERS[name]
        label = self.tr("batch_size") if name == "batch_size" else name
        self.asking = name, user_id
        self.send_room(
            SETTINGS,
            {
                "text": "\n".join(
                    filter(
                        None,
                        (
                            problem,
                            self.tr(
                                "ask_number", name=label, low=low, high=high, hint=hint
                            ),
                        ),
                    )
                ),
                "reply_markup": force_reply(placeholder=f"{low}–{high}"),
            },
        )

    def handle_settings(self, text, user_id):
        if self.asking is None:
            self.show_settings()
            return
        name, requester = self.asking
        if requester != user_id:
            return
        self.asking = None
        _, widget, kind, low, high, _ = NUMBERS[name]
        try:
            value = kind(text)
        except ValueError:
            value = None
        if value is None or not low <= value <= high:
            self.ask(name, user_id, self.tr("bad_number"))
            return
        if not self.save_generation_settings(**{widget: value}):
            self.show_settings(self.tr("settings_save_failed"))
            return
        label = self.tr("batch_size") if name == "batch_size" else name
        self.show_settings(self.tr("number_saved", name=label, value=value))

    # negative 房間

    def get_default_negative(self, workflow=None, *, thread_id=None):
        overrides = self.topic_overrides(thread_id)
        if "negative" in overrides:
            return overrides["negative"]
        if self.default_negative is not None:
            return self.default_negative
        if workflow is None:
            workflow = load_workflow()
        return get_widget(prompt_node(workflow, "negative"), "text")

    def show_negative(self, title="negative", *, menu=None):
        text = self.get_default_negative()
        fields = {
            "parse_mode": "HTML",
            "text": f"{self.tr(title)} ({self.tr('copy')})\n<code>{html.escape(text) or self.tr('none')}</code>\n\n"
            f"{self.tr('negative_edit')}",
            "reply_markup": {
                "inline_keyboard": [[button(self.tr("negative_show"), "negative:show")]]
            },
        }
        if menu is None:
            self.send_room(NEGATIVE, fields)
        else:
            update_menu(
                self.api,
                telegram_request,
                {**target(menu), **fields},
                menu["message_id"],
            )

    def handle_negative(self, text):
        negative = "" if text == "-" else tidy_prompt(text)
        try:
            self.save_rooms(default_negative=negative)
        except OSError as error:
            logging.warning(
                "Could not save the default negative prompt for chat %s (%s)",
                self.chat_id,
                type(error).__name__,
            )
            self.show_negative("negative_save_failed")
        else:
            self.default_negative = negative
            self.show_negative("negative_saved")

    # wd tagger 房間

    def tagging_threshold(self):
        if "tag_threshold" in self.generation_settings:
            return self.generation_settings["tag_threshold"]
        threshold = get_threshold()
        if self.initialized:
            self.save_generation_settings(tag_threshold=threshold)
        return threshold

    def threshold_view(self, note="threshold"):
        current = self.tagging_threshold()
        text = f"{self.tr(note)}\n{self.tr('current', value=f'{current:g}')}\n\n{self.tr('threshold_help')}"
        buttons = [
            button(value, f"threshold:{value}", float(value) == current)
            for value in THRESHOLDS
        ]
        return text, rows(buttons, 3)

    def show_threshold(self, *note):
        text, keyboard = self.threshold_view(*note)
        self.send_room(
            TAGGER, {"text": text, "reply_markup": {"inline_keyboard": keyboard}}
        )

    def handle_threshold(self, text):
        try:
            value = float(text)
        except ValueError:
            value = None
        if value is None or not 0.05 <= value <= 1:
            self.show_threshold("threshold_range")
            return
        saved = self.save_generation_settings(tag_threshold=value)
        self.show_threshold("threshold_saved" if saved else "settings_save_failed")

    # bot status 房間

    def status_view(self):
        queue, jobs = comfy_queue(), self.idle.pending()
        if queue is None:
            text = self.tr("booting" if self.booting or jobs else "offline")
        elif queue or jobs:
            text = self.tr("busy", jobs=jobs)
        elif not self.idle.shows_stop_time():
            text = self.tr("external")
        else:
            closing = time.localtime(
                time.time() + self.idle.deadline - time.monotonic()
            )
            text = self.tr("idle", time=time.strftime("%H:%M", closing))
        return text, [
            [
                button(self.tr("power_on"), "power:on"),
                button(self.tr("power_off"), "power:off"),
            ],
            [button(self.tr("refresh"), "power:refresh")],
        ]

    def show_status(self):
        with self.status_lock:
            text, keyboard = self.status_view()
            sent = self.send_room(
                STATUS, {"text": text, "reply_markup": {"inline_keyboard": keyboard}}
            )
            self.rooms[STATUS]["panel"] = sent["message_id"]
            self.save_rooms()
            self.status_text = text

    def refresh_status(self):
        """狀態有變才改寫看板，不另外發訊息。"""
        with self.status_lock:
            panel = self.rooms.get(STATUS, {}).get("panel")
            text, keyboard = self.status_view()
            if panel and text != self.status_text:
                self.edit(panel, text, keyboard)
                self.status_text = text

    def launch_entry(self):
        return button(self.tr("launch_title"), f"launch:{self.chat_id:x}:menu")

    def launch_view(self, error=None):
        try:
            selected = load_profile(state.COMFY_PROFILE)
        except LaunchError as problem:
            selected = None
            error = error or str(problem)
        choices = host_profiles(platform.system(), platform.machine())
        title = self.tr("launch_help")
        if selected not in choices and selected is not None:
            error = error or "launch_profile_mismatch"
        if error:
            title = self.tr(error) + "\n\n" + title
        keyboard = rows(
            [
                button(
                    self.tr(PROFILE_LABELS[value]),
                    f"launch:{self.chat_id:x}:{value}",
                    value == selected,
                )
                for value in choices
            ],
            2,
        )
        keyboard.append([button(self.tr("power_on"), "power:on")])
        return title, keyboard

    def handle_launch_profile(self, query, data):
        scope, _, value = data.partition(":")
        if scope != f"{self.chat_id:x}" or not self.tuning.own_message(
            query["message"]
        ):
            return
        if not self.is_admin(query["from"].get("id")):
            return
        error = None
        if value in host_profiles(platform.system(), platform.machine()):
            try:
                save_profile(state.COMFY_PROFILE, value)
            except OSError:
                error = "launch_save_failed"
        elif value != "menu":
            return
        self.edit(query["message"]["message_id"], *self.launch_view(error))

    def boot(self):
        try:
            ensure_comfy()
            self.send_room(STATUS, {"text": self.tr("launch_ready")})
        except ComfyError as error:
            self.send_room(STATUS, {"text": self.tr(str(error))})
        except Exception as error:  # 執行緒內的例外不記錄就會消失
            logging.error("Startup failed (%s): %s", type(error).__name__, error)
        finally:
            self.booting = False

    def handle_power(self, value):
        if value == "on" and comfy_queue() is None and not self.booting:
            self.booting = True
            self.idle.jobs.append(self.renderer.submit(self.boot))
        elif value == "off":
            pending, busy = self.idle.pending(), comfy_queue()
            if busy is not None:
                try:
                    stop_comfy(pending or busy)
                except ComfyError as error:
                    self.send_room(STATUS, {"text": self.tr(str(error))})
            elif pending:
                self.send_room(STATUS, {"text": self.tr("stop_busy")})
        self.status_text = None
        self.refresh_status()

    # 其他房間：生圖

    def prepare_render(self, workflow):
        prompt_enabled = self.generation_settings.get("content_filter_enabled", False)
        output_enabled = self.filter_output_enabled()
        if prompt_enabled is False and output_enabled is False:
            return self.render_and_reply
        terms = self.generation_settings.get("content_filter_terms")
        if (
            type(prompt_enabled) is not bool
            or type(output_enabled) is not bool
            or not isinstance(terms, list)
            or not terms
            or not all(
                isinstance(term, str) and term and term == normalize_term(term)
                for term in terms
            )
        ):
            raise ComfyError("filter_unavailable")
        threshold, outputs, prompts = None, frozenset(), []
        try:
            if prompt_enabled:
                forced = [text for text in self.forced_layers()["positive"] if text]
                prompts = settle_bot_prompts(workflow, forced)
            if output_enabled:
                _, outputs = positive_prompts(workflow)
                if not state.TAG_WORKFLOW.is_file():
                    raise ComfyError("filter_unavailable")
                threshold = self.tagging_threshold()
                if type(threshold) not in (int, float) or not 0.05 <= threshold <= 1:
                    raise ComfyError("filter_unavailable")
        except (
            ImportError,
            OSError,
            AttributeError,
            KeyError,
            IndexError,
            RuntimeError,
            StopIteration,
            TypeError,
            ValueError,
        ):
            raise ComfyError("filter_unavailable") from None
        policy = ContentFilter.from_terms(terms, threshold, outputs)
        if any(policy.matches(prompt) for prompt in prompts):
            raise ComfyError("filter_prompt_blocked")
        return (
            partial(self.render_and_reply, content_filter=policy)
            if output_enabled
            else self.render_and_reply
        )

    def queue_render(
        self,
        reply,
        workflow,
        *,
        fresh_prompt=False,
        negative=None,
        verified_positive=(),
        spoiler=False,
        owner=None,
    ):
        """Queue a job. The image is also hidden if the current default says so."""
        template = workflow if "nodes" in workflow else None
        if negative is None:
            negative = tidy_prompt(
                self.get_default_negative(
                    template, thread_id=reply.get("message_thread_id")
                )
            )
        proven = ("positive", "negative") if fresh_prompt else ("negative",)
        apply_group_prompts(
            workflow,
            negative,
            self.forced_layers(),
            record_base=proven,
            verified_positive=verified_positive,
        )
        try:
            job = self.prepare_render(workflow)
        except ComfyError as error:
            self.tuning.send(reply, str(error))
            return False
        spoiler = spoiler or self.spoiler_default(reply.get("message_thread_id"))
        self.queue_image_reply(
            reply,
            workflow,
            job,
            spoiler=spoiler,
            owner=owner,
        )
        return True

    def queue_image_reply(self, reply, workflow, job, *, spoiler=False, **submission):
        preferred, _ = self.upscale_selection(reply.get("message_thread_id"))
        if preferred or dynamic_upscaler(workflow) or host_upscaler():
            job = partial(job, can_upscale=True)
        self.queue_job(reply, job, workflow, spoiler=spoiler, **submission)

    def queue_job(self, reply, job, argument, **submission):
        waiting = self.idle.pending()
        text = self.tr("waiting", count=waiting) if waiting else self.tr("received")
        progress = Progress(self.api, reply, text, self.tr, **submission)
        future = self.renderer.submit(job, reply, argument, progress)
        self.idle.jobs.append(future)
        self.forget_jobs()
        # Without a progress message there is nothing to press, but the job still ends.
        self.running[progress.message_id or progress] = future, progress

    def forget_jobs(self):
        """Forget ended jobs, but keep them long enough for a press on its way."""
        recent = time.monotonic() - KEEP_SECONDS
        for key, (future, progress) in list(self.running.items()):
            if future.done() and (progress.closed or 0) <= recent:
                del self.running[key]
                if progress.cover is not None:
                    self.covers.end_job(progress.cover)

    def controls_job(self, owner, user_id):
        """The submitter and current group administrators control a job."""
        return (owner is not None and owner == user_id) or self.is_admin(user_id)

    def handle_cover(self, query, value):
        """Hide or show a job's images, or one photo that was already sent."""
        message = query["message"]
        user_id = query["from"].get("id")
        covered = value.partition(":")[0] == "on"
        self.forget_jobs()
        _, progress = self.running.get(message["message_id"], (None, None))
        notice = None
        if message.get("photo"):
            if not self.tuning.own_message(message) or not self.controls_job(
                cover_owner(message), user_id
            ):
                notice = "cover_denied"
            else:
                self.covers.set_photo(self, message, covered)
                notice = "cover_photo_on" if covered else "cover_photo_off"
        elif progress is None or progress.cover is None:
            notice = "finished"
        elif not self.controls_job(progress.owner, user_id):
            notice = "cover_denied"
        else:
            self.covers.set_job(self, progress, covered)
            notice = "cover_on" if covered else "cover_off"
        answer = {"callback_query_id": query["id"]}
        if notice:
            answer["text"] = self.tr(notice)
        try:
            telegram_request(self.api, "answerCallbackQuery", answer, timeout=5)
        except OSError:
            pass  # The change is recorded, whether or not the press is answered.

    def cancel_denied(self, message_id, user_id):
        future, progress = self.running.get(message_id, (None, None))
        if future is None or future.done():
            return False
        return not self.controls_job(progress.owner, user_id)

    def cancel(self, message_id):
        future, progress = self.running.get(message_id, (None, None))
        if future is None or future.done():
            self.edit(message_id, self.tr("finished"), [])
        elif progress.sending:
            return  # The images are on their way.
        elif future.cancel():  # 還在排隊
            progress.closed = time.monotonic()  # Skip waiting button updates.
            progress.show(self.tr("cancelled"), final=True)
        else:
            progress.cancel()

    def note_topic_name(self, message):
        """Remember a topic's name. Bots can only see it in the messages they get."""
        thread_id = message.get("message_thread_id")
        first = message.get("reply_to_message") or {}
        change = (
            message.get("forum_topic_edited")
            or message.get("forum_topic_created")
            or (thread_id not in self.topic_names and first.get("forum_topic_created"))
        )
        name = change.get("name") if change else None
        if (
            not isinstance(name, str)
            or not positive_id(thread_id)
            or thread_id in self.topic_sessions.sessions
            or self.topic_names.get(thread_id) == name
        ):
            return
        self.topic_names[thread_id] = name
        try:
            self.save_rooms()
        except OSError as error:
            logging.warning("Could not save a topic name (%s)", type(error).__name__)

    def output_folder(self, reply):
        """Return the folder for images of the topic that asked for them."""
        thread_id = reply.get("message_thread_id")

        def group_name():
            try:
                chat = telegram_request(
                    self.api, "getChat", {"chat_id": self.chat_id}, timeout=5
                )
                return str(chat["result"]["title"])
            except (HTTPException, KeyError, OSError, TypeError, ValueError):
                return self.tr("output_group")

        def topic_name():
            if topic_number(thread_id) == 1:
                return "General"
            return self.topic_names.get(thread_id) or self.tr("output_topic")

        try:
            return topic_folder(
                state.OUTPUT, self.chat_id, thread_id, group_name, topic_name
            )
        except OSError:
            raise ComfyError("output_link") from None

    def image_file(self, message, name, *, strict=False):
        """Find the image that a button on this message names."""
        if not name.startswith("@"):
            return output_file(name, strict=strict)
        # A forwarded photo would point to another image with the same number.
        if not self.tuning.own_message(message):
            return None
        return output_file(
            name.removeprefix("@"),
            topic=(
                group_number(self.chat_id),
                topic_number(message.get("message_thread_id")),
            ),
            strict=strict,
        )

    def handle_image(self, action, message, path, user_id=None):
        reply = reply_target(message)
        if path is None:
            telegram_request(
                self.api, "sendMessage", {**reply, "text": self.tr("image_missing")}
            )
        elif action == "original":
            # 傳檔會重試等待，放到背景才不會卡住其他按鈕
            self.transfer_file(self.reply_original, reply, path)
        else:
            graph, verified, tuned = load_graph_with_base(path)
            spoiler = message.get("has_media_spoiler") is True
            model, _ = self.upscale_selection(reply.get("message_thread_id"))
            if action == "hires":
                negatives = (
                    {
                        verified.get(graph[key]["inputs"]["negative"][0])
                        for key in graph_nodes(graph, "KSampler")
                    }
                    if tuned
                    else set()
                )
                try:
                    if not model:
                        template = load_workflow()
                        if str(HIRES_SWITCH) in graph:
                            restore_hires_upscalers(graph, template)
                        else:
                            model = dynamic_upscaler(template)
                            if not model:
                                raise ComfyError("upscale_model_choose")
                    workflow = add_hires(graph, path, model)
                except (
                    ComfyError,
                    LookupError,
                    StopIteration,
                    TypeError,
                    ValueError,
                ) as error:
                    known = isinstance(error, ComfyError)
                    text = self.tr(str(error) if known else "workflow_failed")
                    telegram_request(self.api, "sendMessage", {**reply, "text": text})
                    return
                self.queue_render(
                    reply,
                    workflow,
                    negative=negatives.pop() if len(negatives) == 1 else None,
                    verified_positive=verified,
                    spoiler=spoiler,
                    owner=user_id,
                )
            else:
                try:
                    use_current_upscalers(graph, model)
                except ComfyError as error:
                    text = self.tr(str(error))
                    telegram_request(self.api, "sendMessage", {**reply, "text": text})
                    return
                for _ in range(4 if action == "again4" else 1):
                    if (
                        self.queue_render(
                            reply,
                            reroll(deepcopy(graph)),
                            verified_positive=verified,
                            spoiler=spoiler,
                            owner=user_id,
                        )
                        is False
                    ):
                        break

    def reply_original(self, reply, path):
        try:
            send_original(self.api, reply, path)
        except OSError as error:
            logging.error(
                "Could not send the original image (%s)",
                getattr(error, "code", type(error).__name__),
            )

    def render_and_reply(
        self, reply, workflow, progress, *, can_upscale=False, content_filter=None
    ):
        def work():
            start_comfy(progress)
            code = place_images(workflow, self.output_folder(reply))
            images = render(workflow, progress)
            if content_filter is not None:
                for image, output_ref in images:
                    if (
                        output_ref is None
                        or output_ref[0] not in content_filter.outputs
                    ):
                        return self.tr("filter_unavailable")
                    progress.check()
                    progress.show(self.tr("filter_checking"))
                    try:
                        tags = tag_image(
                            f"{render_image_name(image)} [{image['type']}]",
                            content_filter.threshold,
                            progress,
                        )
                    except Cancelled:
                        raise
                    except Exception as error:
                        logging.warning(
                            "Output content check failed (%s)", type(error).__name__
                        )
                        return self.tr("filter_unavailable")
                    if content_filter.matches(tags):
                        return self.tr("filter_image_blocked")
            sent = unavailable = 0
            for image, output_ref in images:
                try:
                    content = fetch_render_image(image, progress)
                except ComfyError:
                    unavailable += 1
                    logging.warning("Could not retrieve a ComfyUI image")
                    continue
                path = matching_render_path(image, content)
                can_attach = code is not None
                if path is not None and can_attach:
                    output = state.OUTPUT
                    tagged = IMAGE_CODE.search(path.name)
                    try:
                        can_attach = (
                            path.is_relative_to(output)
                            and write_location(
                                output,
                                state.DATA / LOCATION_RECORD,
                                tagged[1] if tagged else "",
                            )
                            and state.OUTPUT == output
                        )
                    except (OSError, ValueError) as error:
                        can_attach = False
                        logging.warning(
                            "Could not confirm the image location (%s)",
                            type(error).__name__,
                        )
                if not can_attach:
                    path = None
                try:
                    message, covered = send_photo(
                        self.api,
                        reply,
                        path,
                        self.tr,
                        output_ref,
                        image_bytes=content,
                        progress=progress,
                        can_upscale=can_upscale,
                        cover=progress.cover,
                        owner=progress.owner,
                    )
                except ComfyError:
                    unavailable += 1
                    logging.warning("ComfyUI returned an invalid image")
                except (HTTPException, OSError, ValueError) as error:
                    logging.error(
                        "Telegram photo delivery failed (%s)",
                        getattr(error, "code", type(error).__name__),
                    )
                else:
                    sent += 1
                    self.covers.add_photo(self, message, progress.cover, covered)
                    if (
                        image["type"] == "output"
                        and path is None
                        and not self.image_buttons_notice
                    ):
                        try:
                            telegram_request(
                                self.api,
                                "sendMessage",
                                {
                                    **reply,
                                    "text": self.tr(
                                        "image_buttons_unavailable"
                                        if can_attach
                                        else "image_location_unknown"
                                    ),
                                },
                            )
                        except (HTTPException, OSError):
                            logging.warning(
                                "Could not send the missing image buttons notice"
                            )
                        else:
                            self.image_buttons_notice = True
                finally:
                    del content
            if not sent:
                return self.tr(
                    "image_retrieve_failed" if unavailable else "telegram_failed"
                )
            if sent < len(images):
                return self.tr("telegram_partial", sent=sent, total=len(images))

        self.finish(work, reply, progress)

    def describe_and_reply(self, reply, request, progress):
        def work():
            file_id, threshold = request
            text = describe(download(self.api, file_id), threshold, progress)
            telegram_request(
                self.api,
                "sendMessage",
                {
                    **reply,
                    "parse_mode": "HTML",
                    "text": f"{self.tr('image_prompt')} ({self.tr('copy')})\n<code>{html.escape(text) or self.tr('no_tags')}</code>",
                },
            )

        self.finish(work, reply, progress)

    def finish(self, work, reply, progress):
        try:
            notice = work()
            if notice:
                progress.show(notice, final=True)
                return
            progress.close()
            logging.info(
                "Replied to Telegram message %s",
                reply["reply_parameters"]["message_id"],
            )
        except Cancelled:
            progress.show(self.tr("cancelled"), final=True)
        except ComfyError as error:
            text = self.tr(str(error), **error.values)
            progress.show(f"❌ {text}", final=True)
        except HTTPError as error:
            logging.error("Telegram upload failed (HTTP %s)", error.code)
            progress.show(self.tr("telegram_failed"), final=True)
        except Exception as error:  # 執行緒內的例外不記錄就會消失
            logging.error("Job failed (%s)", type(error).__name__)
            progress.show(self.tr("job_failed"), final=True)

    @staticmethod
    def image_id(message):
        if message.get("photo"):
            return message["photo"][-1]["file_id"]  # 最後一個是最大的
        document = message.get("document", {})
        return (
            document["file_id"]
            if document.get("mime_type", "").startswith("image/")
            else None
        )

    def send_start_panel(self, message):
        heading, keyboard = self.language_view()
        if not message.get("sender_chat") and self.is_admin(
            message.get("from", {}).get("id")
        ):
            keyboard.append([self.launch_entry()])
        reply = start_reply(message)
        if "reply_parameters" in reply:
            reply["reply_parameters"]["allow_sending_without_reply"] = True
        sent = telegram_request(
            self.api,
            "sendMessage",
            {
                **reply,
                "text": heading,
                "reply_markup": {"inline_keyboard": keyboard},
            },
        )["result"]
        if self.room_of(message) == SETTINGS:
            self.remember(sent["message_id"])
        try:
            self.save_rooms(start_panel_pending=False)
        except OSError as error:
            logging.warning(
                "Could not save start panel delivery (%s)", type(error).__name__
            )
        else:
            self.start_panel_pending = False

    def handle_message(self, message, command, *, start_progress_id=None):
        user_id = message.get("from", {}).get("id")
        text, image = message.get("text", "").strip(), self.image_id(message)
        thread_id = message.get("message_thread_id")
        if not (text or image):
            return
        reply = start_reply(message) if command == "/start" else reply_target(message)
        if text and self.handle_filter_input(message, text, reply):
            return
        if command == "/tune":
            self.tuning.open(
                message.get("reply_to_message") or {},
                {} if message.get("sender_chat") else message.get("from") or {},
                reply,
                ("message", message["message_id"]),
            )
            return
        if text and self.tuning.handle_input(message, text, reply):
            return
        if command == "/start" and self.initialized:
            if self.start_panel_pending:
                self.send_start_panel(message)
                return
            fields = {"text": self.tr("already_started")}
            if not message.get("sender_chat") and self.is_admin(user_id):
                fields["reply_markup"] = {"inline_keyboard": [[self.launch_entry()]]}
            telegram_request(
                self.api,
                "sendMessage",
                {**reply, **fields},
            )
            return
        room = self.room_of(message)
        if room == SETTINGS and image:
            try:
                telegram_request(
                    self.api,
                    "deleteMessage",
                    {"chat_id": self.chat_id, "message_id": message["message_id"]},
                    timeout=5,
                )
            except OSError as error:
                logging.warning(
                    "Could not delete image in settings (%s)", type(error).__name__
                )
            return
        writing_settings = (
            not image
            and not command
            and (
                room == NEGATIVE
                or (room == TAGGER and tag_workflow_configured())
                or (
                    room == SETTINGS
                    and self.asking is not None
                    and self.asking[1] == user_id
                )
            )
        )
        if writing_settings and not self.is_message_admin(message):
            return
        if room == SETTINGS:
            self.remember(message["message_id"])
        try:
            if command == "/topic_settings":
                self.show_topic_settings(message, reply)
                return
            if self.handle_topic_input(message, text, reply):
                return
            if image:
                if not tag_workflow_configured():
                    telegram_request(
                        self.api,
                        "sendMessage",
                        {**reply, "text": self.tr("tagger_disabled")},
                    )
                elif room not in (None, TAGGER):
                    telegram_request(
                        self.api,
                        "sendMessage",
                        {**reply, "text": self.tr("image_topic")},
                    )
                else:
                    self.queue_job(
                        reply,
                        self.describe_and_reply,
                        (image, self.tagging_threshold()),
                        owner=submitter_id(message),
                    )
            elif command:
                fields = {"text": self.tr("help")}
                if command == "/start" or (
                    command == "/settings"
                    and TAGGER not in self.rooms
                    and tag_workflow_configured()
                ):
                    try:
                        self.open_rooms()
                    except HTTPError as error:
                        if error.code not in (400, 403):
                            raise
                        telegram_request(
                            self.api,
                            "sendMessage",
                            {**reply, "text": self.tr("topic_permission")},
                        )
                        return
                if command == "/start":
                    if not self.initialize_generation_settings(
                        activate=True, start_progress_id=start_progress_id
                    ):
                        telegram_request(
                            self.api,
                            "sendMessage",
                            {**reply, "text": self.tr("settings_save_failed")},
                        )
                        return
                    self.note_topic_name(message)
                    self.send_start_panel(message)
                    return
                elif command == "/settings":
                    if self.asking is not None and self.asking[1] == user_id:
                        self.asking = None
                    if room == SETTINGS and self.asking is None:
                        self.show_settings()
                        return
                    heading, keyboard = self.settings_view()
                    fields = {
                        "text": heading,
                        "reply_markup": {"inline_keyboard": keyboard},
                    }
                sent = telegram_request(self.api, "sendMessage", {**reply, **fields})[
                    "result"
                ]
                if room == SETTINGS:
                    self.remember(sent["message_id"])
            elif room == SETTINGS:
                self.handle_settings(text, user_id)
            elif room == NEGATIVE:
                self.handle_negative(text)
            elif room == TAGGER and tag_workflow_configured():
                self.handle_threshold(text)
            elif room == STATUS:
                self.show_status()
            else:
                self.queue_render(
                    reply,
                    build_workflow(self.generation_workflow(thread_id), text),
                    fresh_prompt=True,
                    owner=submitter_id(message),
                )
        except (
            FileNotFoundError,
            KeyError,
            IndexError,
            StopIteration,
            TypeError,
            ValueError,
        ) as error:
            logging.error("Could not handle message (%s)", type(error).__name__)
            telegram_request(
                self.api, "sendMessage", {**reply, "text": self.tr("workflow_failed")}
            )

    def handle_callback(self, query):
        message = query["message"]
        data = query.get("data", "")
        keyboard = message.get("reply_markup", {}).get("inline_keyboard", [])
        present = any(
            button.get("callback_data") == data for row in keyboard for button in row
        )
        action, _, value = data.partition(":")
        session = self.topic_sessions.sessions.get(message.get("message_thread_id"))
        if (
            present
            and session is not None
            and session.source_image is not None
            and action == "u"
        ):
            self.tuning.callback(query, value, session)
            return
        if present and session is None and action == "tune":
            self.tuning.answer(query)
            reply = reply_target(message)
            self.tuning.open(message, query["from"], reply, ("callback", query["id"]))
            return
        if present and session is None and action == "cover":
            self.handle_cover(query, value)
            return
        answer = {"callback_query_id": query["id"]}
        if action == "cover" and message.get("date") == 0:
            # Telegram no longer lets the bot read or change this message.
            answer["text"] = self.tr("cover_failed")
        denied = (
            present
            and action == "cancel"
            and self.cancel_denied(message["message_id"], query["from"].get("id"))
        )
        if denied:
            answer["text"] = self.tr("cancel_denied")
        try:
            telegram_request(self.api, "answerCallbackQuery", answer)
        except HTTPError:
            pass  # 按鈕按下太久才處理，Telegram 不再接受回應，動作照做
        if not present or denied:
            return
        if session is not None:
            if action == "s" and session.source_image is None:
                self.handle_topic_callback(query, value, session)
            return
        if action == "t":
            self.handle_topic_callback(query, value)
            return
        if action == "launch":
            self.handle_launch_profile(query, value)
            return
        if action == "filter":
            self.handle_filter_callback(query, value)
            return
        if (action, value) == ("menu", "main") and any(
            entry.get("callback_data") == f"filter:{self.chat_id:x}:edit"
            for row in keyboard
            for entry in row
        ):
            self.handle_filter_callback(query, f"{self.chat_id:x}:back")
            return
        changes_settings = action in (
            "ask",
            "model",
            "sampler",
            "size",
            "scale",
            "direct",
            "spoiler",
            "um",
            "threshold",
        ) or (action == "power" and value in ("on", "off"))
        if changes_settings and not self.is_admin(query["from"].get("id")):
            return
        if self.room_of(message) == SETTINGS:
            self.remember(message["message_id"])  # 改版前送出的選單也一併納入清除
        if action in ("original", "again", "again4", "hires"):
            try:
                path = self.image_file(message, value, strict=True)
            except ComfyError as error:
                telegram_request(
                    self.api,
                    "sendMessage",
                    {**reply_target(message), "text": self.tr(str(error))},
                )
            else:
                self.handle_image(action, message, path, query["from"].get("id"))
        elif action == "cancel":
            self.cancel(message["message_id"])
        elif action == "ask" and value in NUMBERS:
            self.ask(value, query["from"]["id"])
        elif action == "negative":
            self.show_negative(menu=message)
        elif (
            action == "threshold" and value in THRESHOLDS and tag_workflow_configured()
        ):
            saved = self.save_generation_settings(tag_threshold=float(value))
            self.edit(
                message["message_id"],
                *self.threshold_view("threshold" if saved else "settings_save_failed"),
            )
        elif action == "power":
            self.handle_power(value)
        elif action == "lang":
            settings = value.startswith("settings:")
            language = value.removeprefix("settings:")
            if language not in LANGUAGES:
                return
            changed = language != self.language
            self.language = language
            self.save_rooms()
            if settings:
                heading, keyboard = self.settings_view()
            else:
                _, keyboard = self.language_view()
                heading = self.tr("help")
                if self.is_admin(query["from"].get("id")):
                    keyboard.append([self.launch_entry()])
            self.edit(
                message["message_id"],
                self.tr("language_saved") + "\n\n" + heading,
                keyboard,
            )
            if changed:
                self.refresh_commands()
        elif action == "um":
            if not self.tuning.own_message(message):
                return
            if value == "inherit":
                name = None
            elif not (name := selected_upscaler(value)):
                heading, keyboard = self.settings_view("upscale")
                self.edit(
                    message["message_id"],
                    self.tr("upscale_model_missing") + "\n\n" + heading,
                    keyboard,
                )
                return
            saved = self.save_generation_settings(upscale_model=name)
            heading, keyboard = self.settings_view("upscale")
            if not saved:
                heading = self.tr("settings_save_failed") + "\n\n" + heading
            self.edit(message["message_id"], heading, keyboard)
        elif action == "menu" and value == "language":
            self.edit(message["message_id"], *self.language_view(from_settings=True))
        elif action in (
            "menu",
            "model",
            "sampler",
            "size",
            "scale",
            "direct",
            "spoiler",
        ):
            if action != "menu":
                self.asking = None
                if action == "model":
                    name = checkpoints().get(value)
                    if name is None:  # 選單開著時檔案被刪掉
                        self.edit(message["message_id"], *self.settings_view("model"))
                        return
                    changes = {"ckpt_name": name}
                elif action == "sampler":
                    changes = {"sampler_name": value}
                elif action == "direct":
                    changes = {"direct": value == "on"}
                elif action == "spoiler":
                    changes = {"spoiler": value == "on"}
                else:
                    workflow = self.generation_workflow()
                    if action == "size":
                        width, height = map(int, value.split("x"))
                        scale = get_scale(workflow)
                    else:
                        width, height, _, _ = workflow_size(workflow)
                        scale = float(value)
                    set_size(workflow, width, height, scale)
                    changes = {"size": workflow_size(workflow)}
                if not self.save_generation_settings(**changes):
                    heading, keyboard = self.settings_view()
                    self.edit(
                        message["message_id"],
                        f"{self.tr('settings_save_failed')}\n\n{heading}",
                        keyboard,
                    )
                    return
            self.edit(
                message["message_id"],
                *self.settings_view(value if action == "menu" else "main"),
            )


class PrivatePromptSettings:
    def __init__(self, api, groups, shared, is_owner, *, registration=None):
        self.api = api
        self.groups = groups
        self.shared = shared
        self.is_owner = is_owner
        self.registration = registration
        self.languages = registration.languages if registration is not None else None
        self.pending = {}
        self.menu = PrivateMenu(api, telegram_request)
        self.group_join = None

    def send(self, user_id, text, reply_markup=None):
        return self.menu.send(user_id, text, reply_markup)

    def authorized_group(self, chat_id, user_id):
        if chat_id == "all":
            return self.shared if self.is_owner(user_id) else None
        group = self.groups.get(chat_id)
        if group is None or not group.initialized:
            return
        try:
            if group.is_admin(user_id):
                return group
        except (HTTPException, KeyError, TypeError, ValueError):
            logging.warning(
                "Could not verify prompt settings access to chat %s", chat_id
            )

    def cancel_input(self, user_id):
        self.pending.pop(user_id, None)
        self.menu.clean_input(user_id)

    def show_menu(self, user_id, tr, text, reply_markup=None, **options):
        if self.languages and self.languages.unsaved_for(user_id):
            text = f"{tr('owner_language_unsaved')}\n\n{text}"
        self.menu.show(user_id, text, reply_markup, **options)

    def show_picker(
        self, user_id, language, *, first=False, message_id=None, onboarding=False
    ):
        self.cancel_input(user_id)
        title, rows = picker(language, first=first)
        if self.group_join and self.is_owner(user_id):
            tr = partial(translate, language)
            rows.extend(self.group_join.buttons(tr))
            if onboarding:
                title += f"\n\n{tr('group_join_next')}"
        self.show_menu(
            user_id,
            partial(translate, language),
            title,
            {"inline_keyboard": rows},
            message_id=message_id,
            replace_old=True,
        )

    def registered(self, user_id, language, chosen):
        if chosen:
            self.show_groups(user_id, language)
        else:
            self.show_picker(user_id, language, onboarding=True)

    def show_groups(
        self,
        user_id,
        language,
        *,
        message_id=None,
        first=False,
    ):
        self.cancel_input(user_id)
        keyboard = []
        tr = partial(translate, language)
        owner = self.is_owner(user_id)
        linking = self.registration is not None and self.registration.owner is None
        if (
            first
            and self.languages
            and (owner or linking)
            and self.languages.selected(user_id) is None
        ):
            self.show_picker(user_id, language, first=True, message_id=message_id)
            return
        if owner:
            keyboard.append([button(tr("forced_all_manage"), "force:group:all")])
        has_manageable_group = False
        for chat_id in self.groups:
            if self.authorized_group(chat_id, user_id) is None:
                continue
            try:
                chat = telegram_request(
                    self.api, "getChat", {"chat_id": chat_id}, timeout=5
                )
                title = chat["result"]["title"]
            except (HTTPException, KeyError, OSError, TypeError, ValueError):
                title = str(chat_id)
            has_manageable_group = True
            label = f"{title} ({chat_id})" if title != str(chat_id) else title
            keyboard.append([button(label, f"force:group:{chat_id}")])
        key = "forced_groups" if keyboard else "forced_no_groups"
        text = translate(language, key)
        if linking:
            key = (
                "owner_language_link"
                if self.registration.available
                else "owner_language_host"
            )
            instructions = translate(language, key)
            text = f"{instructions}\n\n{text}" if keyboard else instructions
        if owner and self.group_join:
            keyboard.extend(self.group_join.buttons(tr))
            if not has_manageable_group:
                text = tr("group_join_next")
        if self.languages and (owner or linking):
            keyboard.append(language_row(language))
        self.show_menu(
            user_id,
            tr,
            text,
            {"inline_keyboard": keyboard},
            message_id=message_id,
            replace_old=bool(self.languages and (owner or linking)),
        )

    def show_group(
        self,
        user_id,
        chat_id,
        group,
        tr,
        notice=None,
        *,
        message_id=None,
        saved_side=None,
    ):
        text = group.forced_title(tr)
        if group is not self.shared and any(
            map(self.shared.prompt, self.shared.DEFAULTS)
        ):
            text += f"\n{tr('forced_shared_note')}"
        if notice:
            text = f"{tr(notice)}\n\n{text}"
        if saved_side:
            prompt = group.prompt(saved_side) or tr("none")
            text += f"\n\n{tr(f'forced_{saved_side}')}: "
            text += prompt if len(prompt) <= 1000 else prompt[:999] + "…"
        keyboard = [
            [button(tr(f"forced_{side}"), f"force:{side}:{chat_id}")]
            for side in ("positive", "negative")
        ]
        keyboard.append([button(tr("back"), "force:groups")])
        self.show_menu(
            user_id, tr, text, {"inline_keyboard": keyboard}, message_id=message_id
        )

    def handle_callback(self, user_id, query, language, tr):
        data = query.get("data", "")
        if not data.startswith(("force:", OWNER_LANGUAGE_CALLBACK)):
            return
        message_id = query["message"]["message_id"]
        try:
            telegram_request(
                self.api, "answerCallbackQuery", {"callback_query_id": query["id"]}
            )
        except OSError as error:
            if isinstance(error, HTTPError):
                error.close()
        if data.startswith(OWNER_LANGUAGE_CALLBACK):
            if self.languages is None or not self.languages.can_choose(user_id):
                return
            choice = data.removeprefix(OWNER_LANGUAGE_CALLBACK)
            message_id = self.menu.current.get(user_id, message_id)
            if choice == "choose":
                self.show_picker(user_id, language, message_id=message_id)
            elif self.languages.choose(user_id, choice):
                self.show_groups(user_id, choice, message_id=message_id)
            return
        if data == "force:groups":
            self.show_groups(user_id, language, message_id=message_id)
            return
        action, _, chat = data.removeprefix("force:").partition(":")
        if action not in ("group", "positive", "negative"):
            return
        if chat == "all":
            chat_id = chat
        elif chat.removeprefix("-").isdecimal():
            chat_id = int(chat)
        else:
            return
        self.cancel_input(user_id)
        group = self.authorized_group(chat_id, user_id)
        if group is None:
            self.show_menu(
                user_id,
                tr,
                tr("forced_denied"),
                message_id=message_id,
            )
            return
        self.show_group(user_id, chat_id, group, tr, message_id=message_id)
        if action == "group":
            return
        text = group.prompt(action) or tr("none")
        instructions = tr(f"forced_{action}_edit")
        try:
            for start in range(0, len(text), 2000):
                self.menu.send(user_id, text[start : start + 2000], temporary=True)
            prompt = self.menu.send(
                user_id,
                f"{group.forced_title(tr)}\n\n{instructions}",
                force_reply(),
                temporary=True,
            )
        except OSError:
            self.menu.clean_input(user_id)
            raise
        self.pending[user_id] = chat_id, action, prompt["message_id"]

    def handle_message(self, user_id, message, language, tr):
        text = message.get("text", "").strip()
        command, _, addressed = text.partition("@")
        username = self.registration.username if self.registration else None
        if command in ("/start", "/settings") and (
            not addressed or username and username.casefold() == addressed.casefold()
        ):
            had_keyboard = user_id in self.menu.keyboards
            if had_keyboard:
                self.menu.clean_input(user_id, reply_id=message["message_id"])
            self.show_groups(
                user_id,
                language,
                first=not had_keyboard,
                message_id=self.menu.current.get(user_id) if had_keyboard else None,
            )
            return
        pending = self.pending.get(user_id)
        if not text or pending is None:
            return
        chat_id, side, prompt_id = pending
        if message.get("reply_to_message", {}).get("message_id") != prompt_id:
            return
        group = self.authorized_group(chat_id, user_id)
        if group is None:
            self.cancel_input(user_id)
            self.show_menu(
                user_id,
                tr,
                tr("forced_denied"),
                message_id=self.menu.current.get(user_id),
            )
            return
        prompts = {
            **group.forced_prompts,
            # Remove comments first. Tidying joins lines, which would extend them.
            side: "" if text == "-" else tidy_prompt(PROMPT_COMMENT.sub("", text)),
        }
        try:
            group.save_forced_prompts(prompts)
        except (OSError, ValueError) as error:
            logging.warning(
                "Could not save forced prompts for chat %s (%s)",
                chat_id,
                type(error).__name__,
            )
            reason = (
                "forced_save_write_error"
                if isinstance(error, OSError)
                else "forced_save_text_error"
            )
            self.menu.send(
                user_id,
                f"{tr('forced_save_failed')}\n{tr(reason)}",
                temporary=True,
            )
            return
        self.pending.pop(user_id, None)
        self.show_group(
            user_id,
            chat_id,
            group,
            tr,
            "forced_saved",
            message_id=self.menu.current.get(user_id),
            saved_side=side,
        )
        self.menu.clean_input(user_id, reply_id=message["message_id"])

    def handle_update(self, update):
        query = update.get("callback_query")
        message = query.get("message") if query else update.get("message")
        if not message or message["chat"]["type"] != "private":
            return False
        if message.get("message_thread_id") is not None:
            return True
        sender = query if query else message
        user = sender.get("from", {})
        user_id = user.get("id")
        if (
            positive_id(user_id)
            and user_id == message["chat"]["id"]
            and not (user.get("is_bot") or message.get("sender_chat"))
        ):
            language = (
                self.languages.for_user(user)
                if self.languages
                else user_language(user.get("language_code"))
            )
            tr = partial(translate, language)
            if query:
                if self.group_join and self.group_join.private_callback(user, query):
                    self.pending.pop(user_id, None)
                    return True
                self.handle_callback(user_id, query, language, tr)
            else:
                self.handle_message(user_id, message, language, tr)
        return True


def handle_update(
    update, groups, create_group, api, username, bot_id=None, host_setup=None
):
    if "message" in update:
        message = update["message"]
        chat = message["chat"]
        if chat["type"] not in ("group", "supergroup"):
            return
        text = message.get("text", "").strip()
        parts = text.split(maxsplit=1)
        command, separator, addressed = (
            parts[0].partition("@") if text.startswith("/") else ("", "", "")
        )
        if separator and addressed.casefold() != username.casefold():
            return
        if command == "/chat":
            return
        chat_id = chat["id"]
        group = groups.get(chat_id)
        if not chat.get("is_forum"):
            if command == "/start":
                if group is None and host_setup is not None:
                    group = create_group(chat_id)
                if group is not None and host_setup is not None:
                    host_setup.prepare_group_language(group, submitter_id(message))
                hint = (
                    group.tr("enable_topics")
                    if group is not None
                    else translate(DEFAULT_LANGUAGE, "enable_topics")
                )
                telegram_request(
                    api,
                    "sendMessage",
                    {
                        **target(message),
                        "reply_parameters": {"message_id": message["message_id"]},
                        "text": hint,
                    },
                )
            return
        if group is None:
            if command != "/start":
                return
            group = create_group(chat_id)
        if not group.initialized:
            if command != "/start":
                return
            sender = message.get("from") or {}
            sender_chat = message.get("sender_chat")
            admin = (
                sender_chat.get("id") == chat_id
                if sender_chat is not None
                else group.admin_status(sender.get("id"))
            )
            if admin is not True:
                language = (
                    group.language
                    if group.rooms_file.exists()
                    else user_language(sender.get("language_code"))
                )
                key = (
                    "group_activation_try_again"
                    if admin is None
                    else "group_activation_denied"
                )
                telegram_request(
                    api,
                    "sendMessage",
                    {**reply_target(message), "text": translate(language, key)},
                )
                return
        group.bot_id = bot_id
        thread_id = message.get("message_thread_id")
        if group.is_unresolved_topic(thread_id):
            if command == "/topic_settings":
                telegram_request(
                    api,
                    "sendMessage",
                    {**target(message), "text": group.tr("topic_session_unavailable")},
                )
            return False
        if group.initialized:  # Nothing is stored before the host approves a group.
            group.note_topic_name(message)
        if (session := group.topic_sessions.sessions.get(thread_id)) is not None:
            if text and not command:
                reply = reply_target(message)
                if session.source_image is None:
                    group.handle_topic_input(message, text, reply, session)
                else:
                    group.tuning.handle_input(message, text, reply, session)
            return False
        if (
            host_setup is not None
            and command == "/start"
            and (
                not group.initialized
                or group.start_panel_pending
                or not comfy_configured()
            )
        ):
            host_setup.begin(
                group,
                message,
                reply_target(message),
                resume=group.start_panel_pending and comfy_configured(),
            )
            return False
        if thread_id in group.chat_only_topics:
            reply = reply_target(message)
            if command == "/topic_settings" and group.is_message_admin(message):
                group.show_topic_settings(message, reply)
            elif (
                text
                and not command
                and (
                    (
                        pending := group.topic_inputs.get(
                            (message.get("reply_to_message") or {}).get("message_id")
                        )
                    )
                    is not None
                    and pending.owner == message.get("from", {}).get("id")
                )
            ):
                group.handle_topic_input(message, text, reply)
            return False
        group.handle_message(message, command)
        if group.rooms:
            groups[chat_id] = group
        if command == "/start" and host_setup is not None:
            host_setup.offer_options(group, message, reply_target(message))
        return True
    elif "callback_query" in update:
        query = update["callback_query"]
        if host_setup is not None and query.get("data", "").startswith("host-setup:"):
            host_setup.confirm(query)
            return False
        message = query.get("message")
        if message and message["chat"].get("is_forum"):
            group = groups.get(message["chat"]["id"])
            if group is None or not group.initialized:
                return
            group.bot_id = bot_id
            thread_id = message.get("message_thread_id")
            if message.get("date") == 0 and query.get("data", "").startswith("cover:"):
                group.handle_callback(query)  # Only shows a notice.
                return False
            if group.is_unresolved_topic(thread_id):
                return False
            if thread_id in group.topic_sessions.sessions:
                group.handle_callback(query)
                return False
            if message.get("date") == 0 and group.chat_only_topics:
                return
            if thread_id in group.chat_only_topics and not query.get(
                "data", ""
            ).startswith(("t:", "cover:")):
                return
            group.handle_callback(query)
            return True


def bot_name(token):
    """Return the name of a token's bot, or None if Telegram does not know it.

    Raise OSError if Telegram cannot tell. An error can hold the address with the token,
    so none may leave this function.
    """
    try:
        with telegram_transport():
            api = f"https://api.telegram.org/bot{token}"
            return telegram_request(api, "getMe", {}, timeout=15)["result"]["username"]
    except HTTPError as error:
        if error.code in (401, 404):
            return None
    except (OSError, HTTPException, KeyError, TypeError, ValueError):
        pass
    raise OSError("Telegram gave no answer") from None


BOT_BUSY = "The Bot is already running or --setup is in progress."


def main():
    try:
        state.COMFY_PORT = configured_port(os.environ.get("COMFYUI_PORT"))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        with runtime_lock(state.DATA) as locked:
            if locked is False:
                raise SystemExit(BOT_BUSY)
            if locked is None:
                say("File locking is unsupported in data/. Starting the Bot anyway.\n")
            prepare_data(state.DATA)
            run_bot()
    except DataFolderError as error:
        raise SystemExit(str(error)) from None


def select_host_comfy(language, keys, original, *, setup=False, revisit=False):
    from app.setup.comfy_screen import ChoiceError, choose_comfy

    port = state.COMFY_PORT
    if setup:
        try:
            port = configured_port(os.environ.get("COMFYUI_PORT"))
        except ValueError:
            port = DEFAULT_PORT

    def stop():
        if active_process_record() is None:
            return
        try:
            stop_comfy(require_idle=True)
        except ComfyError as error:
            raise ChoiceError(
                "stop_busy"
                if str(error) == "stop_busy"
                else "host_comfy_stop_uncertain"
            ) from None

    state.COMFY_PORT = port
    selection = choose_comfy(
        state.DIRECTORY,
        state.COMFY_DIR,
        port,
        language,
        keys,
        original,
        setup=setup,
        external=state.EXTERNAL_COMFY,
        revisit=revisit,
        stop=stop,
        owns_port=lambda: own_comfy(remember=False) is not None,
    )
    if selection is not False and selection[1]:
        apply_setup_config(selection[1], None)
    return selection


def run_bot():
    interactive = interactive_terminal()
    configured_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    token, actor, language, languages = first_start(
        state.DIRECTORY,
        state.DATA / "owner.local.json",
        configured_token if configured_token.strip() else "",
        bot_name,
        interactive=interactive,
        select_comfy=select_host_comfy,
    )
    host_language = language or DEFAULT_LANGUAGE
    check_token_permissions(state.DIRECTORY, host_language, interactive)
    if interactive:
        say(translate(host_language, "host_setup_hint") + "\n")
    if comfy_configured():
        use_comfy_folders()
    stage = setup_stage()
    if steps := next_steps(host_language):
        say("\n".join(steps) + "\n")
    try:
        issues = startup_issues(stage)
    except Exception as error:
        issues = [
            f"Startup checks could not finish ({type(error).__name__}). "
            "Review the workflow and host configuration."
        ]
    if issues:
        logging.warning(
            "ComfyUI startup checks (Telegram onboarding remains available):\n%s",
            "\n".join(issues),
        )
    try:
        idle = IdleTimer(float(os.environ.get("COMFY_IDLE_MINUTES", "15")))
    except ValueError:
        raise SystemExit("Set a numeric COMFY_IDLE_MINUTES in .env.") from None
    api = f"https://api.telegram.org/bot{token}"
    with telegram_transport():
        with ExitStack() as workers:
            offset = poll_bot(
                api, idle, workers, actor=actor, language=language, languages=languages
            )
        if offset:  # 告訴 Telegram 這些更新已處理，下次啟動才不會重複
            telegram_request(
                api, "getUpdates", {"offset": offset, "timeout": 0, "limit": 1}
            )
        logging.info("Bot stopped")


def poll_bot(api, idle, workers, *, actor=None, language=None, languages=None):
    # Leaves last, after the jobs that can still send photos.
    covers = workers.enter_context(CoverUpdates(telegram_request))
    renderer = workers.enter_context(ThreadPoolExecutor(1))
    transfers = workers.enter_context(
        ThreadPoolExecutor(4, thread_name_prefix="telegram-file")
    )
    command_updates = SimpleQueue()
    shared_prompts = SharedPrompts(state.DATA / "forced-prompts.local.json")

    def create_group(chat_id):
        return Bot(
            api,
            chat_id,
            idle,
            renderer,
            command_updates,
            transfers=transfers,
            shared_prompts=shared_prompts,
            covers=covers,
        )

    if state.ROOMS_FILE.exists():
        chat_id = json.loads(state.ROOMS_FILE.read_text(encoding="utf-8")).get(
            "chat_id"
        )
        if (
            isinstance(chat_id, int)
            and chat_id < 0
            and not group_rooms_file(chat_id).exists()
        ):
            state.ROOMS_FILE.rename(group_rooms_file(chat_id))
    groups = {}
    for path in state.ROOMS_FILE.parent.glob("rooms.-*.json"):
        chat_id = int(path.stem.removeprefix("rooms."))
        group = groups[chat_id] = create_group(chat_id)
        if group.initialized and comfy_configured():
            group.initialize_generation_settings()

    def activate(group, message, *, retry=False, progress_id=None):
        group = groups.get(group.chat_id, group)
        initialized = group.initialized
        try:
            if retry:
                group.send_start_panel(message)
            else:
                group.handle_message(message, "/start", start_progress_id=progress_id)
        finally:
            if group.initialized and not initialized:
                group.refresh_commands()
            if group.rooms:
                groups[group.chat_id] = group
        return group.initialized

    def restart(work):
        """Restart ComfyUI after the jobs that wait now, but not during shutdown."""

        def engine(allowed, commit):
            if stopping.is_set():
                return "unknown"
            return restart_comfy(allowed, lambda: not stopping.is_set() and commit())

        future = renderer.submit(work, engine)
        idle.jobs.append(future)
        return future

    registration = OwnerRegistration(
        api,
        telegram_request,
        state.DATA / "owner.local.json",
        next_steps=next_steps,
        actor=actor,
        language=language,
        languages=languages,
    )
    workers.callback(registration.screen.close)
    host_setup = TelegramSetup(
        api,
        telegram_request,
        activate,
        apply_setup_config,
        state.DIRECTORY,
        idle,
        registration.is_owner,
        has_owner=lambda: registration.owner is not None,
        tagger_waits=lambda: tagger_loaded() is False,
        restart=restart,
        restart_blocker=restart_blocker,
        files=state.DATA,
        initial_language=registration.languages.for_group,
    )
    workers.enter_context(host_setup.executor)
    private_prompts = PrivatePromptSettings(
        api, groups, shared_prompts, registration.is_owner, registration=registration
    )
    offset = 0
    online = False
    command_worker = None
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())  # 重啟時先做完排隊的工作

    def stop_commands():
        stopping.set()
        command_updates.put(None)
        if command_worker is not None:
            command_worker.join()

    workers.callback(stop_commands)
    while True:
        if stopping.is_set():
            logging.info("Shutting down with %s jobs remaining", idle.pending())
            return offset
        try:
            if online:
                for group in groups.values():
                    group.forget_jobs()
                    group.topic_sessions.tick()
                    group.tuning.prune()
            if online:
                host_setup.tick()
            if comfy_configured():
                idle.check()
            if online and comfy_configured():
                for group in groups.values():
                    group.tuning.pump()
                    try:
                        group.tick_filter_probe()
                        group.refresh_status()
                    except (OSError, HTTPException, ValueError) as error:
                        logging.warning(
                            "Could not refresh group status (%s)", type(error).__name__
                        )
        except (OSError, HTTPException, RuntimeError, ValueError) as error:
            logging.error(
                "Could not check ComfyUI or update status (%s)", type(error).__name__
            )
        try:
            if not online:
                profile = telegram_request(api, "getMe", {})["result"]
                if telegram_request(api, "getWebhookInfo", {})["result"]["url"]:
                    raise SystemExit("Remove the Telegram webhook to use long polling.")
                group_join = GroupJoin(
                    api,
                    telegram_request,
                    profile["username"],
                    profile["id"],
                    groups,
                    create_group,
                    host_setup,
                    menu=private_prompts.menu,
                    languages=registration.languages,
                )
                private_prompts.group_join = group_join
                queue_commands(command_updates)
                command_updates.put(("deleteMyCommands", {}))
                for group in groups.values():
                    group.refresh_commands()
                    host_setup.restore_completed_progress(group)
                command_worker = threading.Thread(
                    target=run_command_updates,
                    args=(api, command_updates, stopping),
                    daemon=True,
                )
                command_worker.start()
                logging.info("Connected to Telegram as @%s", profile["username"])
                online = True
                if not groups:
                    say(f'Add Bot to a group\n{join_link(profile["username"])}\n')
                registration.open(profile["username"])
            poll_timeout = min(
                (
                    min(
                        group.tuning.poll_timeout(),
                        group.topic_sessions.poll_timeout(),
                        2 if group.filter_probe is not None else 25,
                    )
                    for group in groups.values()
                ),
                default=25,
            )
            updates = telegram_request(
                api,
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": min(
                        (
                            2
                            if host_setup.job
                            or host_setup.progress
                            or host_setup.activations
                            or host_setup.waiting
                            or host_setup.restarting
                            else 25
                        ),
                        poll_timeout,
                    ),
                    "allowed_updates": ["message", "callback_query"],
                },
                timeout=35,
            )["result"]
        except HTTPError as error:
            if error.code in (401, 404, 409):
                raise SystemExit(
                    f"Telegram HTTP {error.code}. Check the bot token and stop other instances."
                ) from None
            with error:
                delay = telegram_error(error)[1] if error.code == 429 else 5
            logging.warning(
                "Telegram returned HTTP %s. Retrying in %s seconds.", error.code, delay
            )
            time.sleep(delay)
            continue
        except (OSError, HTTPException, ValueError) as error:
            logging.warning(
                "Could not reach Telegram (%s). Retrying shortly.", type(error).__name__
            )
            time.sleep(5)
            continue
        for update in updates:
            if stopping.is_set():
                break
            try:
                if (
                    not group_join.handle_update(update)
                    and not registration.handle_update(
                        update, on_registered=private_prompts.registered
                    )
                    and not private_prompts.handle_update(update)
                    and handle_update(
                        update,
                        groups,
                        create_group,
                        api,
                        profile["username"],
                        profile["id"],
                        host_setup,
                    )
                ):
                    idle.extend()
            except HTTPError as error:
                logging.error("Could not reply on Telegram (HTTP %s)", error.code)
            except (
                KeyError,
                IndexError,
                OSError,
                HTTPException,
                RuntimeError,
                StopIteration,
                TypeError,
                ValueError,
            ) as error:
                logging.error(
                    "Could not handle Telegram update (%s)", type(error).__name__
                )
            offset = update["update_id"] + 1


class BotArguments(argparse.ArgumentParser):
    def error(self, _message):
        # A misplaced token must not be echoed back as an unknown argument.
        super().error("Invalid arguments. Use --help for the supported options.")


def cli(argv=None):
    parser = BotArguments(description="Run TeleChant.", allow_abbrev=False)
    parser.add_argument(
        "--setup", action="store_true", help="choose the host language and ComfyUI"
    )
    if not parser.parse_args(argv).setup:
        try:
            main()
        except KeyboardInterrupt:
            raise SystemExit(130) from None
        return
    if not interactive_terminal():
        raise SystemExit("Run --setup in a foreground terminal.")
    try:
        with runtime_lock(state.DATA) as locked:
            if locked is False:
                say(BOT_BUSY + "\n")
                raise SystemExit(1)
            if locked is None:
                say("File locking is unsupported in data/. Continuing setup anyway.\n")
            setup_language(
                state.DATA / "owner.local.json", state.DIRECTORY, select_host_comfy
            )
    except DataFolderError as error:
        raise SystemExit(str(error)) from None
