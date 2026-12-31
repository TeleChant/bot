"""Define the data carried by Telegram setup requests."""

from dataclasses import dataclass

from app.setup.setup_host import SetupPlan


@dataclass
class StartRequest:
    group: object
    message: dict
    reply: dict
    owner: int | None
    # The options have a message of their own, which activating a group leaves alone.
    optional: bool = False
    quiet: bool = False  # Nobody asked, so only what can be installed is shown.
    choice: int = 0
    after: object = None  # What to show once the group is active.
    # Whether ComfyUI must restart: "own" if the Bot can do it, or a key of STEPS.
    restart: str | None = None
    installation: object = None
    retry_options: bool = False
    gpu_card: object = None
    gpu_inventory: object = None
    gpu_save_failed: bool = False
    repairing: bool = False
    note: str = ""  # What was repaired. The next messages in this place repeat it.

    @property
    def panel(self):
        chat_id = self.group.chat_id
        return (chat_id, "options") if self.optional else chat_id


@dataclass
class InstallOffer:
    start: StartRequest
    deadline: float
    plan: SetupPlan | None  # Without a plan, the offer is to check the host again.
    restart: object = None  # The restart that this message offers or waits for.
    repair: object = None  # The repair that this message offers.
    model: str | None = None  # The chosen one. None stands for the default model.
    gpus: object = None
    picked: bool = False  # Whether the message asks to confirm this one.


@dataclass
class Restart:
    """A message that waits until the Bot's own ComfyUI has loaded the image tagger."""

    start: StartRequest
    text: str
    retry: int = 0  # The options that failed in the same message.
    state: str = "wait"
    blocker: str | None = None  # Why the Bot does not restart it.


@dataclass
class ProgressUpdate:
    group: object
    panel: object
    fields: dict | None
    due: float = 0
    attempts: int = 0
    live: bool = False
    final: bool = False
    disconnected: bool = False
    step: object = None
