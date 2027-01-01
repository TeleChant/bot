"""Owner-only GPU selection for installation and launch settings."""

import platform
import time
from uuid import uuid4

from app.comfy import state
from app.messaging.telegram_api import button
from app.setup import gpu_selection, gpus
from app.setup.telegram_setup.texts import OFFER_SECONDS
from app.storage.data_files import data_folder


class GPUPanels:
    @property
    def gpu_data(self):
        return self.files or data_folder(self.root)

    def gpu_settings_blocker(self):
        if self.job is not None and self.job[1]:
            return "repair_running" if self.job[0].repairing else "setup_installing"
        return None

    def gpu_view(
        self,
        group,
        result,
        prefix,
        *,
        settings=False,
        next_start=True,
        overridden=False,
    ):
        tr, language = group.tr, group.language
        usable = result.usable
        saved = gpus.read_choice(self.gpu_data) if settings and not overridden else None
        keyboard = []
        if overridden and settings:
            lines = [tr("gpu_overridden"), *(card.label(language) for card in usable)]
        elif len(usable) >= 2:
            lines = [
                tr(
                    (
                        "gpu_choose_backend"
                        if overridden
                        else "gpu_choose" if settings else "gpu_owner_choose"
                    ),
                    count=len(usable),
                )
            ]
            if overridden:
                lines.append(tr("gpu_overridden"))
            for index, card in enumerate(usable):
                selected = bool(saved and saved.matches(card))
                keyboard.append(
                    [
                        button(
                            card.label(language, columns=60),
                            f"{prefix}g{index}",
                            selected,
                        )
                    ]
                )
        elif settings and usable:
            lines = [tr("gpu_single"), usable[0].label(language)]
        else:
            lines = [tr(gpu_selection.result_text(result))]
            if result.reason in {"timeout", "failed"}:
                lines.append(tr("gpu_retry_hint"))
        notes = gpu_selection.result_notes(result, tr, language)
        if notes:
            lines.extend(["", *notes])
        if settings and next_start and not overridden:
            lines.extend(["", tr("gpu_next")])
        if len(usable) != 1 or not settings:
            keyboard.append([button(tr("gpu_retry"), f"{prefix}r")])
        return "\n".join(lines), keyboard

    def show_install_gpus(self, start, result):
        if start.quiet:
            self.drop_panel(start)
            start.quiet = False
        token = self.offer(start, None)
        self.offers[token].gpus = result
        overridden, _ = gpu_selection.configured_override(self.root, state.COMFY_ARGS)
        text, keyboard = self.gpu_view(
            start.group,
            result,
            f"host-setup:{token}:",
            overridden=overridden and len(result.usable) >= 2,
        )
        self.show(start, text=text, keyboard=keyboard)

    def press_install_gpu(self, token, offer, kind, index):
        start = offer.start
        usable = offer.gpus.usable
        if kind != "r" and (kind != "g" or not 0 <= index < len(usable)):
            return start.group.tr("setup_expired"), None
        if refused := self.refuses(start):
            return refused, None
        del self.offers[token]

        def check():
            if kind == "r":
                start.gpu_card = start.gpu_inventory = None
                self.check(start)
                return
            self.show(start, "gpu_checking")
            self.job = (
                start,
                False,
                self.executor.submit(
                    self.confirm_install_gpu, start, offer.gpus, index
                ),
            )

        return None, check

    def confirm_install_gpu(self, start, expected, index):
        if state.desktop_mode():
            return self.run_setup(start, None)
        result = gpus.query_gpus(platform.system())
        start.gpu_card = start.gpu_inventory = None
        start.gpu_save_failed = False
        if result == expected:
            from app.setup.telegram_setup.host_run import SetupDenied

            if not self.allowed(start):
                raise SetupDenied
            card = result.usable[index]
            overridden, hint = gpu_selection.configured_override(
                self.root, state.COMFY_ARGS
            )
            if not overridden:
                try:
                    gpus.remember_choice(self.gpu_data, result, card)
                except OSError:
                    start.gpu_save_failed = True
            if not overridden or gpus.installation_vendor(result.usable, hint) is None:
                start.gpu_card, start.gpu_inventory = card, result
        return self.run_setup(start, None)

    def handle_gpu_settings(self, group, query):
        message = query["message"]
        user = query.get("from") or {}
        owner = user.get("id")
        message_id = message.get("message_id")
        data = query.get("data", "")
        _, _, action = data.partition(":")
        tr = group.tr
        scope = (group.chat_id, message_id)
        answer = {"callback_query_id": query["id"]}
        next_job = None
        if not self.is_owner(owner) or user.get("is_bot"):
            answer["text"] = tr("group_access_general_owner")
        elif state.desktop_mode():
            answer["text"] = tr("host_comfy_desktop_writes")
        elif (
            platform.system() not in {"Windows", "Linux"}
            or state.EXTERNAL_COMFY
            or not message.get("date")
            or not group.accepts_gpu_panel(message)
            or not group.tuning.own_message(message)
            or not any(
                entry.get("callback_data") == data
                for row in message.get("reply_markup", {}).get("inline_keyboard", [])
                for entry in row
            )
        ):
            answer["text"] = tr("setup_expired")
        elif action == f"{group.chat_id:x}:open":
            next_job = (None, None)
        else:
            token, _, pick = action.partition(":")
            offer = self.gpu_settings.get(token)
            if (
                offer is None
                or offer[:2] != (scope, owner)
                or offer[2] <= time.monotonic()
            ):
                answer["text"] = tr("setup_expired")
            else:
                result = offer[3]
                if pick == "r":
                    next_job = (None, None)
                elif (
                    pick.startswith("g")
                    and pick[1:].isascii()
                    and pick[1:].isdecimal()
                    and len(pick) <= 7
                ):
                    index = int(pick[1:])
                    if 0 <= index < len(result.usable):
                        next_job = (result, index)
                if next_job is None:
                    answer["text"] = tr("setup_expired")
        if next_job is not None and (blocker := self.gpu_settings_blocker()):
            answer["text"] = tr(blocker)
            next_job = None
        self.request(self.api, "answerCallbackQuery", answer, timeout=5)
        if next_job is None or scope in self.gpu_pending:
            return
        self.gpu_settings = {
            token: offer
            for token, offer in self.gpu_settings.items()
            if offer[0] != scope
        }
        group.edit(message_id, tr("gpu_checking"), [])
        future = (
            self.executor.submit(self.scan_gpu_settings, *next_job)
            if self.job is None or self.job[2].done()
            else None
        )
        self.gpu_pending[scope] = (
            group,
            owner,
            future,
            message,
            next_job,
        )

    def leave_gpu_settings(self, group, query):
        """The page was left, so a late press on its buttons no longer counts."""
        message = query["message"]
        back = group.launch_entry(group.gpu_panel_prefix(message))["callback_data"]
        if query.get("data") != back:
            return
        buttons = {
            entry.get("callback_data", "")
            for row in message.get("reply_markup", {}).get("inline_keyboard", [])
            for entry in row
        }
        if (
            back not in buttons
            or not any(
                data.startswith("launch-gpu:") and not data.endswith(":open")
                for data in buttons
            )
            or not message.get("date")
            or not group.accepts_gpu_panel(message)
            or not group.tuning.own_message(message)
            # When Telegram cannot answer, the page may still be left afterwards.
            or group.admin_status(query["from"].get("id")) is False
        ):
            return
        scope = (group.chat_id, message["message_id"])
        self.gpu_settings = {
            token: offer
            for token, offer in self.gpu_settings.items()
            if offer[0] != scope
        }
        pending = self.gpu_pending.pop(scope, None)
        if pending is not None and pending[2] is not None:
            pending[2].cancel()

    def scan_gpu_settings(self, expected, index):
        if state.desktop_mode():
            return gpus.GPUResult(), None, None
        result = gpus.query_gpus(platform.system())
        if expected is None or result != expected:
            return result, None, None
        card = result.usable[index]
        if gpu_selection.configured_override(self.root, state.COMFY_ARGS)[0]:
            return result, None, None
        backend = gpu_selection.installed_backend(state.COMFY_DIR, state.COMFY_ARGS)
        if backend and backend != card.vendor:
            return result, "gpu_reinstall", None
        return result, None, card

    def tick_gpu_settings(self, now, blocker=None):
        if state.desktop_mode() and self.gpu_pending:
            blocker = "host_comfy_desktop_writes"
        self.gpu_settings = {
            token: offer for token, offer in self.gpu_settings.items() if now < offer[2]
        }
        for scope, (group, owner, future, message, args) in list(
            self.gpu_pending.items()
        ):
            current = group.accepts_gpu_panel(message)
            notice = blocker if self.is_owner(owner) else "group_access_general_owner"
            if not current or notice:
                del self.gpu_pending[scope]
                if future is not None:
                    future.cancel()
                if current:
                    group.edit(
                        scope[1],
                        *group.launch_view(
                            notice, prefix=group.gpu_panel_prefix(message)
                        ),
                    )
                continue
            if future is None:
                if self.job is None or self.job[2].done():
                    future = self.executor.submit(self.scan_gpu_settings, *args)
                    self.gpu_pending[scope] = (group, owner, future, message, args)
                continue
            if not future.done():
                continue
            del self.gpu_pending[scope]
            card = None
            save_failed = False
            if future.exception() is not None:
                result, notice = gpus.GPUResult(reason="failed"), None
            else:
                result, notice, card = future.result()
            overridden = (
                len(result.usable) >= 2
                and gpu_selection.configured_override(self.root, state.COMFY_ARGS)[0]
            )
            if overridden:
                notice = None
            elif card is not None:
                try:
                    gpus.remember_choice(self.gpu_data, result, card)
                except OSError:
                    save_failed = True
                notice = (
                    "gpu_no_id"
                    if card.id is None
                    else "gpu_save_failed" if save_failed else "gpu_saved"
                )
            token = uuid4().hex
            self.gpu_settings[token] = (scope, owner, now + OFFER_SECONDS, result)
            text, keyboard = self.gpu_view(
                group,
                result,
                f"launch-gpu:{token}:",
                settings=True,
                next_start=notice not in {"gpu_no_id", "gpu_reinstall"},
                overridden=overridden,
            )
            if notice:
                notes = [group.tr(notice)]
                if notice == "gpu_no_id" and save_failed:
                    notes.append(group.tr("gpu_clear_failed"))
                text = "\n".join(notes) + "\n\n" + text
            keyboard.append([group.launch_entry(group.gpu_panel_prefix(message))])
            group.edit(scope[1], text, keyboard)
