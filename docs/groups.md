# Groups and permissions

**English** · [繁體中文](groups.zh.md) · [日本語](groups.ja.md) · [Back to the README](../README.md)

## Who can do what

Telegram group administration and TeleChant Bot ownership are independent roles. The same account can hold both.

| Action | Group members | Telegram group creators and admins | TeleChant Bot owner |
|---|---|---|---|
| Generate images and view settings | Yes | Yes | According to their role in the group |
| Cancel jobs | Their own | Any in the group | According to their role in the group |
| Change group settings | No | Yes, in their group | Requires creator or admin in that group |
| Manually start or stop ComfyUI | Requires registered Bot ownership | Requires registered Bot ownership | Yes, including as a group member |
| Install ComfyUI through a group | Requires both roles on the same account | Also requires registered Bot ownership on the same account | Also requires creator or admin in that group on the same account |
| Edit shared required prompts across groups, set who can add the Bot to groups, or choose the terminal character | Requires registered Bot ownership | Requires registered Bot ownership | Yes |

- A job created with an image button belongs to the person who pressed it.
- Editable group settings include image generation, negative prompts, and image tag thresholds.
- ComfyUI starts automatically when you generate an image, so an admin does not need to start it first.

Each group only needs to be activated once and has its own control topics, image generation settings, and tag settings. Use `/settings` to change the group language. ComfyUI, the job queue, and manual starts and stops are shared by all groups.

## Settings and retired topics

New groups use one **Settings** topic for group generation settings, the group default negative prompt, and WD Tagger. When a shared Channel is bound, new job cards appear there and the Bot skips creating a **Jobs** topic. Any existing **Jobs** history remains available.

In an existing group, send `/settings` and check that it opens the Settings panel. If a shared Channel is bound, also check for **Join queue channel** below the Bot’s host status panel in General.

The Bot leaves retired topics for group admins to manage. Admins can close the old `negative` and `wd tagger` topics manually. Close a retired **Jobs** topic only while the shared Channel is in use. Closing a topic keeps its history. Deleting it also removes its history.

## Who can use the Bot

Any group member who can use the Bot can send jobs to your ComfyUI, using your GPU and the shared queue. TeleChant relies on Telegram’s allowlist to limit access to specific people.

