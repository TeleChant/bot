# Generating and managing images

**English** · [繁體中文](images.zh.md) · [日本語](images.ja.md) · [Back to the README](../README.md)

## Prompts added automatically

| Type | Who can set it | Where to set it | Where it applies |
|---|---|---|---|
| Forced prompts for all groups | Bot owner | Send `/start` in a private chat with the Bot | Every group, before other prompts |
| Group forced prompts | Group owners and admins | Send `/start` in a private chat with the Bot and select the group | That group, after the prompts for all groups |
| Default negative prompt | Group owners and admins | **Settings → Group default negative prompt** | Regular generation, regeneration, and high-res redraws |

- Forced prompts can be positive or negative. They apply to regular generation, regeneration, high-res redraws, and tuning. Forced negative terms come before the default negative prompt.
- Reply to the edit message to save, or reply with `-` to clear it. To change the group default, choose **Edit** or **Clear** and reply to the Bot’s request. When it is first set up, the default negative prompt comes from the current workflow.
- The forced negative prompt for all groups defaults to `NSFW` and applies even when there is no owner. The owner can reply with `-` to disable it, and it stays off after a restart.
- Group admins see that forced terms are in use. Their contents are hidden from admins and can’t be edited by them.
- The Bot omits prompt metadata from both previews and original images sent to groups.

**How prompts are merged**
- If the same term occurs at multiple levels, it is sent once in its first position. Matching ignores capitalization and surrounding spaces.
- Expressions with parentheses, braces, or backslashes, such as `(nsfw:1.2)`, are always kept. Repeated terms are also left in place in any level with unmatched brackets or in prompts you enter that contain comments.
- Saving forced terms removes comments (`/* */` and `//`), so URLs are cut off at `//`.
- A forced term with an unclosed `{` gets a closing `}` at the end when sent.
- Saved settings and the original prompts stored in local images are left intact.

The settings for all groups are stored in `data/forced-prompts.local.json`. Symbolic links are unsupported. If the file is damaged, the Bot cannot start. Restore it or delete it to return to the defaults.

## Models and upscaling

Choose models in the group settings or through `/topic_settings`. **Upscale model** lists models recognized by the running ComfyUI. The upscale factor is set separately. A topic can follow the group setting. If neither level selects a model, TeleChant uses the workflow’s model.

If a selected model is no longer in ComfyUI:
- **Regular generation** uses the host’s default model. The progress message shows the missing model and its replacement. The setting stays as it is, and the selected model will be used again when reinstalled.
- **Regeneration and high-res redraws** use the original image’s checkpoint. If it is missing, use **Tune** to choose a different one.
- **Upscale model** uses the current setting. If that model is missing, choose a different one in the settings.

## Custom workflows

Host setup chooses a checkpoint and creates `data/workflow.local.json` so you can generate your first image. If you select an upscale model during initial setup, the sample workflow’s direct high-resolution output is also kept.

To use a different workflow, replace this file with an editable ComfyUI workflow JSON file.
- Start from the [sample workflow](../app/examples/text-to-image-hires.json), keep its structure, and set your own model name.
- Use one main KSampler and separate CLIP Text Encode nodes for the positive and negative prompts.

The workflow provides the initial group settings. Changes made later in Telegram are stored separately for each group. Regeneration and high-res redraws reuse the original image’s parameters and apply the group’s current negative prompt and forced terms.

## Image folders

Images are saved in ComfyUI’s output folder, with a separate folder for each topic.

```
TeleChant/Group name (1234567890)/Topic name (33)/
```

- The Bot looks up folders by the numbers in parentheses. You can change the names in front, but keep the numbers so the image buttons keep working.
- If a group or topic is renamed, its folder keeps the original name. If the Bot has yet to learn the topic name, it uses **Topic (33)**.
- Tuned images are saved in the original topic. Images generated directly in ComfyUI stay where they were saved.
- Custom filename prefixes from the workflow are used inside the topic folder. Very long prefixes, ones that start with `@`, or ones formatted like the folders above may not work.
- Avoid using links for image folders.

**Move to another drive** — Move the entire `TeleChant/` folder, including `TeleChant-Location.txt`, to keep the image buttons working. Alternating between two copies of the folder can produce images with identical filenames and different contents.

The first time the Bot verifies a generated image on disk, it creates two small files, `output/TeleChant/TeleChant-Location.txt` and `data/image-location.local.json`.

## Turn images into text

In **Settings → WD Tagger**, choose **Tag an image** and reply to the Bot’s request with your image. You can still send images directly in a topic you created. Group admins can adjust the tag threshold on the WD Tagger page.

**Install** — The Bot owner sends `/start` in the group, selects **Image to tags**, and installs it. Then send `/settings` and open **WD Tagger**. You can also run the following command on the host.

```sh
telechant install --tagger
```

The command reads `COMFYUI_DIR` from `.env`. If it is unset, add `--workspace /path/to/ComfyUI`.

**Restart ComfyUI** — Restart ComfyUI after installation to load the feature. If the Bot started ComfyUI, it restarts automatically when all image generation jobs are done. If you started ComfyUI yourself, wait for the jobs to finish before restarting it. If you installed from the command line, the Bot owner should send `/start` again and follow the prompts.

**Use your own workflow** — Replace `data/tagger.local.json` and restart TeleChant. The [sample workflow](../app/examples/image-to-text.json) shows how to set the WDTagger threshold. The running ComfyUI must have WDTagger and PreviewAny available.

An ordinary message in the current **Settings** topic, including a photo or image file sent on its own, opens a fresh Settings homepage. Once the Bot saves the new panel, it uses its **Delete Messages** permission to remove the new message and the previous panel. The source of a reply or forward is kept, even if it is the previous panel. If the current panel is waiting for a reply or verifying the content filter, it stays in place and the ordinary message is kept.
