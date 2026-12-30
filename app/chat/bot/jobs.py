"""Prepare, queue, and deliver image jobs."""

import hashlib
import html
import logging
import time
from concurrent.futures import Future
from contextlib import ExitStack
from copy import deepcopy
from functools import partial
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryFile
from urllib.error import HTTPError

from app.chat.covers import KEEP_SECONDS, cover_owner
from app.chat.delivery import PreparedImage, PreparedReply
from app.chat.photos import send_original, send_photo
from app.chat.progress import Progress
from app.comfy import state
from app.comfy.api import ComfyError
from app.comfy.images import add_hires, output_file, place_images
from app.comfy.jobs import (
    Cancelled,
    fetch_render_image,
    matching_render_path,
    render,
    render_image_name,
)
from app.comfy.models import (
    host_upscaler,
    load_workflow,
    restore_hires_upscalers,
    use_current_upscalers,
)
from app.comfy.process import start_comfy
from app.comfy.tagger import describe, tag_image
from app.messaging.errors import RequestNotSent
from app.messaging.telegram_api import delivery_uncertain, download, reply_target
from app.messaging.telegram_api import request as telegram_request
from app.status import status
from app.storage.output_folders import (
    IMAGE_CODE,
    LOCATION_RECORD,
    group_number,
    topic_number,
    write_location,
)
from app.workflow.canvas import HIRES_SWITCH, graph_nodes, load_graph_with_base
from app.workflow.content_filter import ContentFilter, normalize_term
from app.workflow.prompts import (
    apply_group_prompts,
    positive_prompts,
    reroll,
    settle_bot_prompts,
    tidy_prompt,
)
from app.workflow.upscale import dynamic_upscaler


