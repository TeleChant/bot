"""Telegram views for generation settings and sampler selection."""

from pathlib import Path

from app.chat.panels import PAGE_SIZE, SCALES, SIZES, all_samplers
from app.comfy.models import checkpoints
from app.messaging.telegram_api import button, rows
from app.workflow.canvas import HIRES_SWITCH, hires_node
from app.workflow.settings import get_scale
from app.workflow.workflow_defaults import find_node, get_widget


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
