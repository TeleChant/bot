# TeleComfy

**English** · [繁體中文](README.zh.md) · [日本語](README.ja.md)

Run your local ComfyUI image workflow from Telegram. Send a prompt in a topic, follow the job's progress, and get the image as a reply to your message.

- Change the checkpoint, sampler, steps, CFG, resolution, and upscale factor from Telegram.
- Cancel a job, generate more variations, or download the original PNG.
- Members of any group with Topics enabled can use the bot once it has been added to that group.

## Quick start

You need a working [ComfyUI](https://github.com/Comfy-Org/ComfyUI) checkout, a compatible checkpoint and upscale model, [uv](https://docs.astral.sh/uv/getting-started/installation/), and a bot token from [BotFather](https://t.me/BotFather). These commands use a macOS or Linux shell. Activate the Python environment you use for ComfyUI first.

```sh
git clone https://github.com/e2ne0/TeleComfy.git
cd TeleComfy
uv export --locked --no-dev --no-emit-project | uv pip install --python "$(command -v python)" -r -
cp .env.example .env
```

In `.env`, set `COMFYUI_DIR` to the absolute path to your ComfyUI checkout and `TELEGRAM_BOT_TOKEN` to your bot token.

```sh
python bot.py
```

Enable Topics in your group and add the bot as an admin with permission to manage topics. In General, send `/start@YourBotUsername` and pick a language. Use `/settings` to select your installed checkpoint. Create a topic in the group and send a prompt there.

`/start` sets up each group once. Use `/settings` to change its language later. Each group has its own control topics. All groups share the configured workflow, generation queue, and ComfyUI power controls.

## Workflows

On first run, TeleComfy copies the [example workflow](examples/text-to-image-hires.json) to `workflow.local.json`. Open the local copy in ComfyUI, select an installed checkpoint and upscale model, and save it before generating. Toggle **Direct High-Resolution Redraw** to run the extra pass. The example starts at 1024 × 1024 with the extra pass off.

Set `COMFY_WORKFLOW` to use a different editable workflow JSON. Follow the example's structure, with a single primary KSampler and separate CLIP Text Encode nodes for the positive and negative prompts. Changes made in Telegram are saved to the configured workflow file.

TeleComfy uses [Comfy CLI](https://docs.comfy.org/comfy-cli/reference) to run the workflow on the local ComfyUI server at `127.0.0.1:8188`. It can start a stopped server and stop a CLI-managed server after the configured idle period. Use `COMFY_LAUNCH_ARGS` to set launch options. Telegram receives the images the bot sends.

Set `COMFY_UPSCALE_MODEL` to an installed upscaler filename for the high-resolution redraw button. Image tagging is optional and requires a compatible `WDTagger` node and a saved workflow specified by `COMFY_TAG_WORKFLOW`.

## Development

```sh
uv run --locked pre-commit install
uv run --locked pre-commit run --all-files
```

The hook formats Python files with Black using the version in `uv.lock`.

## License

[MIT](LICENSE). ComfyUI, third-party nodes, and model weights have their own licenses.
