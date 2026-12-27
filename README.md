# TeleComfy

**English** · [繁體中文](README.zh.md) · [日本語](README.ja.md)

Run your local ComfyUI image workflow from Telegram. Send a prompt in a topic, follow the job's progress, and get the image as a reply to your message.

- Change the checkpoint, sampler, steps, CFG, resolution, and upscale factor from Telegram.
- Cancel a job, generate more variations, or download the original PNG.
- Use the bot in Telegram groups with Topics enabled.

## Quick start

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and create a bot token in [BotFather](https://t.me/BotFather). Host setup can reuse an existing ComfyUI installation or install a pinned version into a new workspace.

### Access and local GPU use

Members who can use the bot can submit jobs to your local ComfyUI, consuming GPU time and sharing the queue. Add the bot only to groups you trust.

In the [BotFather Mini App](https://t.me/BotFather), select your bot, open **Access**, turn on **Restrict bot usage**, and add the intended accounts under **Allowed users**. Telegram manages this setting separately from TeleComfy's group owner and administrator permissions. TeleComfy does not maintain a per-user allowlist for image generation. Before relying on the Telegram setting in groups, use a separate test bot and check both group prompts and image buttons with an allowed account and an account outside the list.

Follow applicable laws when deploying the bot and when generating or sharing images.

### Install and run

```sh
git clone https://github.com/e2ne0/TeleComfy.git
cd TeleComfy
uv run --locked --no-dev bot.py
```

Before starting the bot, set `TELEGRAM_BOT_TOKEN` in `.env`. Set `COMFYUI_DIR` to reuse an existing ComfyUI checkout or Windows Portable bundle. When this variable is unset, a fresh installation uses the `ComfyUI/` directory inside TeleComfy. To allow installation from Telegram, set `TELECOMFY_SETUP_ADMINS` to a comma-separated list of numeric Telegram user IDs on the host. Each listed user also needs administrator access in the requesting group.

Enable Topics and give the bot permission to manage topics. In General, send `/start@YourBotUsername`. A ready installation goes straight to group activation. If components are missing, an authorized administrator can review the packages and download sizes and confirm background installation in General. The bot updates that progress message in place and removes it after activation. On failure, send `/start` again. Pick a language after activation, then create a topic and send a prompt.

The bundled SDXL checkpoint is about 6.94 GB and requires enough memory to run SDXL. Set `COMFY_SETUP_WITH_UPSCALE=1` or `COMFY_SETUP_WITH_TAGGER=1` on the host before starting the bot to include those optional components. Fresh installations support Apple Silicon, Linux AMD/NVIDIA, and Windows NVIDIA. For Windows AMD, set `COMFYUI_DIR` to an official ROCm Portable bundle. If automatic detection cannot choose a backend, set `COMFY_SETUP_BACKEND` to `mac`, `nvidia`, `amd`, or `cpu` as appropriate. CPU generation can be slow.

`/start` sets up each group once. Use `/settings` to change its language later. Each group has its own control topics and saved generation and tagging settings. The ComfyUI engine, queue, and start and stop controls are shared across groups.

Only group owners and administrators can change their group's generation settings, edit the negative prompt, adjust the tagging threshold, or use the manual ComfyUI start and stop controls. Changes from other members are silently ignored. Group members who can use the bot can view settings and generate images. A generation job starts ComfyUI automatically when needed.

Group owners and administrators can toggle **Chat-only mode** in the temporary settings panel opened by `/topic_settings` in a topic they created. A chat-only topic still accepts `/topic_settings` from those administrators. Turning the mode off restores image generation and tagging. Saved topic modes carry over when the bot is upgraded or restarted.

Jobs submitted before the switch still finish and post their results. The bot silently ignores button presses on those messages while chat-only mode is active.

Open `/topic_settings` in a topic used for generation to see its defaults. Group administrators can change individual fields or restore inheritance from the group. Enter `-` for the topic negative prompt to use an empty value. Group forced prompts still apply.

## Workflows

Group owners and administrators can send `/start` in a private chat with the bot and choose a group to manage its forced positive and negative prompts. Reply to the editor with the new text or with `-` to clear it. These prompts come first in their respective positive or negative inputs for new generations, rerolls, hires, and tuned images in that group. Both photos and original images sent to the group omit prompt metadata.

Each group's `negative` topic controls its default negative prompt for new images, rerolls, and hires. The group starts with the currently configured workflow's default. Send `-` in the topic to use an empty default. The forced negative prompt configured in the private chat comes before the effective negative prompt.

Host setup prepares `workflow.local.json` with the selected checkpoint. The first image can be generated with the base workflow. Selecting an upscaler during initial setup also includes the example's optional high-resolution pass. For a manual setup, start with the [example workflow](examples/text-to-image-hires.json) and configure the model names.

Set `COMFY_WORKFLOW` to use a different editable workflow JSON. Follow the example's structure, with a single primary KSampler and separate CLIP Text Encode nodes for the positive and negative prompts. The workflow provides the initial group defaults. Telegram edits are stored per group. Rerolls and hires retain the source image's generation parameters and use the requesting group's current negative and forced prompts.

TeleComfy submits workflows to ComfyUI at `127.0.0.1:8188` with [Comfy CLI](https://docs.comfy.org/comfy-cli/reference). Group owners and administrators can use **ComfyUI launch profile** under `/start` to choose Auto, Mac on Apple Silicon, or AMD/NVIDIA on Linux and Windows, and then select **Up**. The profile applies to the host across groups. Both **Up** and automatic wake-up use it. A running ComfyUI server is used as-is. Telegram receives the images the bot sends.

On a manual installation, TeleComfy looks for the workspace's `.venv` or `venv`, then for an active ComfyUI environment. On [Windows Portable](https://docs.comfy.org/installation/comfyui_portable_windows), set `COMFYUI_DIR` to the bundle root or the inner `ComfyUI` folder. TeleComfy checks the GPU backend in the bundled Python and starts the portable build with it. Use `COMFY_LAUNCH_ARGS` in `.env` for local launch flags. Automatic idle shutdown applies to CLI-managed servers and portable processes started by the current TeleComfy process.

Use **Upscale model** in the group settings or `/topic_settings` to choose from models recognized by the running ComfyUI. A topic can inherit its group default. With both set to inherit, the bot uses the workflow or host settings, including `COMFY_UPSCALE_MODEL`. Upscale factor has its own control.

### Image to text

Use the [image-to-text workflow](examples/image-to-text.json) with the included WDTagger custom node. Run these commands from the TeleComfy checkout with the ComfyUI Python environment active.

```sh
COMFYUI_DIR=/path/to/ComfyUI
uv pip install --python "$(command -v python)" -r custom_nodes/telecomfy_wd_tagger/requirements.txt
ln -s "$PWD/custom_nodes/telecomfy_wd_tagger" "$COMFYUI_DIR/custom_nodes/telecomfy_wd_tagger"
mkdir -p "$COMFYUI_DIR/models/wd_tagger"
cp examples/image-to-text.json tagger.local.json
```

Download `model.safetensors` and `selected_tags.csv` from [SmilingWolf’s WD EVA02-Large Tagger v3](https://huggingface.co/SmilingWolf/wd-eva02-large-tagger-v3/tree/main) (Apache 2.0). Save them in `ComfyUI/models/wd_tagger/` as `wd-eva02-large-tagger-v3.safetensors` and `wd-eva02-large-tagger-v3.csv`, respectively.

Restart ComfyUI to load the node. In ComfyUI, open the workflow and choose an image. For Telegram, set `COMFY_TAG_WORKFLOW` in `.env` to the absolute path of `tagger.local.json` and restart TeleComfy. In an existing group, use `/settings` to create the `wd tagger` topic. Send images there or to a topic you created to get their tags.

Give the bot the **Delete Messages** administrator permission if you want it to remove photos and image files posted in the `settings` topic. The bot handles these images without a reply.

## Content filter

In the group's `settings` topic, administrators can select **Content filter** on the settings panel. To refresh the panel, send a regular text message in that topic. Add literal words or phrases using the [example list](examples/content-filter.txt) as a starting point, then enable the filter. Groups start with filtering off and maintain separate lists. New jobs use the list and the group's WDTagger threshold at the time they are queued.

The filter checks positive inputs to supported image-generation workflows before generation, then checks WDTagger results for each image. If any check matches a blocked term, fails, or cannot verify the output, the bot sends no images from that job. Filtering requires the optional WDTagger setup above.

## Development

```sh
uv run --locked pre-commit install
uv run --locked pre-commit run --all-files
```

The hook formats Python files with Black using the version in `uv.lock`.

## License

[MIT](LICENSE). ComfyUI, third-party nodes, and model weights have their own licenses.