class Jobs:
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
        detail=False,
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
            detail=detail,
        )
        return True

    def queue_image_reply(
        self, reply, workflow, job, *, spoiler=False, detail=False, **submission
    ):
        preferred, _ = self.upscale_selection(reply.get("message_thread_id"))
        if preferred or dynamic_upscaler(workflow) or host_upscaler():
            job = partial(job, can_upscale=True)
        if detail:
            job = partial(job, detail=True)
        self.queue_job(reply, job, workflow, spoiler=spoiler, **submission)

    def queue_job(self, reply, job, argument, **submission):
        waiting = self.idle.pending_render()
        text = self.tr("waiting", count=waiting) if waiting else self.tr("received")
        progress = Progress(self.api, reply, text, self.tr, **submission)
        if self.delivery is None:
            future = self.renderer.submit(job, reply, argument, progress)
            self.idle.jobs.append(future)
        else:
            progress.defer_final = self.delivery.defer_final
            progress.edit_timeout = self.delivery.edit_timeout
            future = Future()

            def prepare():
                if not future.set_running_or_notify_cancel():
                    return
                try:
                    result = job(reply, argument, progress)
                    if result is None:
                        future.set_result(None)
                    else:
                        self.delivery.add(self, reply, progress, result, future)
                except Exception as error:
                    logging.error(
                        "Could not prepare a reply (%s)", type(error).__name__
                    )
                    future.set_exception(error)

            self.idle.track(future, self.renderer.submit(prepare))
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
        elif future.cancel():  # 還在排隊
            progress.closed = time.monotonic()  # Skip waiting button updates.
            progress.show(self.tr("cancelled"), final=True)
        else:
            progress.cancel()
            if self.delivery is not None:
                self.delivery.wake()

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
                    detail=True,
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
        self,
        reply,
        workflow,
        progress,
        *,
        can_upscale=False,
        content_filter=None,
        detail=False,
    ):
        def work():
            start_comfy(progress)
            painting.enter_context(status.doing("detail" if detail else "paint"))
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
            result = PreparedReply(can_upscale=can_upscale, total=len(images))
            try:
                for image, output_ref in images:
                    try:
                        result.images.append(
                            self.prepare_image(image, output_ref, code, progress)
                        )
                    except (ComfyError, OSError):
                        result.unavailable += 1
                        logging.warning("Could not retrieve a ComfyUI image")
                progress.check()
            except BaseException:
                result.release()
                raise
            return result

        with ExitStack() as painting:
            return self.finish(work, reply, progress)

    def prepare_image(self, image, output_ref, code, progress):
        content = fetch_render_image(image, progress)
        path = matching_render_path(image, content)
        buttons = code is not None
        if path is not None and buttons:
            output = state.OUTPUT
            tagged = IMAGE_CODE.search(path.name)
            try:
                buttons = (
                    path.is_relative_to(output)
                    and write_location(
                        output,
                        state.DATA / LOCATION_RECORD,
                        tagged[1] if tagged else "",
                    )
                    and state.OUTPUT == output
                )
            except (OSError, ValueError) as error:
                buttons = False
                logging.warning(
                    "Could not confirm the image location (%s)", type(error).__name__
                )
        if image["type"] == "temp":
            return PreparedImage(None, output_ref, content=content)
        notice = None
        if path is None or not buttons:
            notice = (
                "image_buttons_unavailable" if buttons else "image_location_unknown"
            )
        if path is not None:
            return PreparedImage(
                str(path),
                output_ref,
                digest=hashlib.sha256(content).hexdigest(),
                buttons=buttons,
                notice=notice,
            )
        file = TemporaryFile()  # The system removes it, however the Bot ends.
        try:
            file.write(content)
        except OSError:
            file.close()
            raise
        return PreparedImage(None, output_ref, file=file, notice=notice)

    def deliver(
        self, reply, progress, result, *, connect_limit=None, resend=lambda: True
    ):
        if result.text is not None:
            if result.uncertain_attempts == 2:
                return self.tr("tag_delivery_uncertain")
            progress.begin_send()
            try:
                result.message_id = telegram_request(
                    self.api,
                    "sendMessage",
                    {**reply, "parse_mode": "HTML", "text": result.text},
                    **(
                        {}
                        if connect_limit is None
                        else {"connect_limit": connect_limit}
                    ),
                )["result"]["message_id"]
                if self.delivery is not None:
                    self.delivery.connected()
            except (HTTPException, OSError) as error:
                if connect_limit is None or not delivery_uncertain(error):
                    raise
                result.uncertain_attempts = (
                    result.uncertain_attempts + 1 if resend() else 2
                )
                if result.uncertain_attempts == 2:
                    status.failed("job_failed")
                raise RequestNotSent("Telegram reply interrupted") from error
            return
        while result.next_image < len(result.images):
            progress.check()
            image = result.images[result.next_image]
            try:
                content = image.read()
                message, covered = send_photo(
                    self.api,
                    reply,
                    Path(image.path) if image.buttons else None,
                    self.tr,
                    image.output_ref,
                    image_bytes=content,
                    progress=progress,
                    can_upscale=result.can_upscale,
                    cover=progress.cover,
                    owner=progress.owner,
                    connect_limit=connect_limit,
                )
            except ComfyError:
                result.unavailable += 1
                logging.warning("ComfyUI returned an invalid image")
            except (HTTPException, OSError, ValueError) as error:
                if connect_limit is not None and (
                    isinstance(error, RequestNotSent)
                    or isinstance(error, HTTPError)
                    and error.code == 429
                ):
                    raise
                if connect_limit is not None and delivery_uncertain(error):
                    image.uncertain_attempts = (
                        image.uncertain_attempts + 1 if resend() else 2
                    )
                    if image.uncertain_attempts == 2:
                        image.content = None
                        result.next_image += 1
                        if result.next_image == len(result.images):
                            status.failed("telegram_failed")
                    raise RequestNotSent("Telegram photo interrupted") from error
                logging.error(
                    "Telegram photo delivery failed (%s)",
                    getattr(error, "code", type(error).__name__),
                )
            else:
                image.message_id = message["message_id"]
                if self.delivery is not None:
                    self.delivery.connected()
                status.delivered()
                self.covers.add_photo(self, message, progress.cover, covered)
                if image.notice and not self.image_buttons_notice:
                    self.send_image_notice(reply, image.notice)
            finally:
                content = None
            image.content = None
            result.next_image += 1
        sent = result.sent_count
        if any(image.uncertain_attempts == 2 for image in result.images):
            if result.images[-1].uncertain_attempts != 2:
                status.failed("telegram_failed")
            if result.total == 1:
                return self.tr("image_delivery_uncertain")
            return self.tr("telegram_partial_uncertain", sent=sent, total=result.total)
        if not sent:
            key = "image_retrieve_failed" if result.unavailable else "telegram_failed"
            status.failed(key)
            return self.tr(key)
        if sent < result.total:
            status.failed("telegram_failed")
            return self.tr("telegram_partial", sent=sent, total=result.total)

    def send_image_notice(self, reply, notice):
        try:
            telegram_request(
                self.api, "sendMessage", {**reply, "text": self.tr(notice)}, timeout=10
            )
        except (HTTPException, OSError):
            logging.warning("Could not send the missing image buttons notice")
        else:
            self.image_buttons_notice = True

    def describe_and_reply(self, reply, request, progress):
        def work():
            file_id, threshold = request
            text = describe(download(self.api, file_id), threshold, progress)
            progress.check()
            return PreparedReply(
                text=f"{self.tr('image_prompt')} ({self.tr('copy')})\n<code>{html.escape(text) or self.tr('no_tags')}</code>"
            )

        return self.finish(work, reply, progress)

    def finish(self, work, reply, progress, *, delivery=False):
        try:
            notice = work()
            if isinstance(notice, PreparedReply):
                if self.delivery is not None:
                    return notice
                result = notice
                try:
                    notice = self.deliver(reply, progress, result)
                finally:
                    result.release()
            if notice:
                progress.show(notice, final=True)
                return
            progress.close()
            logging.info(
                "Replied to Telegram message %s",
                reply["reply_parameters"]["message_id"],
            )
            status.finished()
        except Cancelled:
            progress.show(self.tr("cancelled"), final=True)
        except ComfyError as error:
            status.failed("job_failed" if error.values else str(error))
            text = self.tr(str(error), **error.values)
            progress.show(f"❌ {text}", final=True)
        except HTTPError as error:
            if delivery and error.code == 429:
                raise
            status.failed("telegram_failed")
            logging.error("Telegram upload failed (HTTP %s)", error.code)
            progress.show(self.tr("telegram_failed"), final=True)
        except Exception as error:  # 執行緒內的例外不記錄就會消失
            if delivery and isinstance(error, RequestNotSent):
                raise
            status.failed("job_failed")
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
