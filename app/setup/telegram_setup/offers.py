"""Show and handle Telegram installation offers."""

import time
from dataclasses import replace
from uuid import uuid4

from app.comfy.desktop import DesktopError
from app.messaging.telegram_api import button, fit_button_rows
from app.messaging.topic_sessions import positive_id
from app.setup import gpus
from app.setup.setup_host import TaggerWorkflowError
from app.setup.space import GIB, SpaceError
from app.setup.telegram_setup.host_run import failure_reason
from app.setup.telegram_setup.progress import installation_failure
from app.setup.telegram_setup.requests import InstallOffer, Restart
from app.setup.telegram_setup.texts import (
    OFFER_SECONDS,
    OPTIONS,
    RETRY_SECONDS,
    STEPS,
    chosen_names,
    clip,
    size_text,
)
from app.translations import translate, user_language


class Offers:
    def discard_offer(self, start):
        self.offers = {
            token: offer
            for token, offer in self.offers.items()
            if offer.start.panel != start.panel
        }

    # The choice

    def offer(self, start, plan, seconds=OFFER_SECONDS):
        self.discard_offer(start)
        token = uuid4().hex
        self.offers[token] = InstallOffer(start, time.monotonic() + seconds, plan)
        return token

    def show_choice(self, token, choice):
        """Every button says which choice it stands for, so an old message stays true."""
        offer = self.offers[token]
        plan, tr = offer.plan, offer.start.group.tr
        lines = [tr("setup_select")]
        if plan.base:
            lines += ["", tr("setup_select_base")]
            if plan.gpu_overridden:
                lines.append(tr("gpu_overridden"))
            if plan.gpu:
                lines.append(
                    "• "
                    + tr("gpu_line", name=plan.gpu.label(offer.start.group.language))
                )
                language = offer.start.group.language
                for card in plan.gpu_unavailable:
                    label = replace(card, name=gpus.clean_name(card.name, card.vendor))
                    lines.append(
                        tr(
                            "gpu_detected_unavailable",
                            name=label.label(language, columns=60),
                            reason=tr("gpu_" + card.reason),
                        )
                    )
                if plan.gpu.id is None and offer.start.gpu_inventory is not None:
                    lines.append(tr("gpu_no_id"))
                if offer.start.gpu_save_failed:
                    lines.append(
                        tr(
                            "gpu_clear_failed"
                            if plan.gpu.id is None
                            else "gpu_save_failed"
                        )
                    )
            if plan.gpu_incomplete:
                lines.append(tr("gpu_partial"))
            base = plan.base
            if plan.engine is not None:
                version, backend, disk = plan.engine
                build = "Mac" if backend == "mac" else backend.upper()
                download = tr(
                    "setup_engine_download_small"
                    if backend in ("mac", "cpu")
                    else "setup_engine_download_large"
                )
                engine = tr(
                    "setup_engine_estimate",
                    version=version,
                    build=build,
                    disk=f"{disk / GIB:.1f} GiB",
                    download=download,
                )
                base = (engine, *base[1:])
            lines += [f"• {clip(item)}" for item in base]
        size, keyboard = plan.size, []
        for bit, name, key in OPTIONS:
            option = plan.options.get(name)
            if option is None:
                continue
            lines += ["", f"{tr(f'setup_{key}')}: {tr(f'setup_{key}_use')}"]
            if option.installed and name == "WDTagger" and offer.restart:
                lines.append(tr("setup_state_restart"))
                if offer.restart.blocker:
                    lines += [tr(key) for key in STEPS[offer.restart.blocker]]
                else:
                    keyboard.append([self.restart_button(offer.start, token)])
            elif option.installed:
                lines.append(tr("setup_state_installed"))
            elif isinstance(option.error, TaggerWorkflowError):
                lines.append(tr("setup_tagger_workflow"))
            elif isinstance(option.error, DesktopError):
                reason, values = failure_reason(option.error)
                lines.append(tr(reason, **values))
            elif option.error is not None:
                lines.append(tr("setup_state_blocked"))
            else:
                lines.append(
                    tr("setup_state_size", size=size_text(option.size))
                    if option.size
                    else tr("setup_state_ready")
                )
                lines += [f"• {clip(item)}" for item in option.items]
                if choice & bit:
                    size += option.size
                keyboard.append(
                    [
                        button(
                            tr(f"setup_{key}"),
                            f"host-setup:{token}:s{choice ^ bit}",
                            bool(choice & bit),
                        )
                    ]
                )
        lines += ["", tr("setup_select_total", size=size_text(size))]
        last = []
        if error := plan.space.get(frozenset(chosen_names(choice))):
            lines.append(
                tr("setup_select_space", missing=error.missing)
                if isinstance(error, SpaceError)
                else tr("setup_state_blocked")
            )
        elif plan.base or choice:
            last.append(button(tr("setup_confirm"), f"host-setup:{token}:i{choice}"))
        last.append(button(tr("setup_cancel"), f"host-setup:{token}:x"))
        keyboard.extend(fit_button_rows([last]))
        self.show(offer.start, text="\n".join(lines), keyboard=keyboard)

    @staticmethod
    def available(plan, choice):
        """Return whether every chosen option is still missing and can be installed."""
        return all(
            (option := plan.options.get(name)) is not None
            and not option.installed
            and option.error is None
            for name in chosen_names(choice)
        )

    def confirm(self, query):
        _, token, action = (*query["data"].split(":"), "", "")[:3]
        offer = self.offers.get(token)
        started = None
        text = translate(
            user_language((query.get("from") or {}).get("language_code")),
            "setup_expired",
        )
        if offer is not None:
            text, started = self.press(query, token, offer, action)
        try:
            self.request(
                self.api,
                "answerCallbackQuery",
                {
                    "callback_query_id": query["id"],
                    **({"text": clip(text)} if text else {}),
                },
                timeout=5,
            )
        finally:
            if started is not None:
                started()

    def press(self, query, token, offer, action):
        """Return the answer to a button, and what to show after it."""
        start, tr = offer.start, offer.start.group.tr
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        user = query.get("from") or {}
        if (
            not message.get("date")
            or not chat.get("is_forum")
            or chat.get("id") != start.group.chat_id
            or message.get("message_thread_id") not in (None, 1)
            or not positive_id(message.get("message_id"))
            or message["message_id"] != self.panels.get(start.panel)
            or user.get("id") != start.owner
            or user.get("is_bot")
            or not self.owns(start)
        ):
            return tr("setup_denied"), None
        if self.job is not None and self.job[0] is start and self.job[1]:
            return tr("setup_installing"), None
        if time.monotonic() >= offer.deadline:
            return tr("setup_expired"), None
        kind, number = action[:1], action[1:]
        valid_index = number.isascii() and number.isdecimal() and len(number) <= 6
        index = int(number) if valid_index else 0
        choice = index if index < 4 else 0
        if kind == "x":
            self.discard_offer(start)
            return None, lambda: self.show(start)
        if offer.gpus is not None:
            return self.press_install_gpu(
                token, offer, kind, index if valid_index else -1
            )
        if offer.repair is not None:
            return self.press_repair(token, offer, kind, index)
        if kind == "s" and offer.plan is not None:
            offer.deadline = time.monotonic() + OFFER_SECONDS
            return None, lambda: self.show_choice(token, choice)
        if kind == "c" and self.waits(offer):
            with self.committing:
                if self.committed:
                    return tr("setup_restarting"), None
                del self.restarting[start.panel]
            return None, lambda: self.end_restart(offer.restart, "setup_restart")
        if (
            kind not in ("b", "i", "r")
            or (kind == "b" and (offer.restart is None or offer.restart.blocker))
            or (kind != "b" and (kind == "i") != (offer.plan is not None))
        ):
            return tr("setup_expired"), None
        if refused := self.refuses(start, busy=kind != "b"):
            return refused, None
        if kind == "b":
            return None, lambda: self.wait_for_restart(offer.restart)
        if kind == "r":
            return None, lambda: self.check(start)
        if (
            not (offer.plan.base or choice)
            or not self.available(offer.plan, choice)
            or offer.plan.space.get(frozenset(chosen_names(choice)))
        ):
            return tr("setup_expired"), None  # No message has such a button.
        start.choice, start.note = choice, ""
        self.remember_install(start)
        start.repairing = False
        self.job = (
            start,
            True,
            self.executor.submit(
                self.run_setup,
                start,
                offer.plan,
                choice,
                lambda: self.allowed(start),
                lambda key, **values: self.events.put((start, key, values)),
            ),
        )
        return tr("setup_installing"), lambda: self.show(
            start, "setup_installing", live=True
        )

    # Results

    def show_offer(self, start, plan):
        """Offer what is missing in a group that is active, if there is anything."""
        if self.follows_restart(start):  # The owner pressed during this check.
            return
        missing = [option for option in plan.options.values() if not option.installed]
        hidden = start.quiet and all(
            option.error is not None
            and not isinstance(option.error, (DesktopError, TaggerWorkflowError))
            for option in missing
        )
        restart = None
        if start.restart:
            restart = Restart(start, start.group.tr("setup_tagger_present"))
            restart.blocker = start.restart if start.restart in STEPS else None
        if restart and (hidden or not missing) and self.allowed(start):
            if start.quiet:
                self.drop_panel(start)
                start.quiet = False
            self.offer_restart(restart)
            return
        if hidden:
            if any(offer.start.panel == start.panel for offer in self.offers.values()):
                self.discard_offer(start)  # Someone installed them on the host.
                self.drop_panel(start)
            return
        if not self.allowed(start):
            if not start.quiet:
                self.show_denied(start)
            return
        if not missing:
            self.show(start, "setup_all_installed")
            return
        if start.quiet:
            self.drop_panel(start)
            start.quiet = False
        token = self.offer(start, plan)
        self.offers[token].restart = restart
        choice = start.choice if self.available(plan, start.choice) else 0
        self.show_choice(token, choice)

    def show_result(self, start, failures, *, permission=None):
        """List what was installed and what was not, with a button to try again."""
        if permission is None and not self.owns(start):
            self.show_denied(start)
            return
        tr, failed = start.group.tr, 0
        heading = (
            "install_complete"
            if not start.choice or (permission and not failures)
            else "setup_result"
        )
        lines = [tr(heading)]
        for bit, name, key in OPTIONS:
            if not start.choice & bit:
                continue
            if (error := failures.get(name)) is None:
                lines += ["", f"✅ {tr(f'setup_{key}')}", tr(f"setup_{key}_done")]
            else:
                failed |= bit
                reason, values = failure_reason(error)
                progress, stopped = (
                    start.installation.failures.get(name, (None, None))
                    if start.installation
                    else (None, None)
                )
                lines += [
                    "",
                    tr(f"setup_{key}"),
                    installation_failure(
                        start,
                        reason,
                        values,
                        permission is None,
                        progress=progress,
                        stopped=stopped,
                    ),
                ]
        if permission:
            self.show(start, text="\n".join([*lines, tr(permission)]))
            return
        if start.choice and start.restart:
            waits = Restart(start, "\n".join(lines), failed)
            if start.restart in STEPS:
                self.end_restart(waits, *STEPS[start.restart])
            else:
                self.wait_for_restart(waits)
            return
        self.show(
            start,
            text="\n".join(lines),
            keyboard=self.retry_button(start, failed) if failed else (),
        )

    def retry_button(self, start, choice):
        start.choice = choice
        start.retry_options = True
        token = self.offer(start, None, RETRY_SECONDS)
        return [[button(start.group.tr("setup_retry"), f"host-setup:{token}:r")]]
