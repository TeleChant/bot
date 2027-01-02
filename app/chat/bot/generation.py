"""Manage generation settings and workflow choices."""

import logging

from app.chat.panels import PAGE_SIZE
from app.chat.settings_views import settings_view
from app.comfy import state
from app.comfy.models import load_workflow, online_upscalers, upscaler_id
from app.comfy.tagger import get_threshold
from app.messaging.telegram_api import button
from app.workflow.canvas import HIRES_SWITCH, hires_node
from app.workflow.settings import (
    GENERATION_WIDGETS,
    fill_settings,
    get_scale,
    set_size,
    workflow_size,
)
from app.workflow.upscale import dynamic_upscaler, upscale_names
from app.workflow.workflow_defaults import UPSCALER_PLACEHOLDER, find_node, get_widget


class Generation:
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
            and not self.is_jobs_topic(thread_id)
            and not self.is_control_topic(thread_id)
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
            and not self.is_control_topic(thread_id)
            and all(room["thread"] != thread_id for room in self.rooms.values())
        )

    def generation_workflow(self, thread_id=None):
        workflow = load_workflow()
        settings, topic_size = self.generation_settings_for(thread_id)
        return self.apply_generation_settings(workflow, thread_id, settings, topic_size)

    def generation_settings_for(self, thread_id):
        overrides = self.topic_overrides(thread_id)
        settings = {**self.generation_settings, **overrides}
        topic_size = {
            key: overrides[key] for key in ("resolution", "scale") if key in overrides
        }
        return settings, topic_size

    def apply_generation_settings(self, workflow, thread_id, settings, topic_size):
        model, _ = self.upscale_selection(thread_id)
        fill_settings(workflow, settings, model)
        if topic_size:
            width, height = topic_size.get("resolution", workflow_size(workflow)[:2])
            scale = topic_size.get("scale", get_scale(workflow))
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
        if state.desktop_mode() and models is None:
            text += "\n\n" + self.tr("comfy_desktop_start")
        elif state.desktop_mode() and (not models or set(effective).difference(models)):
            text += "\n\n" + self.tr(
                "setup_desktop_option", option=self.tr("setup_upscaler")
            )
        elif models is None:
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
            keyboard.append([button(self.tr("back"), "menu:controls")])
        return text, keyboard
