# TeleChant

[English](README.md) · **繁體中文** · [日本語](README.ja.md)

TeleChant 可從 Telegram 執行本機 ComfyUI 生圖工作流。在話題中傳送提示詞，即可查看進度，並在原訊息下收到生成的圖片。

- 直接在 Telegram 調整模型、取樣器、步數、CFG、解析度與放大倍率。
- 可取消工作、再生幾張變化圖，或下載原尺寸 PNG。
- 可在啟用話題的 Telegram 群組使用 Bot。

本專案為獨立開發，與 ComfyUI、Telegram 官方無關。

## 快速開始

請安裝 [uv](https://docs.astral.sh/uv/getting-started/installation/)，並透過 [BotFather](https://t.me/BotFather) 取得 Bot token。主機設定可沿用既有 ComfyUI，或在新工作區安裝固定版本。

### 存取權限與本機 GPU 使用

可使用 Bot 的群組成員都能把工作送到你的本機 ComfyUI，使用 GPU 並共用佇列。請只將 Bot 加入你信任的群組。

在 [BotFather Mini App](https://t.me/BotFather) 選擇你的 Bot，開啟 **Access**，啟用 **Restrict bot usage**，再從 **Allowed users** 加入可使用的帳號。這項設定由 Telegram 管理，與 TeleChant 的群組擁有者及管理員權限分開。TeleChant 本身沒有逐人設定生圖允許名單。要在群組使用這項限制前，請用獨立測試 Bot，分別以名單內、外的帳號測試群組提示詞和圖片按鈕。

部署 Bot、生成或分享圖片時，請遵守適用的法律。

### 安裝與執行

```sh
git clone https://github.com/TeleChant/bot.git
cd bot
uv run --locked --no-dev bot.py
```

在下載的資料夾內，用終端機執行 `uv run --locked --no-dev bot.py`。第一次啟動時，先選語言，依提示選擇 ComfyUI，再貼上 BotFather 給的 token 並按 Enter。Bot 確認有效後會存進 `.env`。接著掃描 QR code，在 Telegram 按 **Start** 登記為 Bot 主人。如果已在 Telegram 選過語言，就優先使用那裡的選擇，否則沿用主機選的語言。

用方向鍵或數字 1–4 選擇語言，再按 Enter 確定。輸入 token 時可按 Esc 回到上一頁。Windows 原生主控台使用文字版，請依提示輸入編號及貼上 token。無法掃碼時，可以開啟登記連結，或私訊 Bot 輸入驗證碼。

日後要更改語言或 ComfyUI，請停止 Bot，執行 `uv run --locked --no-dev bot.py --setup`，選完後照常啟動。要在沒有終端機的環境執行，請先將 `.env.example` 複製成 `.env`，並填入 `TELEGRAM_BOT_TOKEN`，或直接設定同名的環境變數。

可以選擇正在執行的 ComfyUI、貼上或拖放資料夾路徑，或選擇在 TeleChant 的 `ComfyUI/` 安裝新的。確認位置與連接埠後才會儲存。設定時不會詢問 token。如果 `COMFYUI_DIR` 或 `COMFYUI_PORT` 由外部環境變數指定，請從該處更改。

首次啟動與設定時，只有 macOS 可以用**選擇資料夾**開啟視窗。按 Esc 可以取消。其他系統或透過 SSH 時，請貼上或拖放資料夾路徑。

也可以手動設定 `COMFYUI_DIR`，沿用既有 ComfyUI 或 Windows Portable。未設定時，新安裝會放在 TeleChant 內的 `ComfyUI/`。只有 [Bot 主人](#bot-主人)可在 Telegram 執行主機安裝，而且必須是發起群組的管理員。第一次安裝前請先登記主人。

重啟時，請正常停止目前的 Bot，等程序退出後再用同一個 token 啟動。若 Bot 已處理更新、卻在確認前崩潰，Telegram 可能再次送出該更新。

登記後，在 Bot 私訊按**新增群組**，或使用**把 Bot 加入群組**的連結。在群組開啟話題，並授予 Bot **管理話題**與**刪除訊息**權限。補齊後按**再檢查一次**，或在 General 傳送 `/start`。環境已就緒時直接啟用群組。缺少元件時，Bot 主人在 General 的選裝畫面核對要安裝的套件、模型與需要的空間，勾選**高清放大**或**圖片轉標籤**後按「在主機安裝」。不勾選也能只安裝基礎生圖。安裝在背景執行，Bot 會更新進度，完成後列出結果，沒裝好的項目可以按「重試」。失敗時可再送出 `/start`，已下載完成的項目不會重新下載。群組啟用後選擇語言，再建立話題輸入第一個提示詞。

內建 SDXL checkpoint 約 6.94 GB，主機須有足夠記憶體執行 SDXL。群組啟用後，Bot 主人隨時可以再送 `/start` 補裝高清放大（約 67 MB）或圖片轉標籤（約 1.26 GB），都已安裝時不會顯示選裝畫面。磁碟空間不足時會列出還缺多少，而且不會開始下載。選配沒有裝好時，仍可正常生圖。也可以在主機執行 `uv run --locked --no-dev bot.py --install --upscale` 或 `--tagger` 補裝。TeleChant 需要 Python 3.10 以上，由 `uv` 自動準備。安裝程式會另外替新裝的 ComfyUI 準備 Python 3.13。安裝未完成的資料夾如果已有環境，支援 Python 3.10 到 3.14，版本不合時會停下並說明要移除哪個資料夾。沿用自己的 ComfyUI 時，官方建議使用 Python 3.12 到 3.14。新裝支援 Apple Silicon、Linux AMD／NVIDIA 及 Windows NVIDIA。Windows AMD 請以 `COMFYUI_DIR` 指定官方 ROCm Portable。無法自動識別時，請在主機執行 `uv run --locked --no-dev bot.py --install`，以 `--backend` 指定適用的 `mac`、`nvidia`、`amd` 或 `cpu`。CPU 生圖速度較慢。

預設工作流 `data/workflow.local.json` 不見、讀不出來，或缺少 Bot 需要的節點時，Bot 主人送出 `/start` 就能重建。工作流的模型不見或損壞時，可在同一則訊息改選已安裝的模型，或下載預設模型。原本的檔案會依編號保留，例如 `data/workflow.old-1.local.json`。群組與話題的設定不變，正常的工作流不會被改動。

TeleChant 產生的檔案都放在 `data/`，例如群組與話題的設定、工作流與 Bot 主人。備份或搬到另一台電腦時，先停止 Bot，再複製 `data/` 與 `.env`。在 macOS 和 Linux，只有你的使用者帳號能讀取這個資料夾。要把 Bot 的輸出寫成檔案時，請用 `data/bot.log`，第一次啟動前先建立這個資料夾。

每個群組只需啟用一次。各群組有自己的控制話題及生圖和標籤設定，用 `/settings` 即可變更語言。ComfyUI 執行引擎、工作佇列及手動啟停由所有群組共用。

只有群組擁有者和管理員可以修改所屬群組的生圖設定、負向提示詞、圖片標籤門檻，或使用 ComfyUI 的手動開關按鈕。其他成員的修改會被直接略過。可使用 Bot 的群組成員都能查看設定和生圖，生圖工作會在需要時自動啟動 ComfyUI。只有提交者與群組管理員能取消工作。用圖片按鈕產生的工作，以按下按鈕的人為提交者。

群組擁有者和管理員可在自建話題使用 `/topic_settings`，從臨時設定面板開關**純聊天模式**。已開啟純聊天的話題仍接受管理員使用 `/topic_settings`。關閉後可恢復生圖和圖片標籤。已儲存的話題模式會在重啟後保留。

切換前已提交的工作會繼續執行並回傳結果。純聊天期間，這些訊息上的按鈕按下後也不會有任何回應。

在可生圖的自建話題用 `/topic_settings` 查看生效預設。群組管理員可逐欄修改或恢復繼承群組設定。將話題負向提示詞設為 `-` 可明確清空，群組強制詞仍會套用。

### Bot 主人

Bot 啟動時若還沒有主人，會在主機畫面顯示 8 位驗證碼、連結和 QR code。用手機掃描 QR code 或開啟連結，再按 **Start**，也可以私訊 Bot 輸入驗證碼。終端機夠大且支援顏色時才會顯示 QR code。第一位輸入正確驗證碼的人會成為主人，可在 Telegram 執行主機安裝。沒有主人時，生圖和群組設定照常使用。

驗證碼 10 分鐘內有效，只能使用一次。重啟 Bot 或累計輸錯 5 次就會失效。過期後把舊驗證碼傳給 Bot，再點「要求新的驗證碼」。新驗證碼只會顯示在主機。若登記前一直有人輸錯，請用 BotFather 的 **Allowed users** 限制使用者，再重啟 Bot。若 Bot 在背景執行，請到主機輸出的位置查看，例如 `data/bot.log`，並避免讓其他人讀取該檔案。

主人的 Telegram 數字 ID 存在 `data/owner.local.json`。在 macOS 和 Linux，只有執行 Bot 的系統使用者可以讀寫。Windows 依 TeleChant 資料夾的權限。要重新登記時，先停止 Bot、刪除該檔案，再重新啟動。檔案毀損時會停用主人權限，也不開放登記。請還原或刪除該檔案後重啟。

### 暴雷模式

管理員可在群組的 `settings` 話題或 `/topic_settings` 開啟「暴雷模式」。話題可自行設定，也可繼承群組。開啟後產生的圖會設為暴雷，點一下才顯示。預設關閉。

排隊或生圖中，可用進度訊息「取消」旁的按鈕切換這次產出的所有圖。按鈕顯示目前狀態：🙈 是暴雷，🙉 不是暴雷。Telegram 延遲更新按鈕時，要等按鈕更新後才能切回，也可等圖片傳出後再用圖片的按鈕切換。圖片傳出後，每張圖都有自己的按鈕。只有提交者與群組管理員能使用這些按鈕。無法辨識提交者時，只有管理員能切換。已知限制：Telegram 收到圖片後若連線中斷，同一張圖可能傳兩次，進度訊息的按鈕只會改到後來那張。另一張請用圖片自己的按鈕。切換暴雷後 Bot 若剛好重啟，接著用這張圖微調出來的圖可能沿用切換前的狀態，可用新圖自己的按鈕改回。

再生、高清重繪和微調時，來源圖已設為暴雷或目前預設為開啟，產出的圖也會設為暴雷。Telegram 的檔案不支援暴雷，所以用「傳送原圖」取得的圖會直接顯示。

## 工作流

群組擁有者和管理員可在 Bot 私訊傳送 `/start`，選擇群組後設定其強制正向或負向提示詞。回覆編輯訊息即可儲存，回覆 `-` 可清空。一般生圖、再生、高清重繪與微調時，這些詞會放在該群組各自的正向或負向提示詞最前面。Bot 傳到群組的預覽圖和原圖都不附提示詞中繼資料。

[Bot 主人](#bot-主人)在同一個私訊選單還會看到「所有群組的強制提示詞」。在這裡設定的強制詞會套用到每個群組，並放在群組自己的強制詞之前。所有群組的強制負向詞預設為 `NSFW`，還沒登記主人時也會套用。主人回覆 `-` 可關閉，重啟後仍保持關閉。群組管理員會看到有這類強制詞的提示，但不能查看或修改內容。設定存在 `data/forced-prompts.local.json`，不支援符號連結。檔案毀損時 Bot 不會啟動，請還原該檔案，或刪除它以恢復預設。

同一個詞出現在多層時只送一次，保留最前面的位置。比對時忽略大小寫與前後空白。帶有括號、大括號或反斜線跳脫的寫法（如 `(nsfw:1.2)`）一律保留。括號不成對的那一層，以及自己輸入且含註解的提示詞，也不合併重複的詞。儲存強制詞時會去掉註解（`/* */` 與 `//`），所以網址會從 `//` 起被截掉。強制詞的 `{` 沒有關閉時，送出時會在結尾補上 `}`。已儲存的設定和本機圖片中記錄的原始提示詞都不會改動。

各群組的 `negative` 話題可設定一般生圖、再生和高清重繪的預設負向提示詞。群組初次設定時採用工作流當時的預設，傳送 `-` 可將群組預設清空。在私訊設定的強制負向提示詞會放在本次生效的負向詞之前。

主機設定會選好 checkpoint 並建立 `data/workflow.local.json`，基礎工作流足以產出第一張圖。首次設定時選配放大模型，也會保留範例的直出高清分支。手動安裝可從[範例工作流](app/examples/text-to-image-hires.json)開始，自行設定模型名稱。

若要使用其他工作流，請以可編輯的 ComfyUI 工作流 JSON 取代 `data/workflow.local.json`。請沿用範例結構，使用一個主要 KSampler，並以獨立的 CLIP Text Encode 節點提供正向和負向提示詞。工作流提供群組初始設定，在 Telegram 調整的設定各自存於所屬群組。再生及高清重繪沿用原圖的生圖參數，並套用請求群組目前的負向預設及強制詞。

TeleChant 使用 [Comfy CLI](https://docs.comfy.org/comfy-cli/reference) 將工作送到本機 ComfyUI，預設連線至 `127.0.0.1:8188`。可以在 `.env` 用 `COMFYUI_PORT` 指定其他連接埠。ComfyUI Desktop 預設使用 `8000`，手動安裝與 Portable 通常使用 `8188`。群組擁有者及管理員可從 `/start` 的 **ComfyUI 啟動方案**選擇自動、Apple Silicon 的 Mac，或 Linux／Windows 的 AMD 或 NVIDIA，再按**開機**。所有群組共用這份主機設定，手動開機及自動喚醒皆採用所選方案。已啟動的 ComfyUI 可直接使用。Bot 回覆的圖片會傳到 Telegram。

一般安裝會先找 ComfyUI 工作區的 `.venv` 或 `venv`，再找已啟用的 ComfyUI 環境。[Windows Portable](https://docs.comfy.org/installation/comfyui_portable_windows) 的 `COMFYUI_DIR` 可填套件根目錄或內層 `ComfyUI`。TeleChant 會檢查內建 Python 的 GPU 後端並以該環境啟動。主機端可在 `.env` 設定 `COMFY_LAUNCH_ARGS`。TeleChant 會使用執行中 ComfyUI 回報的輸入與輸出資料夾，ComfyUI 關閉時沿用。第一次回報前依這些參數判斷。手動啟動 ComfyUI 時，圖片的輸入、輸出資料夾請用絕對路徑。關機按鈕和閒置自動關閉只會停止由 TeleChant 啟動且有紀錄的 ComfyUI。

群組設定和 `/topic_settings` 的「放大模型」可選擇執行中 ComfyUI 已辨識的模型。話題可繼承群組預設，兩層都繼承時使用工作流中的模型。放大倍率有獨立控制。

群組或話題選用的 checkpoint 或放大模型已不在 ComfyUI 時，一般生圖會改用主機預設的模型，並在進度訊息說明原本與改用的模型。設定不會改變，模型裝回來就會恢復使用。再生與高清重繪沿用原圖的 checkpoint，不見時可用「微調」改選。放大模型則使用目前的設定，不見時請到設定改選。

### 圖片資料夾

產出的圖存在 ComfyUI 的 output 資料夾，每個話題各有一個資料夾：

```
TeleChant/群組名稱 (1234567890)/話題名稱 (33)/
```

Bot 只依括號裡的編號找資料夾。前面的名稱可以自行修改，但要保留編號，否則圖片上的按鈕會失效。群組或話題改名後，資料夾沿用第一次的名稱。Bot 還不知道話題名稱時，資料夾會叫「話題 (33)」。微調的圖存到來源話題。工作流自訂的存檔前綴會用在話題資料夾裡。自行修改前綴時，不保證支援過長、以 `@` 開頭，或寫成與上面資料夾相同格式的前綴。請勿用連結當作資料夾。

直接在 ComfyUI 產生的圖會留在原本的位置。

搬移圖片時，請一起搬移整個 `TeleChant/`，包含 `TeleChant-Location.txt`。複製到新硬碟後，圖片按鈕照常使用。兩份資料夾輪流生圖可能產生檔名相同、內容不同的圖片。更新後，Bot 第一次在磁碟上確認生圖結果時，會新增兩個小檔案，分別是 `output/TeleChant/TeleChant-Location.txt` 與 `data/image-location.local.json`。

### 圖片轉文字

Bot 主人在論壇群組送出 `/start`，在選裝畫面勾選**圖片轉標籤**後安裝。新裝與補裝的做法相同。執行中的 ComfyUI 重啟後才會載入新的節點。由 Bot 啟動的，會在所有生圖工作做完後自動重啟。你自己開的，請等生圖工作做完後自行重啟。

也可以在 TeleChant 專案目錄執行：

```sh
uv run --locked --no-dev bot.py --install --tagger
```

安裝器會讀取 `.env` 的 `COMFYUI_DIR`。未設定時加上 `--workspace /path/to/ComfyUI`。若 ComfyUI 原本在執行，Bot 主人送出 `/start`，照畫面重啟後才會載入新的節點。安裝後輸入 `/settings` 建立 `wd tagger` 話題。

若要使用自備的工作流，請用它取代 `data/tagger.local.json`，再重啟 TeleChant。[範例工作流](app/examples/image-to-text.json)提供 WDTagger 門檻的設定方式。執行中的 ComfyUI 須可使用 WDTagger 與 PreviewAny。

授予 Bot **刪除訊息**的管理員權限後，它會自動刪除傳到 `settings` 話題的照片和圖片檔。Bot 不會另外回覆。

## 內容過濾

管理員可直接在群組的 `settings` 話題從面板進入「內容過濾」，傳送一般文字可刷新面板。可用[過濾清單範例](app/examples/content-filter.txt)起步，加入要阻擋的字詞。點「顯示過濾詞」可查看並複製完整清單。清單及圖轉標籤門檻各群組獨立，工作在入列時固定當下的規則。

「提示詞過濾」會在生圖前檢查生效的正向提示詞。檢查範圍是經由 Bot 進入的內容，包括 Telegram 輸入、微調輸入與強制詞，並以實際送出的文字為準。只保證標準工作流，也就是只有一條出圖路徑、使用本文件支援節點的工作流，包含直出高清，例如[這份範例](app/examples/text-to-image-hires.json)。自行改過的工作流由主機擁有者負責。需要檢查成品時，請同時啟用產圖後審核。「產圖後審核」會逐張檢查產圖的標籤。先完成圖轉標籤安裝，再點「驗證 WDTagger 並啟用產圖後審核」。Bot 實跑測試成功後才會開啟。若啟用的檢查命中清單或未完成，本次產出的圖片都不會送出。

## 開發

```sh
uv run --locked pre-commit install
uv run --locked pre-commit run --all-files
```

Hook 會使用 `uv.lock` 鎖定的 Black 版本格式化 Python 檔案。

## 授權

本專案採用 [MIT](LICENSE) 授權。ComfyUI、第三方節點與模型權重各自有獨立的授權條款。
