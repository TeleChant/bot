# TeleComfy

**English** · [繁體中文](README.zh.md) · [日本語](README.ja.md)

Run your local ComfyUI image workflow from Telegram. Send a prompt in a topic, follow the job's progress, and get the image as a reply to your message.

- Change the checkpoint, sampler, steps, CFG, resolution, and upscale factor from Telegram.
- Cancel a job, generate more variations, or download the original PNG.
- Use a Telegram group with Topics enabled. One authorized account controls the bot.

## Quick start

You need a working [ComfyUI](https://github.com/Comfy-Org/ComfyUI) checkout, a compatible checkpoint in its `models/checkpoints/` folder, and a bot token from [BotFather](https://t.me/BotFather). These commands use a macOS or Linux shell. Activate the Python environment you use for ComfyUI first.

```sh
git clone https://github.com/e2ne0/TeleComfy.git
cd TeleComfy
python -m pip install -r requirements.txt
cp .env.example .env
```

With a pip-less uv environment, use `uv pip install -r requirements.txt` while that environment is active. In `.env`, set `COMFYUI_DIR` to the absolute path to your ComfyUI checkout, `TELEGRAM_BOT_TOKEN` to your bot token, and `TELEGRAM_USER_ID` to your numeric Telegram user ID.

```sh
python bot.py
```

Enable Topics in your group and add the bot as an admin with permission to manage topics. In General, send `/start@YourBotUsername` from the authorized account and pick a language. Use `/settings` to select your installed checkpoint. Create a topic in the group and send a prompt there.

## Workflows

On first run, TeleComfy copies the [example workflow](examples/text-to-image.json) to `workflow.local.json`. The example starts at 1024 × 1024. Use `COMFY_WORKFLOW` to point to your own editable ComfyUI workflow JSON. Use the example's structure, with a single primary KSampler and separate CLIP Text Encode nodes for the positive and negative prompts. Changes made in Telegram are saved to the configured workflow file.

TeleComfy uses [Comfy CLI](https://docs.comfy.org/comfy-cli/reference) to run the workflow on the local ComfyUI server at `127.0.0.1:8188`. It can start a stopped server and stop a CLI-managed server after the configured idle period. Use `COMFY_LAUNCH_ARGS` to set launch options. Telegram receives the images the bot sends.

Set `COMFY_UPSCALE_MODEL` to an installed upscaler filename for the high-resolution redraw button. Image tagging is optional and requires a compatible `WDTagger` node and a saved workflow specified by `COMFY_TAG_WORKFLOW`.

## License

[MIT](LICENSE). ComfyUI, third-party nodes, and model weights have their own licenses.
