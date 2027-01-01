"""Exercise job recovery through real HTTP transports on isolated loopback servers."""

import errno
import json
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, suppress
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app import main
from app.chat import saved_jobs
from app.chat.bot import Bot
from app.chat.delivery import PreparedImage, PreparedReply
from app.chat.saved_jobs import SavedJob, restore_job
from app.comfy import state
from app.comfy.api import request_json
from app.messaging.telegram_ptb import PtbTransport
from app.translations import translate
from tests.test_saved_jobs import (
    GROUP,
    OTHER,
    Session,
    callback,
    reply,
    wait_for,
    workflow,
)


@contextmanager
def endpoint(receive):
    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            payload = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            code, body = receive(self.command, self.path, self.headers, payload)
            if code is None:
                return  # Close the connection before sending a response.
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)

        do_GET = do_POST = respond

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join()


def fields_from(headers, payload):
    if not payload:
        return {}
    content_type = headers["Content-Type"]
    if content_type.startswith("multipart/"):
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + payload
        )
        fields = {
            part.get_param("name", header="content-disposition"): part.get_payload(
                decode=True
            ).decode()
            for part in message.iter_parts()
            if part.get_filename() is None
        }
    else:
        fields = {key: values[0] for key, values in parse_qs(payload.decode()).items()}
    for key in (
        "chat_id",
        "message_id",
        "message_thread_id",
        "reply_parameters",
        "offset",
        "limit",
        "has_spoiler",
        "user_id",
    ):
        if key in fields:
            fields[key] = json.loads(fields[key])
    return fields


def opaque(job):
    return job.path.stem.split("-")[1]


def jobs_message(number, chat=GROUP, topic=11):
    return {
        "update_id": number,
        "message": {
            "message_id": number,
            "message_thread_id": topic,
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "from": {"id": 7},
            "text": "/jobs@fixture_bot",
        },
    }


class JobRecoveryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.session = Session(Path(folder.name).resolve())
        self.session.settings(GROUP)
        self.session.settings(OTHER)
        self.history, self.pending, self.running = {}, set(), set()
        self.engine_calls, self.accepted = [], []
        self.exact_cancel = True
        self.reject_upload = None
        self.finish_at_cancel = False
        self.reconnect = False
        self.telegram_errors = []

    def engine(self, method, url, _headers, data):
        path = urlsplit(url)
        self.engine_calls.append(
            (method, path.path, json.loads(data) if data else None)
        )
        if method == "GET" and path.path == "/queue":
            return 200, {
                "queue_running": [[0, job] for job in self.running.copy()],
                "queue_pending": [[1, job] for job in self.pending.copy()],
            }
        if method == "GET" and path.path.startswith("/history/"):
            prompt = path.path.split("/")[-1]
            if prompt in self.history:
                return 200, {prompt: self.history[prompt]}
            return (404 if prompt in self.pending else 200), {}
        if method == "GET" and path.path == "/view":
            args = parse_qs(path.query)
            subfolder = args.get("subfolder", [""])[0]
            image = self.session.output / subfolder / args["filename"][0]
            return 200, image.read_bytes()
        if method == "POST" and path.path == "/prompt":
            return 200, {"prompt_id": f"prompt-{json.loads(data)['seed']}"}
        if method == "POST" and path.path.startswith("/api/jobs/"):
            if not self.exact_cancel:
                return 405, {}
            prompt = path.path.split("/")[3]
            if self.finish_at_cancel and prompt == "exact-a":
                self.running.discard(prompt)
            if prompt not in self.pending | self.running:
                return 404, {}
            self.pending.discard(prompt)
            self.running.discard(prompt)
            return 200, {"cancelled": True}
        if method == "POST" and path.path == "/queue":
            self.pending.difference_update(json.loads(data)["delete"])
            return 200, {}
        return 404, {}

    def telegram(self, _method, path, headers, data):
        method = path.split("/")[-1]
        fields = fields_from(headers, data)
        if method == "getUpdates" and self.reconnect:
            self.reconnect = False
            return 502, {"ok": False, "error_code": 502}
        if method == "sendPhoto":
            number = fields["reply_parameters"]["message_id"]
            if self.reject_upload == number:
                return 429, {
                    "ok": False,
                    "error_code": 429,
                    "parameters": {"retry_after": 120},
                }
            self.accepted.append(
                (number, fields["chat_id"], fields["message_thread_id"])
            )
        try:
            response = self.session.request(None, method, fields)
        except AssertionError as error:
            self.telegram_errors.append(error)
            self.session.stop()
            return 500, {"ok": False, "error_code": 500}
        return 200, {"ok": True, **response}

    def remember_result(self, prompt, *names):
        for index, name in enumerate(names):
            self.session.image(self.session.output / name, index)
        self.history[prompt] = {
            "status": {"status_str": "success", "completed": True},
            "outputs": {
                "3": {
                    "images": [
                        {"filename": name, "subfolder": "", "type": "output"}
                        for name in names
                    ]
                }
            },
        }

    def poll(self, dispatch=None):
        self.session.deadline = time.monotonic() + 10
        with (
            endpoint(self.telegram) as telegram_port,
            endpoint(self.engine) as engine_port,
            patch.multiple(state, COMFY_HOST="127.0.0.1", COMFY_PORT=str(engine_port)),
            patch.object(SavedJob, "leaving", False),
            PtbTransport(
                poll_options={"trust_env": False}, api_options={"trust_env": False}
            ) as transport,
        ):
            self.session.poll(
                dispatch,
                transport=transport,
                api=f"http://127.0.0.1:{telegram_port}/botFIXTURE",
                engine_http=True,
            )
        self.assertEqual(self.telegram_errors, [])

    def messages(self, method):
        return [fields for action, fields in self.session.requests if action == method]

    def edited(self, number, key):
        return any(
            message["message_id"] == number + 100
            and message["text"] == translate("en", key)
            for message in self.messages("editMessageText")
        )

    def recovery_cancel(self, number):
        message_id = number + 100
        self.assertFalse(
            any(
                message["message_id"] == message_id
                for message in self.messages("deleteMessage")
            )
        )
        notice = next(
            message
            for message in self.messages("editMessageText")
            if message["message_id"] == message_id
            and message["text"] == translate("en", "job_needs_recovery")
        )
        return next(
            button["callback_data"]
            for row in json.loads(notice["reply_markup"])["inline_keyboard"]
            for button in row
            if button["callback_data"].startswith("cancel:")
        )

    def test_completed_render_recovers_after_connection_loss_in_same_poll_session(self):
        session = self.session
        job = session.seed(72)
        render = session.render

        def interrupted(graph, progress):
            try:
                return render(graph, progress)
            finally:
                progress.prompt_id = None  # The CLI clears its active prompt on exit.

        def complete_then_disconnect(seed):
            self.remember_result(f"prompt-{seed}", "completed-during-interruption.png")
            self.reconnect = True
            raise ConnectionError("Fixture render connection closed")

        session.on_render = complete_then_disconnect
        session.on_poll = session.finish
        with (
            patch.object(session, "render", interrupted),
            patch.object(
                main, "time", SimpleNamespace(sleep=lambda _: time.sleep(0.05))
            ),
        ):
            self.poll()

        self.assertEqual(session.renders, [72])
        self.assertIn(("GET", "/history/prompt-72", None), self.engine_calls)
        self.assertEqual(self.accepted, [(72, GROUP, 11)])
        self.assertFalse(job.path.exists())

    def test_running_render_survives_engine_disconnect_while_waiting_jobs_submit(self):
        session = self.session
        for number in (74, 75, 76):
            session.seed(number)
        prompt = "prompt-74"
        disconnected = False
        engine = self.engine

        def first_history_disconnect(method, url, headers, data):
            nonlocal disconnected
            if url == f"/history/{prompt}" and not disconnected:
                disconnected = True
                return None, None
            return engine(method, url, headers, data)

        def interrupt_original(seed):
            if seed == 74:
                self.running.add(prompt)
                raise ConnectionError("Fixture render connection closed")

        def finish_original_after_waiting_jobs(fields):
            if (
                prompt in self.running
                and self.edited(74, "job_waiting_engine")
                and (76, GROUP, 11) in self.accepted
            ):
                self.remember_result(prompt, "original-after-interruption.png")
                self.running.remove(prompt)
            return session.finish(fields)

        session.on_render = interrupt_original
        session.on_poll = finish_original_after_waiting_jobs
        with patch.object(self, "engine", first_history_disconnect):
            self.poll()

        self.assertTrue(disconnected)
        self.assertEqual(session.renders, [74, 75, 76])
        self.assertEqual(
            self.accepted, [(75, GROUP, 11), (76, GROUP, 11), (74, GROUP, 11)]
        )
        self.assertEqual(list(session.store.read()), [])

    def test_ambiguous_live_history_preserves_original_record(self):
        session = self.session
        job = session.seed(77)

        def mismatched_history(seed):
            prompt = f"prompt-{seed}"
            self.remember_result(prompt, "different-job.png")
            self.history[prompt]["prompt"] = [0, "different-id"]
            raise ConnectionError("Fixture render connection closed")

        session.on_render = mismatched_history
        session.on_poll = session.finish
        self.poll()

        self.assertEqual(session.renders, [77])
        history_calls = [
            route for _, route, _ in self.engine_calls if route != "/queue"
        ]
        self.assertEqual(history_calls, ["/history/prompt-77"])
        self.assertEqual(self.accepted, [])
        self.assertTrue(self.edited(77, "job_needs_recovery"))
        (record,) = session.store.read()
        self.assertEqual(record.path, job.path)
        self.assertEqual(record.data["stage"], "running")
        self.assertEqual(record.data["prompt_id"], "prompt-77")
        self.assertEqual(self.recovery_cancel(77), f"cancel:{opaque(job)}")

    def test_reconnect_drains_backlog_then_rechecks_completed_observations(self):
        session = self.session
        verified = session.seed(74, stage="running", prompt_id="original-74")
        verified.rendered(
            PreparedReply(
                total=2,
                images=[
                    PreparedImage(None, ("3", 0, 2), message_id=500),
                    PreparedImage(None, ("3", 1, 2)),
                ],
            )
        )
        cancelled = session.seed(75, stage="running", prompt_id="original-75")
        ambiguous = session.seed(76, stage="running", prompt_id="original-76")
        no_id = session.seed(77, stage="running")
        self.history["original-76"] = {"status": {"completed": False}}
        healthy_polls = 0
        lookup_times, fetched = [], []
        engine = self.engine

        def transient_engine_failure(method, url, headers, data):
            path = urlsplit(url)
            if path.path == "/history/original-74" and "original-74" in self.history:
                lookup_times.append(time.monotonic())
                if len(lookup_times) == 1:
                    self.engine_calls.append((method, path.path, None))
                    return 503, {}
            if path.path == "/view":
                fetched.append(parse_qs(path.query)["filename"][0])
            return engine(method, url, headers, data)

        def updates(fields):
            nonlocal healthy_polls
            offset = fields["offset"]
            if not offset:
                return [jobs_message(1)]
            self.assertLess(time.monotonic(), session.deadline)
            if offset == 2:
                if not session.idle.pending():
                    healthy_polls += 1
                    if healthy_polls == 3:
                        for number in (74, 75, 76, 77):
                            self.recovery_cancel(number)
                        self.remember_result("original-74", "sent.png", "verified.png")
                        self.remember_result("original-75", "cancelled.png")
                        self.reconnect = True
                    elif healthy_polls == 4:
                        return [{"update_id": n} for n in range(2, 102)]
            elif offset == 102:
                self.assertEqual(self.accepted, [])
                self.assertEqual(
                    self.engine_calls.count(("GET", "/history/original-74", None)), 2
                )
                return [
                    callback(102, self.recovery_cancel(75), 175, thread=11),
                    callback(
                        103,
                        "cover:on:7",
                        174,
                        thread=11,
                        reply_markup={
                            "inline_keyboard": [[{"callback_data": "cover:on:7"}]]
                        },
                    ),
                ]
            elif self.accepted and not session.idle.pending():
                healthy_polls += 1
                if healthy_polls == 8:
                    session.stop()
            time.sleep(0.01)
            return []

        session.on_poll = updates
        with (
            patch.object(self, "engine", transient_engine_failure),
            patch.object(
                main, "time", SimpleNamespace(sleep=lambda _: time.sleep(0.05))
            ),
        ):
            self.poll()

        self.assertEqual(self.accepted, [(74, GROUP, 11)])
        self.assertEqual(fetched, ["verified.png"])
        first_lookup, second_lookup = lookup_times
        self.assertGreaterEqual(second_lookup - first_lookup, 1)
        (photo,) = self.messages("sendPhoto")
        self.assertTrue(photo["has_spoiler"])
        self.assertCountEqual(
            [
                route
                for method, route, _ in self.engine_calls
                if method == "GET" and route.startswith("/history/")
            ],
            ["/history/original-74"] * 4
            + ["/history/original-75"] * 2
            + ["/history/original-76"] * 2,
        )
        self.assertEqual(
            [
                (route, data)
                for method, route, data in self.engine_calls
                if method == "POST"
            ],
            [
                ("/api/jobs/original-75/cancel", {}),
                ("/queue", {"delete": ["original-75"]}),
            ],
        )
        self.assertEqual(session.renders, [])
        self.assertFalse(verified.path.exists() or cancelled.path.exists())
        self.assertEqual(
            {saved.path for saved in session.store.read()}, {ambiguous.path, no_id.path}
        )

    def test_reconnect_rechecks_after_in_flight_preparation_finishes(self):
        session = self.session
        job = session.seed(77, stage="running", prompt_id="original-77")
        preparing = threading.Event()
        drained = threading.Event()
        prepare = Bot.prepare_job
        retry = Bot.retry_recoveries
        initial_future = None
        disconnected = False
        healthy_polls = 0
        history_call = ("GET", "/history/original-77", None)

        def pause_preparation(group, *args, **options):
            if options.get("recovering") and not preparing.is_set():
                preparing.set()
                self.assertTrue(drained.wait(5))
            return prepare(group, *args, **options)

        def scan(group):
            nonlocal initial_future
            if group.chat_id == GROUP and not drained.is_set():
                initial_future, progress = group.running[177]
                self.assertFalse(initial_future.done())
                self.assertFalse(progress.needs_recovery)
                self.assertEqual(self.engine_calls.count(history_call), 2)
                retry(group)
                self.assertIs(group.running[177][0], initial_future)
                self.remember_result("original-77", "completed-during-preparation.png")
                drained.set()
            else:
                retry(group)

        def updates(fields):
            nonlocal disconnected, healthy_polls
            if not fields["offset"]:
                return [jobs_message(1)]
            if not disconnected:
                self.assertTrue(preparing.wait(5))
                disconnected = self.reconnect = True
                return []
            if drained.is_set():
                wait_for(initial_future.done)
                healthy_polls += 1
                if healthy_polls > 3:
                    return session.finish(fields)
            return []

        session.on_poll = updates
        with (
            patch.object(Bot, "prepare_job", pause_preparation),
            patch.object(Bot, "retry_recoveries", scan),
            patch.object(main, "time", SimpleNamespace(sleep=lambda _: None)),
        ):
            self.poll()

        self.assertTrue(drained.is_set())
        self.assertEqual(self.engine_calls.count(history_call), 3)
        self.assertFalse(any(method == "POST" for method, _, _ in self.engine_calls))
        self.assertEqual(session.renders, [])
        self.assertEqual(self.accepted, [(77, GROUP, 11)])
        self.assertFalse(job.path.exists())

    def test_transient_history_errors_retry_until_original_result_is_available(self):
        session = self.session
        job = session.seed(75, stage="running", prompt_id="original-75")
        self.remember_result("original-75", "completed-despite-probe-errors.png")
        engine = self.engine
        requests = 0

        def temporarily_unavailable(method, url, headers, data):
            nonlocal requests
            if method == "GET" and url == "/history/original-75":
                requests += 1
                if requests <= 4:
                    return 503, {}
            return engine(method, url, headers, data)

        session.on_poll = session.finish
        with (
            patch.object(self, "engine", temporarily_unavailable),
            patch.object(state, "TIMEOUT", 10),
        ):
            self.poll()

        self.assertEqual(requests, 5)
        self.assertEqual(session.renders, [])
        self.assertEqual(self.accepted, [(75, GROUP, 11)])
        self.assertFalse(self.edited(75, "job_needs_recovery"))
        self.assertFalse(job.path.exists())

    def test_locked_queued_checkpoint_submits_once_after_release_and_restart(self):
        self.assert_failed_checkpoint_recovers(winerror=32, expected_attempts=4)

    def test_denied_queued_checkpoint_submits_once_after_restart(self):
        self.assert_failed_checkpoint_recovers(winerror=5, expected_attempts=1)

    def assert_failed_checkpoint_recovers(self, *, winerror, expected_attempts):
        session = self.session
        job = session.seed(73)
        before = job.path.read_bytes()
        replace = Path.replace
        attempts = 0

        def reject_replace(temp, target):
            nonlocal attempts
            if target == job.path:
                attempts += 1
                error = PermissionError("Fixture Windows replace failure")
                error.winerror = winerror
                error.filename2 = str(target)
                raise error
            return replace(temp, target)

        def submit(seed):
            request_json(
                f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/prompt", {"seed": seed}
            )

        def submit_then_disconnect(seed):
            submit(seed)
            raise ConnectionError("Fixture render connection closed")

        session.on_render = submit_then_disconnect
        session.on_poll = session.finish
        with (
            patch.object(Path, "replace", reject_replace),
            patch.object(saved_jobs, "WINDOWS", True),
            patch.object(saved_jobs, "windows_delete_probe", return_value=5) as probe,
        ):
            self.poll()
        self.assertEqual(attempts, expected_attempts)
        if winerror == 5:
            probe.assert_called_once_with(job.path)
        else:
            probe.assert_not_called()
        self.assertTrue(self.edited(73, "job_needs_recovery"))
        self.assertEqual(job.path.read_bytes(), before)
        self.assertFalse(any(method == "POST" for method, _, _ in self.engine_calls))

        session.on_render = submit
        self.poll()
        submissions = [call for call in self.engine_calls if call[1] == "/prompt"]
        self.assertEqual(submissions, [("POST", "/prompt", {"seed": 73})])
        self.assertEqual(self.accepted, [(73, GROUP, 11)])
        self.assertFalse(job.path.exists())

    def test_missing_initial_record_does_not_block_render(self):
        session = self.session
        session.on_poll = lambda fields: (
            [jobs_message(1)] if not fields["offset"] else session.finish(fields)
        )

        def dispatch(_update, groups, *_args):
            group = groups[GROUP]
            group.queue_job(reply(78), group.render_and_reply, workflow(78))

        with patch.object(saved_jobs, "write_json", side_effect=PermissionError):
            self.poll(dispatch)

        self.assertEqual(session.renders, [78])
        self.assertEqual(self.accepted, [(78, GROUP, 11)])
        self.assertEqual(list(session.store.read()), [])

    def test_failed_rendered_checkpoint_replays_from_running_evidence(self):
        session = self.session
        update = {"update_id": 940}
        dispatched = []
        snapshots = {}
        replace = Path.replace

        def dispatch(item, groups, *_):
            dispatched.append(item["update_id"])
            group = groups[GROUP]
            for number in (78, 79):
                group.queue_job(reply(number), group.render_and_reply, workflow(number))
            return True

        def stop_before_ack(fields):
            if not fields["offset"]:
                return [update]
            wait_for(lambda: not session.idle.pending())
            raise main.StopPolling

        def deny_checkpoints(temp, target):
            if target.parent == session.store.folder:
                data = json.loads(temp.read_bytes())
                if data["stage"] == "rendered":
                    snapshots.setdefault(target, target.read_bytes())
                    raise PermissionError(errno.EACCES, "fixture rendered denial")
                if data["prompt_id"] == "prompt-79":
                    raise PermissionError(errno.EACCES, "fixture prompt ID denial")
            return replace(temp, target)

        session.on_poll = stop_before_ack
        with patch.object(Path, "replace", autospec=True, side_effect=deny_checkpoints):
            session.poll(dispatch)
        self.assertEqual(session.renders, [78, 79])
        self.assertEqual([receipt[0] for receipt in session.receipts], [78, 79])
        records = list(session.store.read())
        self.assertEqual(
            [(record.data["stage"], record.data["prompt_id"]) for record in records],
            [("running", "prompt-78"), ("running", None)],
        )

        session.on_poll = lambda fields: (
            [update] if not fields["offset"] else session.finish(fields)
        )
        self.poll(dispatch)

        self.assertEqual(dispatched, [940])
        self.assertEqual(session.renders, [78, 79])
        self.assertEqual(self.accepted, [])
        self.assertEqual(
            [call for call in self.engine_calls if call[1].startswith("/history/")],
            [("GET", "/history/prompt-78", None)] * 2,
        )
        self.assertFalse(any(method == "POST" for method, _, _ in self.engine_calls))
        pending = {
            message["message_id"]
            for message in self.messages("editMessageText")
            if message["text"] == translate("en", "job_needs_recovery")
        }
        for record in records:
            self.assertEqual(record.path.read_bytes(), snapshots[record.path])
            self.assertIn(record.data["progress_id"], pending)

    def test_pending_history_files_and_unknown_work_across_reconnect_and_restart(self):
        session = self.session
        waiting = session.seed(31, stage="running", prompt_id="original-pending")
        self.pending.add("original-pending")
        session.seed(32, group=OTHER, stage="running", prompt_id="original-success")
        self.remember_result("original-success", "partial-a.png", "partial-b.png")
        session.rendered(33)
        missing = session.rendered(34, missing=True)
        no_id = session.seed(35, stage="running")
        other_topic = session.seed(36, stage="running", thread=12)
        other_chat = session.seed(37, stage="running", group=OTHER)
        wrong_history = session.seed(38, stage="running", prompt_id="unknown")
        self.history["unknown"] = {
            "status": {"status_str": "success", "completed": False}
        }
        snapshots = {
            job.path: job.path.read_bytes()
            for job in (missing, no_id, other_topic, other_chat, wrong_history)
        }
        disconnected = False

        def first_poll(fields):
            nonlocal disconnected
            if not fields["offset"]:
                return [jobs_message(1)]
            if self.reject_upload == 32 and not disconnected:
                disconnected = self.reconnect = True
            if (
                "original-pending" in self.pending
                and (33, GROUP, 11) in self.accepted
                and disconnected
                and any(
                    fields["message_id"] == 131
                    and fields["text"] == translate("en", "job_waiting_engine")
                    for fields in self.messages("editMessageText")
                )
            ):
                self.pending.remove("original-pending")
                self.remember_result("original-pending", "original.png")
            return session.finish(fields)

        # Set the rate limit before replying to the first successful upload,
        # so that the second send cannot race ahead of the polling thread.
        telegram = self.telegram

        def reject_second(*args):
            code, result = telegram(*args)
            if self.accepted.count((32, OTHER, 11)) == 1 and args[1].endswith(
                "/sendPhoto"
            ):
                self.reject_upload = 32
            return code, result

        def stop_after_pending(fields):
            if (31, GROUP, 11) in self.accepted:
                session.stop()
                return []
            return first_poll(fields)

        # The two recovered jobs that can send immediately must do so before the
        # pending original is allowed to finish.
        session.on_poll = stop_after_pending
        handle_update = main.handle_update

        def dispatch(update, groups, *args):
            if update["update_id"] == 1:
                duplicate = SavedJob(waiting.path, json.loads(waiting.path.read_text()))
                restore_job(duplicate, groups[GROUP], self.fail, 42, {}, self.fail)
            return handle_update(update, groups, *args)

        with (
            patch.object(self, "telegram", reject_second),
            patch.object(
                main, "time", SimpleNamespace(sleep=lambda _: time.sleep(0.05))
            ),
        ):
            self.poll(dispatch)
        self.assertFalse(waiting.path.exists())
        partial = next(
            job
            for job in session.store.read()
            if job.data["reply"]["reply_parameters"]["message_id"] == 32
        )
        self.assertIsNotNone(partial.result().images[0].message_id)
        self.assertIsNone(partial.result().images[1].message_id)
        self.assertEqual(self.accepted.count((32, OTHER, 11)), 1)
        initial_list = self.messages("sendMessage")[0]["text"]
        for job in (waiting, missing, no_id, wrong_history):
            self.assertIn(opaque(job), initial_list)
        for excluded in (other_chat, other_topic):
            self.assertNotIn(opaque(excluded), initial_list)
        for excluded in ("prompt", ".png", "original-pending", "-101"):
            self.assertNotIn(excluded, initial_list)
        self.assertTrue(
            any(
                fields["message_id"] == 131
                and fields["text"] == translate("en", "job_waiting_engine")
                for fields in self.messages("editMessageText")
            )
        )

        self.reject_upload = None
        session.on_poll = session.finish
        self.poll()
        self.assertEqual(self.accepted.count((32, OTHER, 11)), 2)
        self.assertEqual(self.accepted.count((33, GROUP, 11)), 1)
        self.assertEqual(self.accepted.count((31, GROUP, 11)), 1)
        self.assertEqual(session.renders, [])
        self.assertFalse(any(method == "POST" for method, _, _ in self.engine_calls))
        self.assertEqual(
            {job.path: job.path.read_bytes() for job in session.store.read()}, snapshots
        )

    def test_changed_output_between_photos_preserves_first_receipt(self):
        session = self.session
        seed = session.seed(41, stage="running", prompt_id="changed-output")
        self.remember_result("changed-output", "first.png", "second.png")
        telegram = self.telegram

        def change_after_upload(*args):
            response = telegram(*args)
            if args[1].endswith("/sendPhoto") and len(self.accepted) == 1:
                session.image(session.output / "second.png", 0)
            return response

        session.on_poll = session.finish
        with patch.object(self, "telegram", change_after_upload):
            self.poll()
        (record,) = session.store.read()
        self.assertEqual(record.path, seed.path)
        self.assertIsNotNone(record.result().images[0].message_id)
        self.assertIsNone(record.result().images[1].message_id)
        action = self.recovery_cancel(41)
        self.assertEqual(action, f"cancel:{opaque(seed)}")
        before = record.path.read_bytes()

        self.poll()
        self.assertEqual(record.path.read_bytes(), before)
        self.assertEqual(self.accepted, [(41, GROUP, 11)])
        self.assertEqual(session.renders, [])

    def test_partial_delivery_recovery_message_accepts_only_scoped_cancel(self):
        session = self.session
        job = session.seed(42, stage="running", prompt_id="partial")
        self.remember_result("partial", "first.png", "second.png")
        telegram = self.telegram

        def change_after_upload(*args):
            response = telegram(*args)
            if args[1].endswith("/sendPhoto"):
                session.image(session.output / "second.png", 0)
            return response

        def updates(fields):
            self.assertLess(time.monotonic(), session.deadline)
            offset = fields["offset"]
            if (
                not offset
                and self.edited(42, "job_needs_recovery")
                and not session.idle.pending()
            ):
                action = self.recovery_cancel(42)
                denied = callback(3, action, 142, thread=11)
                denied["callback_query"]["from"]["id"] = 8
                return [
                    callback(1, action, 142, thread=12),
                    callback(2, action, 142, chat_id=OTHER, thread=11),
                    denied,
                ]
            if offset == 4:
                self.assertTrue(job.path.exists())
                session.members[GROUP] = "administrator"
                admin = callback(4, self.recovery_cancel(42), 142, thread=11)
                admin["callback_query"]["from"]["id"] = 9
                return [admin]
            if offset == 5:
                session.stop()
            time.sleep(0.01)
            return []

        session.on_poll = updates
        with patch.object(self, "telegram", change_after_upload):
            self.poll()

        self.assertEqual(
            {
                fields["callback_query_id"]: fields.get("text")
                for fields in self.messages("answerCallbackQuery")
            },
            {
                "1": translate("en", "finished"),
                "2": translate("en", "finished"),
                "3": translate("en", "cancel_denied"),
                "4": None,
            },
        )
        self.assertTrue(self.edited(42, "cancelled"))
        self.assertFalse(job.path.exists())
        self.assertEqual(self.accepted, [(42, GROUP, 11)])
        self.assertIn(("POST", "/api/jobs/partial/cancel", {}), self.engine_calls)

    def test_cancel_is_exact_and_scoped_on_supported_and_older_engines(self):
        for supported, finished in ((True, False), (False, False), (True, True)):
            with self.subTest(supported=supported, finished=finished):
                self.exact_cancel = supported
                self.finish_at_cancel = finished
                session = self.session
                self.running = {"exact-a", "foreign-running"}
                self.pending = {"exact-b", "foreign-pending"}
                a = session.seed(51, stage="running", prompt_id="exact-a")
                b = session.seed(52, stage="running", prompt_id="exact-b")
                needs = session.seed(53, stage="running")

                def press(number, job, progress, user=7, **scope):
                    update = callback(
                        number, f"cancel:{opaque(job)}", progress, **scope
                    )
                    update["callback_query"]["from"]["id"] = user
                    return update

                updates = [
                    press(1, a, 151, thread=12),
                    press(2, a, 151, chat_id=OTHER, thread=11),
                    press(3, a, 152, thread=11),
                    press(4, a, 151, user=8, thread=11),
                    press(5, b, 152, thread=11),
                    press(6, b, 152, thread=11),
                    press(7, a, 151, thread=11),
                    press(8, needs, 153, thread=11),
                ]

                def poll(fields):
                    if not fields["offset"]:
                        return updates
                    return session.finish(fields)

                session.on_poll = poll
                self.engine_calls.clear()
                session.requests.clear()
                self.poll()
                posts = [
                    (path, data)
                    for method, path, data in self.engine_calls
                    if method == "POST"
                ]
                self.assertCountEqual(
                    posts,
                    [
                        ("/api/jobs/exact-a/cancel", {}),
                        ("/api/jobs/exact-b/cancel", {}),
                        *(
                            []
                            if supported
                            else [
                                ("/queue", {"delete": ["exact-a"]}),
                                ("/queue", {"delete": ["exact-b"]}),
                            ]
                        ),
                        *([("/queue", {"delete": ["exact-a"]})] if finished else []),
                    ],
                )
                self.assertEqual(self.pending, {"foreign-pending"})
                self.assertEqual(
                    self.running,
                    (
                        {"foreign-running"}
                        if supported
                        else {"foreign-running", "exact-a"}
                    ),
                )
                answers = {
                    fields["callback_query_id"]: fields.get("text")
                    for fields in self.messages("answerCallbackQuery")
                }
                self.assertEqual(answers["4"], translate("en", "cancel_denied"))
                for number in ("1", "2", "3", "6"):
                    self.assertEqual(answers[number], translate("en", "finished"))
                self.assertFalse(any(job.path.exists() for job in (a, b, needs)))
                self.assertEqual(self.accepted, [])
