"""Dispatch Telegram group messages and callback queries."""

from app.chat.group_join import JoinResult
from app.comfy.folders import comfy_configured
from app.comfy.jobs import submitter_id
from app.messaging.telegram_api import reply_target, target
from app.messaging.telegram_api import request as telegram_request
from app.translations import DEFAULT_LANGUAGE, translate, user_language


def handle_update(
    update,
    groups,
    create_group,
    api,
    username,
    bot_id=None,
    host_setup=None,
    group_join=None,
):
    if "message" in update:
        message = update["message"]
        chat = message["chat"]
        if chat["type"] not in ("group", "supergroup"):
            return
        text = message.get("text", "").strip()
        parts = text.split(maxsplit=1)
        command, separator, addressed = (
            parts[0].partition("@") if text.startswith("/") else ("", "", "")
        )
        if separator and addressed.casefold() != username.casefold():
            return
        chat_id = chat["id"]
        group = groups.get(chat_id)
        if group is not None and chat.get("is_forum") is True:
            group.bot_id = bot_id
            if group.settings_control.get("creating"):
                if "forum_topic_created" in message and group.note_settings_creation(
                    message
                ):
                    return False
                if "forum_topic_created" in (message.get("reply_to_message") or {}):
                    group.note_settings_creation(message, in_reply=True)
            if (
                command in ("/chat", "/jobs")
                and group.initialized
                and not group.is_jobs_topic(message.get("message_thread_id"))
            ):
                group.redirect_legacy_activity(message)
        if command in ("/chat", "/jobs"):
            return
        join_start = (
            group_join is not None
            and command == "/start"
            and (group is None or not group.initialized)
        )
        check_start = join_start and (
            message.get("sender_chat") is not None
            or not group_join.is_setup_link(parts)
        )
        if not chat.get("is_forum") and not check_start:
            if command == "/start":
                if group is None and host_setup is not None:
                    group = create_group(chat_id)
                if group is not None and host_setup is not None:
                    host_setup.prepare_group_language(group, submitter_id(message))
                hint = (
                    group.tr("enable_topics")
                    if group is not None
                    else translate(DEFAULT_LANGUAGE, "enable_topics")
                )
                telegram_request(
                    api,
                    "sendMessage",
                    {
                        **target(message),
                        "reply_parameters": {"message_id": message["message_id"]},
                        "text": hint,
                    },
                )
            return
        if group is None:
            if command != "/start":
                return
            group = create_group(chat_id)
        group.bot_id = bot_id
        if not group.initialized:
            if command == "/settings" and group.settings_control.get("creating"):
                group.handle_message(message, command)
                return False
            if command != "/start":
                return
            sender = message.get("from") or {}
            sender_chat = message.get("sender_chat")
            if check_start:
                result = group_join.assess_explicit_start(message)
                admin = result.status != "unmanageable"
                if admin and result.status != "ready":
                    group_join.group_result(sender, result, manual=True, group=group)
                    return
            else:
                admin = (
                    sender_chat.get("id") == chat_id
                    if sender_chat is not None
                    else group.admin_status(sender.get("id"))
                )
            if admin is not True:
                if admin is None and join_start:
                    group_join.group_result(
                        sender,
                        JoinResult("retry", chat_id=chat_id),
                        manual=True,
                        group=group,
                    )
                    return
                language = (
                    group.language
                    if group.rooms_file.exists()
                    else user_language(sender.get("language_code"))
                )
                key = (
                    "group_activation_try_again"
                    if admin is None
                    else "group_activation_denied"
                )
                telegram_request(
                    api,
                    "sendMessage",
                    {**reply_target(message), "text": translate(language, key)},
                )
                return
            if join_start and not check_start:
                result = group_join.assess_explicit_start(message, actor_verified=True)
                if result.status != "ready":
                    group_join.group_result(sender, result, manual=True, group=group)
                    return
        thread_id = message.get("message_thread_id")
        if group.is_jobs_topic(thread_id):
            return False
        if group.initialized and (
            command == "/settings" or group.is_control_topic(thread_id)
        ):
            group.handle_message(message, command)
            return False
        if group.initialized and group.is_settings_reply(message):
            return False
        if group.is_unresolved_topic(thread_id):
            if command == "/topic_settings":
                telegram_request(
                    api,
                    "sendMessage",
                    {**target(message), "text": group.tr("topic_session_unavailable")},
                )
            return False
        if group.initialized and not group.is_control_topic(thread_id):
            group.note_topic_name(message)
        if (session := group.topic_sessions.sessions.get(thread_id)) is not None:
            if text and not command:
                reply = reply_target(message)
                if session.source_image is None:
                    group.handle_topic_input(message, text, reply, session)
                else:
                    group.tuning.handle_input(message, text, reply, session)
            return False
        if (
            host_setup is not None
            and command == "/start"
            and (
                not group.initialized
                or group.start_panel_pending
                or not comfy_configured()
            )
        ):
            host_setup.begin(
                group,
                message,
                reply_target(message),
                resume=group.start_panel_pending and comfy_configured(),
            )
            return False
        if thread_id in group.chat_only_topics:
            reply = reply_target(message)
            if command == "/topic_settings" and group.is_message_admin(message):
                group.show_topic_settings(message, reply)
            elif (
                text
                and not command
                and (
                    (
                        pending := group.topic_inputs.get(
                            (message.get("reply_to_message") or {}).get("message_id")
                        )
                    )
                    is not None
                    and pending.owner == message.get("from", {}).get("id")
                )
            ):
                group.handle_topic_input(message, text, reply)
            return False
        already_started = group.initialized and not group.start_panel_pending
        group.handle_message(message, command)
        if group.rooms or group.settings_control.get("creating"):
            groups[chat_id] = group
        if command == "/start" and host_setup is not None:
            host_setup.offer_options(
                group,
                message,
                (target(message) if already_started else reply_target(message)),
            )
        return True
    elif "callback_query" in update:
        query = update["callback_query"]
        if host_setup is not None and query.get("data", "").startswith("host-setup:"):
            host_setup.confirm(query)
            return False
        message = query.get("message")
        if message and message["chat"].get("is_forum"):
            group = groups.get(message["chat"]["id"])
            if group is None or not group.initialized:
                return
            group.bot_id = bot_id
            action = query.get("data", "").partition(":")[0]
            thread_id = message.get("message_thread_id")
            if group.is_control_topic(thread_id):
                group.handle_callback(query)
                return False
            if action == "launch-gpu" and host_setup is not None:
                host_setup.handle_gpu_settings(group, query)
                return False
            if (
                action == "cancel"
                or action == "cover"
                and not message.get("photo")
                and message["message_id"] in group.running
            ):
                group.handle_callback(query)
                return False
            if message.get("date") == 0 and query.get("data", "").startswith("cover:"):
                group.handle_callback(query)  # Only shows a notice.
                return False
            if group.is_unresolved_topic(thread_id):
                return False
            if thread_id in group.topic_sessions.sessions:
                group.handle_callback(query)
                return False
            if message.get("date") == 0 and group.chat_only_topics:
                return
            if thread_id in group.chat_only_topics and not query.get(
                "data", ""
            ).startswith(("t:", "cover:")):
                return
            if action in ("launch", "started") and host_setup is not None:
                host_setup.leave_gpu_settings(group, query)
            group.handle_callback(query)
            return True
