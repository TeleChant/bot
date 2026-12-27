LANGUAGES = {"en": "English", "zh-Hant": "繁體中文", "zh-Hans": "简体中文", "ja": "日本語"}
DEFAULT_LANGUAGE = "en"

# The columns follow LANGUAGES. Room names and callback data are stable identifiers.
MESSAGES = {
    "choose_language": ("Choose a language", "選擇語言", "选择语言", "言語を選択してください"),
    "language": ("Language", "語言", "语言", "言語"),
    "language_saved": ("Language saved.", "已儲存語言。", "已保存语言。", "言語を保存しました。"),
    "start_command": ("Start and choose a language", "開始並選擇語言", "开始并选择语言", "開始・言語選択"),
    "settings_command": ("Open settings", "開啟設定", "打开设置", "設定を開く"),
    "help_command": ("Show help", "顯示操作說明", "显示使用说明", "使い方"),
    "help": (
        "Send a prompt in a topic you created and the bot replies there with an image. Send an image to get its prompt.\n"
        "Buttons below photos let you generate more, upscale, or get the original. You can cancel from the progress message.\n\n"
        "/settings opens model, sampler, resolution, and language settings.\n"
        "bot status (General in groups) shows ComfyUI status and power controls.\n"
        "negative edits the negative prompt. wd tagger adjusts the tagging threshold.",
        "在自己建立的話題傳提示詞，Bot 會在同一話題回覆圖片。傳圖片可取得提示詞。\n"
        "照片下方可再生圖、高清重繪或取得原圖。用進度訊息上的按鈕可取消工作。\n\n"
        "/settings 可調整模型、取樣器、解析度與語言。\n"
        "bot status（群組為 General）顯示 ComfyUI 狀態並提供開關。\n"
        "negative 可編輯負向提示詞，wd tagger 可調整標籤門檻。",
        "在自己创建的话题中发送提示词，Bot 会在同一话题回复图片。发送图片可获取提示词。\n"
        "照片下方可再生成、高清重绘或获取原图。用进度消息上的按钮可取消任务。\n\n"
        "/settings 可调整模型、采样器、分辨率和语言。\n"
        "bot status（群组为 General）显示 ComfyUI 状态并提供启停按钮。\n"
        "negative 可编辑负面提示词，wd tagger 可调整标签阈值。",
        "自分で作ったトピックにプロンプトを送ると、同じトピックに画像を返します。画像を送るとプロンプトを返します。\n"
        "画像の下のボタンで、追加生成・高画質化・元画像の送信ができます。進捗メッセージからキャンセルできます。\n\n"
        "/settings でモデル、サンプラー、解像度、言語などを変更できます。\n"
        "bot status（グループでは General）で ComfyUI の状態確認と起動・停止ができます。\n"
        "negative でネガティブプロンプト、wd tagger でタグのしきい値を変更できます。",
    ),
    "back": ("« Back", "« 返回", "« 返回", "« 戻る"),
    "previous": ("◀ Previous", "◀ 上一頁", "◀ 上一页", "◀ 前へ"),
    "next": ("Next ▶", "下一頁 ▶", "下一页 ▶", "次へ ▶"),
    "current": ("Current: {value}", "目前：{value}", "当前：{value}", "現在：{value}"),
    "sampler_page": ("Choose a sampler ({page}/{pages}). Common samplers are on page 1.", "選擇取樣器（{page}/{pages} 頁，常用選項在第 1 頁）。", "选择采样器（{page}/{pages} 页，常用选项在第 1 页）。", "サンプラーを選択（{page}/{pages} ページ、よく使うものは 1 ページ目）。"),
    "sampler_offline": ("ComfyUI is stopped, so only common samplers are shown.", "ComfyUI 已停止，目前只顯示常用取樣器。", "ComfyUI 已停止，目前只显示常用采样器。", "ComfyUI が停止中のため、よく使うサンプラーだけ表示しています。"),
    "pick_model": ("Choose a model. The first image may take longer while the model loads.", "選擇模型。切換後的第一張圖需要載入模型，可能較慢。", "选择模型。切换后的第一张图需要加载模型，可能较慢。", "モデルを選択してください。変更後の最初の生成はモデルの読み込みに時間がかかります。"),
    "pick_size": ("Choose an Empty Latent Image resolution. The upscale factor stays the same.", "選擇 Empty Latent Image 的解析度，放大倍率維持原設定。", "选择 Empty Latent Image 的分辨率，放大倍率保持原设置。", "Empty Latent Image の解像度を選択してください。拡大倍率は維持されます。"),
    "pick_scale": ("Choose an upscale factor for Upscale Image.", "選擇 Upscale Image 的放大倍率。", "选择 Upscale Image 的放大倍率。", "Upscale Image の拡大倍率を選択してください。"),
    "portrait": ("Portrait", "直式", "竖版", "縦長"),
    "square": ("Square", "正方形", "正方形", "正方形"),
    "landscape": ("Landscape", "橫式", "横版", "横長"),
    "settings": ("TeleComfy settings. Changes are saved to the workflow immediately.", "TeleComfy 設定。變更會立即儲存到工作流。", "TeleComfy 设置。变更会立即保存到工作流。", "TeleComfy の設定。変更はすぐワークフローに保存されます。"),
    "model": ("Model", "模型", "模型", "モデル"),
    "sampler": ("Sampler", "取樣器", "采样器", "サンプラー"),
    "size": ("Resolution", "解析度", "分辨率", "解像度"),
    "scale": ("Upscale", "放大", "放大", "拡大"),
    "direct": ("Direct hires", "直出高清", "直出高清", "直接高画質"),
    "on": ("On", "開", "开", "オン"),
    "off": ("Off", "關", "关", "オフ"),
    "enable_topics": ("Enable Topics in group settings, then send /start again.", "請在群組設定中啟用「話題」，再傳送 /start。", "请在群组设置中启用「话题」，再发送 /start。", "グループ設定で「トピック」を有効にしてから、もう一度 /start を送ってください。"),
    "topic_permission": ("Couldn't create topics. Make the bot an admin with permission to manage topics, then send /start again.", "無法建立話題。請將 Bot 設為管理員並允許管理話題，再傳送 /start。", "无法创建话题。请将 Bot 设为管理员并允许管理话题，再发送 /start。", "トピックを作成できませんでした。Bot を管理者にしてトピックの管理を許可してから、もう一度 /start を送ってください。"),
    "ask_number": ("Enter {name} between {low} and {high} (suggested: {hint}).", "請輸入 {low}–{high} 的 {name} 值（建議 {hint}）。", "请输入 {low}–{high} 的 {name} 值（建议 {hint}）。", "{name} を {low}–{high} の数字で入力してください（目安は {hint}）。"),
    "bad_number": ("That value is invalid.", "這個數值無效。", "此数值无效。", "その値は使えません。"),
    "number_saved": ("Saved {name} = {value:g}.", "已儲存 {name} = {value:g}。", "已保存 {name} = {value:g}。", "{name} = {value:g} を保存しました。"),
    "negative": ("Current negative prompt", "目前的負向提示詞", "当前的负面提示词", "現在のネガティブプロンプト"),
    "negative_edit": ("Send a new negative prompt in this topic to replace the entire prompt.", "在這個話題傳送新的負向提示詞即可整段取代。", "在此话题发送新的负面提示词即可替换整段。", "このトピックに新しいネガティブプロンプトを送ると、全文が置き換わります。"),
    "negative_show": ("Show current negative prompt", "顯示目前的負向提示詞", "显示当前的负面提示词", "現在のネガティブプロンプトを表示"),
    "negative_saved": ("Negative prompt saved", "已儲存負向提示詞", "已保存负面提示词", "ネガティブプロンプトを保存しました"),
    "copy": ("Tap to copy", "點按複製", "点击复制", "タップでコピー"),
    "none": ("(None)", "（無）", "（无）", "（なし）"),
    "threshold": ("Image tagging threshold", "圖片標籤門檻", "图片标签阈值", "画像からプロンプトを作るときのしきい値"),
    "threshold_help": (
        "Lower values return more tags with more false positives. Higher values return fewer, more precise tags.\nChoose a button or send a number from 0.05 to 1. Send an image here to try it.",
        "門檻越低，標籤越多，也越容易出錯。門檻越高，標籤越少且較準確。\n請按按鈕或傳送 0.05–1 的數字，也可以傳圖片試用。",
        "阈值越低，标签越多，也越容易出错。阈值越高，标签越少且更准确。\n请点击按钮或发送 0.05–1 的数字，也可以发送图片试用。",
        "低いほどタグが増えますが誤りも増えます。高いほどタグが少なく正確になります。\nボタンで選ぶか、0.05–1 の数字を送ってください。ここに画像を送ると試せます。",
    ),
    "threshold_range": ("Send a number from 0.05 to 1.", "請傳送 0.05–1 的數字。", "请发送 0.05–1 的数字。", "0.05–1 の数字を送ってください。"),
    "threshold_saved": ("Threshold saved", "已儲存門檻", "已保存阈值", "しきい値を保存しました"),
    "booting": ("🔌 Starting ComfyUI…", "🔌 正在啟動 ComfyUI…", "🔌 正在启动 ComfyUI…", "🔌 ComfyUI を起動中…"),
    "offline": ("🔴 ComfyUI is stopped.\nSend a prompt to start it automatically.", "🔴 ComfyUI 已停止。\n傳送提示詞即可自動啟動。", "🔴 ComfyUI 已停止。\n发送提示词即可自动启动。", "🔴 ComfyUI は停止中。\nプロンプトを送ると自動で起動します。"),
    "busy": ("🟡 ComfyUI is generating ({jobs} bot jobs remaining).", "🟡 ComfyUI 正在生成（Bot 剩餘 {jobs} 個工作）。", "🟡 ComfyUI 正在生成（Bot 剩余 {jobs} 个任务）。", "🟡 ComfyUI で生成中（この Bot の残り {jobs} 件）。"),
    "external": ("🟢 ComfyUI is running and idle.\nIt was started outside the bot and will stay on.", "🟢 ComfyUI 已啟動，目前閒置。\n這個執行個體由外部啟動，會持續運作。", "🟢 ComfyUI 已启动，目前空闲。\n此实例由外部启动，会持续运行。", "🟢 ComfyUI は起動済み・待機中。\nBot の外部から起動されたため稼働を続けます。"),
    "idle": ("🟢 ComfyUI is running and idle.\nIt will stop around {time} if unused.", "🟢 ComfyUI 已啟動，目前閒置。\n若無新工作，約 {time} 自動停止。", "🟢 ComfyUI 已启动，目前空闲。\n若无新任务，约 {time} 自动停止。", "🟢 ComfyUI は起動済み・待機中。\n使わなければ {time} 頃に自動停止します。"),
    "power_on": ("🔌 Start", "🔌 啟動", "🔌 启动", "🔌 起動"),
    "power_off": ("⏻ Stop", "⏻ 停止", "⏻ 停止", "⏻ 停止"),
    "refresh": ("🔄 Refresh", "🔄 更新", "🔄 刷新", "🔄 更新"),
    "stop_busy": ("Wait for startup or generation to finish before stopping ComfyUI.", "請等啟動或生成完成後再停止 ComfyUI。", "请等启动或生成完成后再停止 ComfyUI。", "起動または生成が終わってから ComfyUI を停止してください。"),
    "waiting": ("⏳ Queued ({count} ahead)", "⏳ 排隊中（前面還有 {count} 個工作）", "⏳ 排队中（前面还有 {count} 个任务）", "⏳ 順番待ち中（前に {count} 件）"),
    "received": ("⏳ Request received", "⏳ 已收到請求", "⏳ 已收到请求", "⏳ 受け付けました"),
    "preparing": ("⏳ Preparing…", "⏳ 準備中…", "⏳ 准备中…", "⏳ 準備中です…"),
    "generating": ("🎨 Generating", "🎨 正在生成", "🎨 正在生成", "🎨 生成中"),
    "upscaling": ("✨ High-resolution pass", "✨ 正在高清重繪", "✨ 正在高清重绘", "✨ 高画質化中"),
    "remaining": ("About {seconds} s left", "約剩 {seconds} 秒", "约剩 {seconds} 秒", "残り約 {seconds} 秒"),
    "loading": ("⏳ Loading model and prompt…", "⏳ 正在載入模型與提示詞…", "⏳ 正在加载模型和提示词…", "⏳ モデルとプロンプトを読み込み中…"),
    "saving": ("🖼 Decoding, upscaling, and saving…", "🖼 正在解碼、放大及存檔…", "🖼 正在解码、放大并保存…", "🖼 デコード・拡大・保存中…"),
    "uploading": ("📤 Uploading…", "📤 正在上傳…", "📤 正在上传…", "📤 アップロード中…"),
    "cancel": ("✖️ Cancel", "✖️ 取消", "✖️ 取消", "✖️ キャンセル"),
    "cancelled": ("✖️ Cancelled", "✖️ 已取消", "✖️ 已取消", "✖️ キャンセルしました"),
    "finished": ("This job has already ended.", "這個工作已結束。", "这个任务已结束。", "この処理はすでに終了しています。"),
    "again": ("🎲 Generate 1 more", "🎲 再來 1 張", "🎲 再生成 1 张", "🎲 もう1枚"),
    "again4": ("🎲 Generate 4 more", "🎲 再來 4 張", "🎲 再生成 4 张", "🎲 もう4枚"),
    "hires": ("✨ High-res redraw", "✨ 高清重繪", "✨ 高清重绘", "✨ 高画質化"),
    "original": ("📎 Send original", "📎 傳送原圖", "📎 发送原图", "📎 元画像を送信"),
    "image_missing": ("Image missing. It may have been deleted from output/.", "找不到圖片，可能已從 output/ 刪除。", "找不到图片，可能已从 output/ 删除。", "画像が見つかりません。output/ から削除された可能性があります。"),
    "image_topic": ("Send images to wd tagger or to a topic you created.", "請將圖片傳到 wd tagger 或你自己建立的話題。", "请将图片发送到 wd tagger 或你自己创建的话题。", "画像は wd tagger か自分で作ったトピックに送ってください。"),
    "tagger_disabled": ("Image tagging is disabled. Set COMFY_TAG_WORKFLOW to enable it.", "圖片標籤功能尚未啟用。設定 COMFY_TAG_WORKFLOW 後即可使用。", "图片标签功能尚未启用。设置 COMFY_TAG_WORKFLOW 后即可使用。", "画像タグ付けは無効です。COMFY_TAG_WORKFLOW を設定すると有効になります。"),
    "image_prompt": ("Image prompt", "圖片提示詞", "图片提示词", "画像のプロンプト"),
    "no_tags": ("(No tags found)", "（找不到標籤）", "（未找到标签）", "（タグが見つかりませんでした）"),
    "cli_timeout": ("comfy CLI timed out. Check the bot log.", "comfy CLI 逾時，請查看 Bot 日誌。", "comfy CLI 超时，请查看 Bot 日志。", "comfy CLI がタイムアウトしました。Bot のログを確認してください。"),
    "cli_failed": ("comfy CLI failed. Check the bot log.", "comfy CLI 執行失敗，請查看 Bot 日誌。", "comfy CLI 执行失败，请查看 Bot 日志。", "comfy CLI の実行に失敗しました。Bot のログを確認してください。"),
    "boot_failed": ("ComfyUI failed to start. Check the bot log.", "ComfyUI 啟動失敗，請查看 Bot 日誌。", "ComfyUI 启动失败，请查看 Bot 日志。", "ComfyUI の起動に失敗しました。Bot のログを確認してください。"),
    "stop_failed": ("ComfyUI failed to stop. Check the bot log.", "ComfyUI 停止失敗，請查看 Bot 日誌。", "ComfyUI 停止失败，请查看 Bot 日志。", "ComfyUI の停止に失敗しました。Bot のログを確認してください。"),
    "generation_failed": ("ComfyUI generation failed. Check the bot log.", "ComfyUI 生成失敗，請查看 Bot 日誌。", "ComfyUI 生成失败，请查看 Bot 日志。", "ComfyUI での生成に失敗しました。Bot のログを確認してください。"),
    "telegram_failed": ("❌ Telegram delivery failed. Any generated image is in output/.", "❌ Telegram 傳送失敗。已生成的圖片在 output/。", "❌ Telegram 发送失败。已生成的图片在 output/。", "❌ Telegram への送信に失敗しました。生成した画像は output/ にあります。"),
    "job_failed": ("❌ Processing or delivery failed. Check the bot log.", "❌ 處理或傳送失敗，請查看 Bot 日誌。", "❌ 处理或发送失败，请查看 Bot 日志。", "❌ 処理または送信に失敗しました。Bot のログを確認してください。"),
    "workflow_failed": ("Couldn't load or change the workflow. Check the bot log.", "無法載入或修改工作流，請查看 Bot 日誌。", "无法加载或修改工作流，请查看 Bot 日志。", "ワークフローの読み込みまたは変更に失敗しました。Bot のログを確認してください。"),
}

LANGUAGE_INDEX = {language: index for index, language in enumerate(LANGUAGES)}


def translate(language, key, **values):
    return MESSAGES[key][LANGUAGE_INDEX[language]].format(**values)
