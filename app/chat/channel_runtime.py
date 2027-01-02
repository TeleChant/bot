"""Connect the private Channel services to the Telegram polling session."""

import json
from concurrent.futures import CancelledError
from functools import partial
from http.client import HTTPException
from queue import Empty, SimpleQueue
from time import monotonic, time
from urllib.error import HTTPError

from app.chat.channel_access import ChannelAccess
from app.chat.channel_selector import ChannelSelector, notification_button
from app.chat.jobs_topic import UNKNOWN_BINDING
from app.messaging.errors import RequestNotSent
from app.messaging.telegram_api import telegram_error
from app.storage.files import atomic_new, write_json
from app.translations import translate

REFRESH_INTERVAL = 30
OFFER_RETRY_INTERVAL = 5
MAX_OFFER_RATE_LIMITS = 3


class ChannelRuntime:
    def __init__(
        self,
        api,
        data,
        request,
        profile,
        groups,
        registration,
        menu,
        topics,
        display,
        executor,
    ):
        self.request = partial(request, api)
        self.groups = groups
        self.registration = registration
        self.topics = topics
        self.display = display
        self.executor = executor
        self.username = profile["username"]
        self.access = ChannelAccess(
            data, profile["id"], self.request, registration.is_owner
        )
        self.selector = ChannelSelector(
            menu,
            self.access,
            registration.is_owner,
            executor.submit,
            repair=self.repair,
        )
        self.offer_record = data / f"channel-offer.{profile['id']}.local"
        self.pending_offer = self.offer_record.with_suffix(".pending.local")
        self.offer_job = None
        self.next_offer = 0
        self.published = None
        if (binding := self.access.binding) is not None:
            self.display.note_binding(binding.destination)
        self.sources = ()
        self.failed_display = SimpleQueue()
        self.next_check = 0
        self.revision = 0
        self.check = None
        self.binding_read = None
        self.repair_binding = None

    def candidates(self):
        return tuple(chat for chat, group in self.groups.items() if group.initialized)

    def publish(self, binding, sources=()):
        if self.published is not binding:
            self.display.bind(binding.destination if binding else None)
        self.published = binding
        self.sources = sources
        self.topics.set_channel_sources(sources)
        self.topics.set_channel_invitation(
            binding.invite_link if binding else None,
            (self.groups[chat] for chat in sources if chat in self.groups),
        )

    def refresh(self):
        self.revision += 1
        self.next_check = 0

    def repair(self, owner):
        binding = self.access.binding
        if binding is None or not self.registration.is_owner(owner):
            return False
        if self.repair_binding is not binding:
            self.repair_binding = binding
            self.refresh()
        return True

    def verify_display(self, destination):
        if self.access.verify_destination(destination):
            return True
        self.failed_display.put(destination)
        return False

    def verify(self, binding, owner, candidates):
        if owner is None or not self.access.verify_invitation(binding):
            return None, ()
        verified = tuple(chat for chat in candidates if self.access.verify_group(chat))
        if binding is self.access.binding:
            return binding, verified
        return None, ()

    def tick(self):
        if self.offer_job is not None and self.offer_job.done():
            finished = self.offer_job
            self.offer_job = None
            try:
                retry_after = finished.result()
            except (OSError, CancelledError):
                retry_after = None
            self.next_offer = monotonic() + (
                OFFER_RETRY_INTERVAL
                if retry_after is None
                else max(0, retry_after - time())
            )
        if (
            self.offer_job is None
            and monotonic() >= self.next_offer
            and self.pending_offer.is_file()
        ):
            self.offer_job = self.executor.submit(self.send_offer)
            self.next_offer = monotonic() + OFFER_RETRY_INTERVAL
        if binding := self.selector.tick():
            self.display.note_binding(binding.destination)
            if binding is not self.published:
                self.publish(None)
            self.topics.refresh()
            self.refresh()
        while True:
            try:
                failed = self.failed_display.get_nowait()
            except Empty:
                break
            if self.published is not None and self.published.destination is failed:
                self.publish(None)
                self.refresh()

        if self.check is not None and self.check[1].done():
            revision, future = self.check
            self.check = None
            try:
                binding, sources = future.result()
            except CancelledError:
                return
            if revision == self.revision and (
                binding is None or binding is self.access.binding
            ):
                self.publish(binding, sources)
                if binding is not None:
                    self.display.refresh()
                    if self.repair_binding is binding:
                        self.display.repair(binding.destination)
                self.repair_binding = None

        if self.binding_read is not None and self.binding_read.done():
            finished, self.binding_read = self.binding_read, None
            try:
                recovered = finished.result()
            except CancelledError:
                recovered = False
            if recovered:
                if (binding := self.access.binding) is not None:
                    self.display.note_binding(binding.destination)
                self.topics.refresh()
                self.refresh()

        if (
            self.check is None
            and self.binding_read is None
            and monotonic() >= self.next_check
        ):
            state = self.access.binding_state
            if state is UNKNOWN_BINDING:
                self.binding_read = self.executor.submit(self.access.retry_binding)
                self.next_check = monotonic() + REFRESH_INTERVAL
                return
            binding = state
            if binding is None:
                self.publish(None)
                self.next_check = monotonic() + REFRESH_INTERVAL
                return
            self.check = self.revision, self.executor.submit(
                self.verify,
                binding,
                self.registration.owner,
                self.candidates(),
            )
            self.next_check = monotonic() + REFRESH_INTERVAL

    def poll_timeout(self):
        if (
            self.check is not None
            or self.binding_read is not None
            or self.selector.job is not None
            or not self.failed_display.empty()
        ):
            return 1
        if self.offer_job is not None:
            return 1
        now = monotonic()
        timeout = 25
        if self.pending_offer.is_file():
            timeout = min(timeout, max(0, self.next_offer - now + 1))
        if self.access.binding_state is not None:
            timeout = min(timeout, max(0, self.next_check - now + 1))
        return int(timeout)

    def handle_update(self, update):
        if "chat_join_request" in update:
            if self.registration.owner is not None:
                self.executor.submit(
                    self.access.decide, update["chat_join_request"], self.candidates()
                )
            return True
        if (message := update.get("message")) and "chat_shared" in message:
            return self.selector.handle_shared(message)
        if membership := update.get("my_chat_member"):
            chat = membership.get("chat", {}).get("id")
            bot = membership.get("new_chat_member", {}).get("user", {})
            if bot.get("id") != self.access.bot_id:
                return False
            binding = self.access.binding
            if binding is not None and chat == binding.destination.chat_id:
                self.publish(None)
                self.refresh()
            elif chat in self.candidates() and binding is not None:
                self.publish(
                    self.published,
                    tuple(source for source in self.sources if source != chat),
                )
                self.refresh()
        return False

    def offer(self):
        owner = self.registration.owner
        if owner is not None:
            language = (
                self.registration.languages.selected(owner)
                or self.registration.host_language
            )
            if not self.offer_record.exists():
                try:
                    atomic_new(
                        self.pending_offer,
                        lambda file: file.write(json.dumps([owner, language]).encode()),
                    )
                except OSError:
                    pass
                self.next_offer = 0

    def send_offer(self):
        try:
            pending = json.loads(self.pending_offer.read_text(encoding="utf-8"))
            owner, language = pending[:2]
            if not self.registration.is_owner(owner):
                self.pending_offer.unlink(missing_ok=True)
                return
            deadline, rate_limits = pending[2:] if len(pending) == 4 else (0, 0)
            if rate_limits >= MAX_OFFER_RATE_LIMITS:
                return float("inf")
            if deadline > time():
                return deadline
            atomic_new(self.offer_record, lambda file: file.write(b"offered\n"))
        except FileExistsError:
            self.pending_offer.unlink(missing_ok=True)
            return
        except (OSError, ValueError, TypeError):
            return
        try:
            self.request(
                "sendMessage",
                {
                    "chat_id": owner,
                    "text": translate(language, "channel_setup_offer"),
                    "reply_markup": {
                        "inline_keyboard": [
                            [notification_button(self.username, language)]
                        ]
                    },
                    "disable_notification": True,
                },
                timeout=5,
                background=True,
            )
        except RequestNotSent:
            self.offer_record.unlink(missing_ok=True)
            return
        except HTTPError as error:
            with error:
                _, delay = telegram_error(error)
            if error.code == 429:
                deadline = time() + max(delay, 1)
                try:
                    write_json(
                        self.pending_offer,
                        [owner, language, deadline, rate_limits + 1],
                    )
                    self.offer_record.unlink(missing_ok=True)
                except OSError:
                    # Keep the deduplication marker if the retry could not be recorded.
                    return
                return deadline
        except (HTTPException, OSError):
            pass
        self.pending_offer.unlink(missing_ok=True)
