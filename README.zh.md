# TeleComfy

[English](README.md) · **繁體中文** · [日本語](README.ja.md)

從 Telegram 執行本機 ComfyUI 生圖工作流。在話題中傳送提示詞，即可查看進度，並在原訊息下收到生成的圖片。

- 直接在 Telegram 調整模型、取樣器、步數、CFG、解析度與放大倍率。
- 可取消工作、再生幾張變化圖，或下載原尺寸 PNG。
- 可在啟用話題的 Telegram 群組使用 Bot。

## 快速開始

請安裝 [uv](https://docs.astral.sh/uv/getting-started/installation/)，並透過 [BotFather](https://t.me/BotFather) 取得 Bot token。主機設定可沿用既有 ComfyUI，或在新工作區安裝固定版本。

### 存取權限與本機 GPU 使用

可使用 Bot 的群組成員都能把工作送到你的本機 ComfyUI，使用 GPU 並共用佇列。請只將 Bot 加入你信任的群組。

在 [BotFather Mini App](https://t.me/BotFather) 選擇你的 Bot，開啟 **Access**，啟用 **Restrict bot usage**，再從 **Allowed users** 加入可使用的帳號。這項設定由 Telegram 管理，與 TeleComfy 的群組擁有者及管理員權限分開。TeleComfy 本身沒有逐人設定生圖允許名單。要在群組使用這項限制前，請用獨立測試 Bot，分別以名單內、外的帳號測試群組提示詞和圖片按鈕。

部署 Bot、生成或分享圖片時，請遵守適用的法律。

### 安裝與執行

```sh
git clone https://github.com/e2ne0/TeleComfy.git
cd TeleComfy
uv run --locked --no-dev bot.py
```

啟動前在 `.env` 設定 `TELEGRAM_BOT_TOKEN`。如要沿用既有 ComfyUI 或 Windows Portable，請填入 `COMFYUI_DIR`。未設定時，新安裝會放在 TeleComfy 內的 `ComfyUI/`。若允許在 Telegram 執行安裝，請在主機將 `TELECOMFY_SETUP_ADMINS` 設成以逗號分隔的 Telegram 數字使用者 ID。名單中的使用者也必須是發起群組的管理員。

在群組啟用話題，並授予 Bot 管理話題權限。在 General 送出 `/start@YourBotUsername`。環境已就緒時直接啟用群組。缺少元件時，由獲授權的管理員在 Telegram 核對套件與下載大小後在 General 確認。安裝在背景執行，Bot 在 General 更新同一則進度，啟用後刪除。失敗時可再送出 `/start`。群組啟用後選擇語言，再建立話題輸入第一個提示詞。

內建 SDXL checkpoint 約 6.94 GB，主機須有足夠記憶體執行 SDXL。若要選配放大或 WDTagger，請在啟動 Bot 前於主機分別設定 `COMFY_SETUP_WITH_UPSCALE=1` 或 `COMFY_SETUP_WITH_TAGGER=1`。新裝支援 Apple Silicon、Linux AMD／NVIDIA 及 Windows NVIDIA。Windows AMD 請以 `COMFYUI_DIR` 指定官方 ROCm Portable。無法自動識別時，可在主機將 `COMFY_SETUP_BACKEND` 設為適用的 `mac`、`nvidia`、`amd` 或 `cpu`。CPU 生圖速度較慢。

`/start` 每個群組只需執行一次。各群組有自己的控制話題及生圖和標籤設定，用 `/settings` 即可變更語言。ComfyUI 執行引擎、工作佇列及手動啟停由所有群組共用。

只有群組擁有者和管理員可以修改所屬群組的生圖設定、負向提示詞、圖片標籤門檻，或使用 ComfyUI 的手動開關按鈕。其他成員的修改會被直接略過。可使用 Bot 的群組成員都能查看設定和生圖，生圖工作會在需要時自動啟動 ComfyUI。

群組擁有者和管理員可在自建話題使用 `/topic_settings`，從臨時設定面板開關**純聊天模式**。已開啟純聊天的話題仍接受管理員使用 `/topic_settings`。關閉後可恢復生圖和圖片標籤。已儲存的話題模式會在升級或重啟後保留。

切換前已提交的工作會繼續執行並回傳結果。純聊天期間，這些訊息上的按鈕按下後也不會有任何回應。

在可生圖的自建話題用 `/topic_settings` 查看生效預設。群組管理員可逐欄修改或恢復繼承群組設定。將話題負向提示詞設為 `-` 可明確清空，群組強制詞仍會套用。

## 工作流

群組擁有者和管理員可在 Bot 私訊傳送 `/start`，選擇群組後設定強制正向或負向提示詞。回覆編輯訊息即可儲存，回覆 `-` 可清空。一般生圖、再生、高清重繪與微調時，這些詞會放在該群組各自的正向或負向提示詞最前面。Bot 傳到群組的預覽圖和原圖都不附提示詞中繼資料。

各群組的 `negative` 話題可設定一般生圖、再生和高清重繪的預設負向提示詞。群組初次設定時採用工作流當時的預設，傳送 `-` 可將群組預設清空。在私訊設定的強制負向提示詞會放在本次生效的負向詞之前。

主機設定會選好 checkpoint 並建立 `workflow.local.json`，基礎工作流足以產出第一張圖。首次設定時選配放大模型，也會保留範例的直出高清分支。手動安裝可從[範例工作流](examples/text-to-image-hires.json)開始，自行設定模型名稱。

透過 `COMFY_WORKFLOW` 可指定其他可編輯的 ComfyUI 工作流 JSON。請沿用範例結構，使用一個主要 KSampler，並以獨立的 CLIP Text Encode 節點提供正向和負向提示詞。工作流提供群組初始設定，在 Telegram 調整的設定各自存於所屬群組。再生及高清重繪沿用原圖的生圖參數，並套用請求群組目前的負向預設及強制詞。

TeleComfy 使用 [Comfy CLI](https://docs.comfy.org/comfy-cli/reference) 將工作送到 `127.0.0.1:8188` 的本機 ComfyUI。群組擁有者及管理員可從 `/start` 的 **ComfyUI 啟動方案**選擇自動、Apple Silicon 的 Mac，或 Linux／Windows 的 AMD 或 NVIDIA，再按**開機**。所有群組共用這份主機設定，手動開機及自動喚醒皆採用所選方案。已啟動的 ComfyUI 可直接使用。Bot 回覆的圖片會傳到 Telegram。

一般安裝會先找 ComfyUI 工作區的 `.venv` 或 `venv`，再找已啟用的 ComfyUI 環境。[Windows Portable](https://docs.comfy.org/installation/comfyui_portable_windows) 的 `COMFYUI_DIR` 可填套件根目錄或內層 `ComfyUI`。TeleComfy 會檢查內建 Python 的 GPU 後端並以該環境啟動。主機端可在 `.env` 設定 `COMFY_LAUNCH_ARGS`。閒置自動關閉適用於 CLI 管理的服務，以及當前 TeleComfy 程序啟動的 Portable 服務。

群組設定和 `/topic_settings` 的「放大模型」可選擇執行中 ComfyUI 已辨識的模型。話題可繼承群組預設，兩層都繼承時沿用工作流或主機設定，包括 `COMFY_UPSCALE_MODEL`。放大倍率有獨立控制。

### 圖片轉文字

[圖片轉文字工作流](examples/image-to-text.json)搭配隨專案提供的 WDTagger 節點。請啟用 ComfyUI 的 Python 環境，並在 TeleComfy 目錄執行下列指令。

```sh
COMFYUI_DIR=/path/to/ComfyUI
uv pip install --python "$(command -v python)" -r custom_nodes/telecomfy_wd_tagger/requirements.txt
ln -s "$PWD/custom_nodes/telecomfy_wd_tagger" "$COMFYUI_DIR/custom_nodes/telecomfy_wd_tagger"
mkdir -p "$COMFYUI_DIR/models/wd_tagger"
cp examples/image-to-text.json tagger.local.json
```

從 [SmilingWolf 的 WD EVA02-Large Tagger v3](https://huggingface.co/SmilingWolf/wd-eva02-large-tagger-v3/tree/main)（Apache 2.0）下載 `model.safetensors` 和 `selected_tags.csv`。將兩個檔案放進 `ComfyUI/models/wd_tagger/`，分別命名為 `wd-eva02-large-tagger-v3.safetensors` 和 `wd-eva02-large-tagger-v3.csv`。

重新啟動 ComfyUI 載入節點，就能開啟工作流並選擇圖片。若要從 Telegram 使用，把 `.env` 的 `COMFY_TAG_WORKFLOW` 設為 `tagger.local.json` 的絕對路徑，再重新啟動 TeleComfy。既有群組可用 `/settings` 建立 `wd tagger` 話題。將圖片傳到該話題或自建話題，即可取得標籤。

授予 Bot **刪除訊息**的管理員權限後，它會自動刪除傳到 `settings` 話題的照片和圖片檔。Bot 不會另外回覆。

## 內容過濾

群組管理員可在既有的 `settings` 話題，從設定面板點選**內容過濾**。需要刷新面板時，在該話題送出一般文字即可。參考[過濾清單範例](examples/content-filter.txt)填入要比對的字詞，再啟用過濾。各群組初始為停用，並各自儲存清單。每項工作使用入列當下的清單及群組 WDTagger 門檻。

系統會在生圖前檢查支援流程的正向提示詞，並用 WDTagger 檢查每張出圖。任一檢查命中、失敗或無法驗證結果時，該項工作的所有圖片均不會傳送。啟用前需完成上述 WDTagger 設定。

## 開發

```sh
uv run --locked pre-commit install
uv run --locked pre-commit run --all-files
```

Hook 會使用 `uv.lock` 鎖定的 Black 版本格式化 Python 檔案。

## 授權

本專案採用 [MIT](LICENSE) 授權。ComfyUI、第三方節點與模型權重各自有獨立的授權條款。
