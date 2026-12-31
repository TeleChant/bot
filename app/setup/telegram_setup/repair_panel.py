"""Show and handle workflow repair choices in Telegram."""

import time
from uuid import uuid4

from app.messaging.telegram_api import button
from app.setup.assets import AssetVerificationError
from app.setup.telegram_setup.host_run import failure_reason
from app.setup.telegram_setup.texts import OFFER_SECONDS, short, size_text

MODELS_PER_PAGE = 8


class RepairPanel:
    # Repairing the generation workflow

    @staticmethod
    def rebuilds_at_once(repair):
        """Return whether a rebuilt workflow has a model that is known to work."""
        return repair.kind == "rebuild" and any(known for _, known in repair.models)

    def show_repair(self, token, page=0):
        """Say what is wrong and what can be done. The buttons belong to this list."""
        offer = self.offers[token]
        repair, tr = offer.repair, offer.start.group.tr
        prefix = f"host-setup:{token}:"
        keyboard = []
        if repair.kind == "rebuild":
            lines = [tr("repair_rebuild"), tr(f"repair_{repair.cause}")]
        else:
            lines = [tr(f"repair_{repair.kind}", model=short(repair.old, 200))]
        if repair.others:
            others = ", ".join(short(name) for name in repair.others[:3])
            lines.append(tr("repair_others", models=others))
        if self.rebuilds_at_once(repair):
            lines += ["", tr("repair_uses", model=short(repair.models[0][0], 200))]
            lines += ["", tr("repair_keeps")]
            keyboard.append([button(tr("repair_rebuild_button"), f"{prefix}w")])
        else:
            keyboard += self.model_buttons(repair, tr, prefix, page, lines)
        keyboard.append([button(tr("setup_cancel"), f"{prefix}x")])
        self.show(offer.start, text="\n".join(lines), keyboard=keyboard)

    @staticmethod
    def model_buttons(repair, tr, prefix, page, lines):
        """Return the buttons to choose a model, and explain them in the lines."""
        keyboard = []
        pages = max(1, -(-len(repair.models) // MODELS_PER_PAGE))
        page = min(page, pages - 1)
        first = page * MODELS_PER_PAGE
        shown = repair.models[first : first + MODELS_PER_PAGE]
        if shown:
            lines += ["", tr("repair_choose")]
        if not all(known for _, known in repair.models):
            lines.append(tr("repair_unknown"))
        for index, (name, known) in enumerate(shown, first):
            mark = "" if known else "❔ "
            keyboard.append([button(mark + short(name), f"{prefix}m{index}")])
        turn = []
        if page:
            turn.append(button(tr("previous"), f"{prefix}p{page - 1}"))
        if page + 1 < pages:
            turn.append(button(tr("next"), f"{prefix}p{page + 1}"))
        if turn:
            keyboard.append(turn)
        if (asset := repair.asset) is not None:
            size = size_text(asset.size)
            lines += ["", tr("repair_default", model=asset.name, size=size)]
            keyboard.append([button(tr("repair_download"), f"{prefix}d")])
        elif isinstance(repair.error, AssetVerificationError):
            lines += ["", tr("repair_default_broken")]
        elif repair.error is not None:
            reason, values = failure_reason(repair.error)
            lines += ["", tr("repair_no_default"), tr(reason, **values)]
        return keyboard

    def show_replacement(self, token):
        """Show what is going to change before anything does."""
        offer = self.offers[token]
        repair, tr = offer.repair, offer.start.group.tr
        name = offer.model or repair.asset.name
        new, keeps = short(name, 200), True
        if repair.kind == "rebuild":
            lines = [tr("repair_confirm_rebuild", model=new)]
        elif name == repair.old:
            lines, keeps = [tr("repair_confirm_again", model=new)], False
        else:
            lines = [tr("repair_confirm", old=short(repair.old, 200), new=new)]
        if offer.model is None:
            size = size_text(repair.asset.size)
            lines.append(tr("repair_default", model=new, size=size))
        elif not dict(repair.models)[offer.model]:
            lines.append(tr("repair_unknown"))
        if keeps:
            lines += ["", tr("repair_keeps")]
        self.show(
            offer.start,
            text="\n".join(lines),
            keyboard=[
                [button(tr("repair_replace"), f"host-setup:{token}:w")],
                [button(tr("back"), f"host-setup:{token}:p0")],
            ],
        )

    def press_repair(self, token, offer, kind, index):
        """Return the answer to a button of a repair, and what to show after it."""
        start, repair = offer.start, offer.repair
        tr = start.group.tr
        models = [name for name, _ in repair.models]
        at_once = self.rebuilds_at_once(repair)
        if (
            kind not in ("p", "m", "d", "w")
            or (kind == "m" and index >= len(models))
            or (kind == "d" and repair.asset is None)
            or (at_once if kind != "w" else not (at_once or offer.picked))
        ):
            return tr("setup_expired"), None
        if kind != "w":
            offer.deadline = time.monotonic() + OFFER_SECONDS
            if kind != "p":
                # A new token, so that an older message cannot confirm another model.
                token = self.replace_token(token)
            offer.picked = kind != "p"
            offer.model = models[index] if kind == "m" else None
            if kind == "p":
                return None, lambda: self.show_repair(token, index)
            return None, lambda: self.show_replacement(token)
        if refused := self.refuses(start):
            return refused, None
        self.remember_install(start)
        start.repairing = True
        self.job = (
            start,
            True,
            self.executor.submit(
                self.run_repair,
                start,
                repair,
                models[0] if at_once else offer.model,
                lambda key, **values: self.events.put((start, key, values)),
            ),
        )
        return tr("repair_running"), lambda: self.show(
            start, "repair_running", live=True
        )

    def replace_token(self, token):
        new = uuid4().hex
        self.offers[new] = self.offers.pop(token)
        return new