1. Open [BotFather](https://t.me/BotFather), select your Bot, and tap **Bot Settings**.
2. Scroll to the bottom and turn on **Restrict bot usage**.
3. Under **Allowed users**, add the accounts that should have access.

Telegram manages this separately from the permissions of group owners and admins. Before using it in a group, try it with a separate test Bot. Test prompts and image buttons from accounts both on and off the list.

Follow applicable laws when deploying the Bot and generating or sharing images.

## Who can add the Bot to groups

By default, only the Bot owner can add it to groups. When the owner taps **Add group** in a private chat with the Bot, adding it is temporarily enabled. Access closes after the Bot is added or 10 minutes have passed.

- Once the first group is set up, the Bot asks the owner in General whether others should also be able to add it. If there is no answer, only the owner can add it.
- To change this later, send `/start` in a private chat with the Bot and tap **Who can add the Bot: Only me** or **Who can add the Bot: Anyone**, whichever is shown. Opening access requires two confirmations because strangers will be able to use your GPU.
- If access is closed, other people cannot use the Bot by adding it to a group. If someone tries to use it there, the Bot leaves the group.

## Bot owner

On the first start, the terminal shows a QR code and an 8-character code. Scan it with your phone and tap **Start**, or send the code to the Bot in a private message. The first person to complete this becomes the owner. The QR code is only shown if the terminal is large enough and supports color. Groups that are already active can still generate images and change settings when there is no owner.

**Code**
- The code is valid for 10 minutes and can only be used once. It expires when you restart the Bot or after five failed attempts.
- When it expires, press Enter in the terminal to get a new one, or send the old code to the Bot and tap **Request a new code**. The new code is shown only on the host.
- If people keep entering the wrong code, limit access with **Allowed users** in BotFather and restart the Bot.
- If the Bot is running in the background, check where its output goes, such as `data/bot.log`. Keep other people from reading that file.

**Change the owner** — Stop the Bot, delete `data/owner.local.json`, and restart it. If that file is damaged, owner permissions and registration are disabled. Restore or delete the file before restarting.

This file stores the owner’s numeric Telegram ID. On macOS and Linux, only the system account running the Bot can read and write it. On Windows, access depends on the TeleChant folder permissions.

## Topic settings and chat-only mode

Send `/topic_settings` in a topic you created.

- You can see the settings currently in effect. Admins can change them one by one or restore the group settings.
- Set the topic’s negative prompt to `-` to clear it. The group’s required terms still apply.
- **Chat-only mode** pauses the Bot’s handling of messages in the topic. Only admins can turn it off again with `/topic_settings`. The setting persists after a restart.

Jobs submitted before the switch will still finish and be delivered. While chat-only mode is active, the buttons on those messages do not respond.

## Jobs topic

Without a shared Channel binding, the Bot creates its **Jobs** topic in an enabled forum group when the first job is queued or restored, if Telegram allows topic creation. Cards show that group’s active jobs in queue order. An anonymous notice before a job counts work from other groups ahead of it at the time it joined the queue. The notice disappears when its job starts rendering or leaves the render queue. Once the Bot saves a shared Channel binding, new job cards appear in the Channel and the **Jobs** topic retains its history. Use **Open progress** on a card to open the original progress message. The submitter or a group admin can cancel the job from that message.

Cards preview the original prompt when it comes from a verified message the user sent directly in that group.

Telegram can accept a new topic or message even if the Bot loses the response. The Bot records each create attempt before sending it. If the result is unknown, including after an interruption before the response can be saved, the Bot keeps the attempt on record and skips that create on restart. A topic with an unknown ID cannot be recognized as the Jobs topic. An unidentified topic or neutral placeholder may need manual removal. A placeholder whose ID was never saved contains only the Jobs label.

Telegram limits message deletion to 48 hours. After that window, the Bot tries to replace known old cards and notices with the Jobs label and remove their buttons. If Telegram also refuses the edit, the old post may remain until a group admin removes it or permissions return and new work, a reconnect, or a restart triggers another cleanup. In group-only mode, when a queued job is restored, the Bot uses its saved wait count. If no count was saved for that job, its notice stays absent.

### Optional shared Channel

In the Bot’s private menu, the registered owner can tap **Set up shared Channel**. Confirm that all initialized groups the Bot can verify will share the Channel, then select a private Channel. If the picker only lists existing Channels, use Telegram’s **New Channel** action, set the Channel type to **Private**, then return to the Bot and select it.

The Bot’s host status panel in General shows the same **Join queue channel** button in each verified participating group. Eligible current members of any participating group can use it to apply.

The Channel shows the shared queue. Telegram keeps posts in posting order. Use the status and the number of jobs ahead shown on each card to follow the queue. Each entry and its original progress message show the same four-character job reference. Tap **Open progress** in the Channel to open that job’s progress message. Tap **Open shared queue** on the progress message to open that job’s exact Channel post.

If Telegram doesn’t confirm a send, a neutral placeholder may remain without a link or job details. The Bot tries one automatic replacement. If a Channel job post is still missing, the registered owner can use **Repair shared queue posts** in the Bot’s private menu.

## Spoiler mode

Admins can enable **Hide images as spoilers** in the `settings` topic or through `/topic_settings`. A topic can set its own preference or follow the group. When enabled, generated images are hidden until someone taps them. It is off by default.

- While a job is queued or running, use the button next to **✖️ Cancel** in the progress message to toggle all its images. 🙈 means hidden as a spoiler and 🙉 means visible. After delivery, each image has its own button.
- Only the submitter and admins can toggle it. If the submitter cannot be identified, only admins can toggle it.
- When generating again, using **✨ High-res redraw**, or using **Tune**, the new image is hidden if the source was hidden or the current default is on.
- Telegram files do not support spoilers. Images obtained with **📎 Send original** are shown directly.

Known limits
- If Telegram delays updating the button, wait for it to update before switching back, or toggle it after the image arrives.
- If the connection drops after Telegram receives an image, it may be sent twice. The progress message button only affects the later copy. Use the other image’s own button to change it.
- If the Bot restarts just after you toggle the setting, an image made by tuning that image may inherit the earlier state. Use the new image’s own button to change it back.

## Content filter

Send `/settings` to open the group’s Settings topic. If it was deleted, a group admin can send `/settings` in General to recreate it. If it is closed, reopen it in Telegram. Admins can open **Content filter** from the **Settings** page. Start from the [sample blocklist](../app/examples/content-filter.txt), then add the terms you want to block. Tap **Show blocked terms** to see and copy the full list. Each group has its own list and tag threshold. Each job uses the rules in effect when it joined the queue.

- **Prompt filtering** checks the actual positive prompt before generation, including Telegram input, tuning input, and required terms.
- **Generated-image review** checks the tags on each finished image. First [install image to tags](images.md#turn-images-into-text), then tap **Check WDTagger and enable image review**. The Bot enables review after its test succeeds.

If a check matches the blocklist or cannot finish, none of the images from that job are sent.

Prompt filtering is only guaranteed for standard workflows with a single image output path and the nodes supported in this guide. This includes workflows that produce high-resolution images directly, such as [this example](../app/examples/text-to-image-hires.json). The host owner is responsible for custom workflows. To check the finished images as well, enable generated-image review.
