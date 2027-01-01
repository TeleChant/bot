"""Forum onboarding for the host's fixed ComfyUI installation."""

import threading
from concurrent.futures import ThreadPoolExecutor
from queue import SimpleQueue

from app.setup.install_progress import ProgressWarning
from app.setup.telegram_setup.groups import Groups
from app.setup.telegram_setup.gpu_panel import GPUPanels
from app.setup.telegram_setup.jobs import SetupJobs
from app.setup.telegram_setup.offers import Offers
from app.setup.telegram_setup.progress import ProgressMessages
from app.setup.telegram_setup.repair_panel import RepairPanel
from app.setup.telegram_setup.restarts import Restarts


class TelegramSetup(
    ProgressMessages, SetupJobs, Offers, RepairPanel, Restarts, Groups, GPUPanels
):
    def __init__(
        self,
        api,
        request,
        activate,
        apply_config,
        root,
        idle,
        is_owner,
        has_owner=lambda: True,
        tagger_waits=lambda: False,
        restart=None,
        restart_blocker=lambda: "external",
        files=None,
        initial_language=lambda user: None,
        activation_finished=lambda group, succeeded: None,
        submit=None,
    ):
        self.api = api
        self.request = request
        self.submit = submit
        self.activate = activate
        self.activation_finished = activation_finished
        self.initial_language = initial_language
        self.apply_config = apply_config
        self.root = root
        self.files = files
        self.idle = idle
        self.is_owner = is_owner
        self.has_owner = has_owner
        self.tagger_waits = tagger_waits
        self.submit_restart = restart
        self.restart_blocker = restart_blocker
        self.executor = ThreadPoolExecutor(1, thread_name_prefix="host-setup")
        self.offers = {}
        self.gpu_settings = {}
        self.gpu_pending = {}
        self.panels = {}
        self.progress = {}
        self.progress_inflight = {}
        self.install_messages = {}
        self.install_file = (files or root / "data") / "setup-install.local.json"
        self.install_warning = ProgressWarning()
        self.install_text = None
        self.install_sent = None
        self.install_fields = None
        self.cooldown = {}
        self.events = SimpleQueue()
        self.activations = {}
        self.waiting = {}
        self.job = None  # The request, whether it installs, and its future.
        self.restarting = {}  # The messages that wait for the one restart.
        self.restart = None  # Its future.
        self.restart_due = 0
        self.checked = []  # Those whose rights the restart looked at,
        self.approved = []  # and those who have them.
        self.committed = False  # From here on, nobody can give up.
        self.committing = threading.Lock()
