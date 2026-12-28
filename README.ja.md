# TeleComfy

[English](README.md) · [繁體中文](README.zh.md) · **日本語**

Telegram からローカルの ComfyUI で画像を生成できます。トピックにプロンプトを送ると進捗が表示され、生成画像が元のメッセージへの返信として届きます。

- チェックポイント、サンプラー、ステップ数、CFG、解像度、拡大倍率を Telegram から変更できます。
- ジョブのキャンセル、別シードでの追加生成、元の PNG の取得に対応しています。
- トピックを有効にした Telegram グループで Bot を使えます。

## クイックスタート

[uv](https://docs.astral.sh/uv/getting-started/installation/) をインストールし、[BotFather](https://t.me/BotFather) で Bot トークンを取得してください。ホストのセットアップでは、既存の ComfyUI を使うか、新しい作業領域に固定バージョンをインストールできます。

### アクセス権とローカル GPU の使用

Bot を利用できるグループメンバーは、運用者のローカル ComfyUI にジョブを送信できます。ジョブは GPU を使用し、同じキューに入ります。Bot は信頼できるグループにだけ追加してください。

[BotFather Mini App](https://t.me/BotFather) で対象の Bot を選び、**Access** を開いて **Restrict bot usage** を有効にし、**Allowed users** に利用を許可するアカウントを追加します。この設定は Telegram が管理します。TeleComfy のグループオーナーと管理者の権限は別に適用されます。TeleComfy には、画像生成をユーザーごとに許可するリストはありません。グループでこの設定を使う前に、別のテスト用 Bot を使い、リスト内とリスト外のアカウントでプロンプトの送信と画像のボタンをそれぞれ確認してください。

Bot の運用や画像の生成・共有にあたっては、適用される法律を守ってください。

### インストールと起動

```sh
git clone https://github.com/e2ne0/TeleComfy.git
cd TeleComfy
uv run --locked --no-dev setup_host.py --workspace /path/to/ComfyUI
```

確認する前に、使用するパスとダウンロード内容、容量を確認してください。`--workspace` で既存の ComfyUI や Windows Portable のフォルダーを指定できます。新規インストールは Apple Silicon、Linux の AMD／NVIDIA、Windows の NVIDIA に対応します。Windows の AMD では公式 ROCm Portable を指定してください。GPU を検出できない場合は、表示された `--backend` を指定します。CPU も明示的に指定できますが、生成は低速です。

高画質化には `--upscale`、画像のタグ付けには `--tagger` を追加してください。互換性のあるチェックポイントがすでにあれば再利用します。既定の SDXL は約 6.94 GB で、動作に十分なメモリが必要です。`.env` に `TELEGRAM_BOT_TOKEN` を設定してから起動します。

```sh
uv run --locked --no-dev bot.py
```

Telegram グループでトピックを有効にし、Bot を管理者にしてトピックの管理を許可します。General に `/start@YourBotUsername` を送信し、言語を選びます。グループにトピックを作成し、最初のプロンプトを送信してください。

`/start` はグループごとに一度だけ実行すれば十分です。操作用トピックと画像生成・タグ付け設定はグループごとに管理されます。言語は `/settings` で変更できます。ComfyUI の実行エンジン、生成キュー、起動・停止はすべてのグループで共有されます。

所属グループの画像生成設定、ネガティブプロンプト、タグ付けのしきい値を変更したり、ComfyUI の手動起動・停止ボタンを使ったりできるのは、グループのオーナーと管理者だけです。他のメンバーによる変更操作には返信しません。Bot を利用できるグループメンバーは、画像生成と設定の閲覧ができます。画像生成ジョブは必要に応じて ComfyUI を自動起動します。

グループのオーナーと管理者は、作成したトピックで `/topic_settings` を実行し、一時設定パネルから**チャット専用モード**を切り替えられます。チャット専用のトピックでも、オーナーと管理者は `/topic_settings` を使えます。解除すると画像生成とタグ付けを再開できます。保存済みの設定はアップグレードや再起動後も引き継がれます。

切り替え前に受け付けた処理は継続し、完了後に結果が投稿されます。チャット専用の間は、それらのメッセージのボタンを押しても Bot は応答しません。

画像を生成できるトピックで `/topic_settings` を使うと、適用される既定値を確認できます。グループの管理者は項目ごとに設定を変更したり、グループ設定の継承に戻したりできます。ネガティブプロンプトに `-` を指定すると空になります。グループの強制プロンプトは引き続き適用されます。

## ワークフロー

グループのオーナーと管理者は、Bot との個別チャットで `/start` を送り、グループを選んで強制ポジティブ・ネガティブプロンプトを設定できます。編集メッセージに新しい内容を返信すると保存され、`-` を返信すると消去されます。画像生成、再生成、高画質化、微調整では、強制プロンプトが各方向のプロンプトの先頭に入ります。グループに送信する写真や元画像にはプロンプトのメタデータを含めません。

各グループの `negative` トピックで、画像生成・再生成・高画質化の既定ネガティブプロンプトを設定できます。グループの初期値にはワークフローの既定値を使用します。`-` を送るとグループの既定値を空にできます。個別チャットで設定した強制ネガティブプロンプトは、有効なネガティブプロンプトの前に入ります。

ホストのセットアップでは、選択したチェックポイントで `workflow.local.json` を準備します。基本ワークフローで最初の画像を生成できます。初回のセットアップで拡大モデルを選ぶと、例の高画質化分岐も含まれます。手動で設定する場合は、[ワークフロー例](examples/text-to-image-hires.json)を基にモデル名を指定してください。

別の編集可能な ComfyUI ワークフロー JSON を使う場合は、`COMFY_WORKFLOW` に指定します。サンプルと同じように、主となる KSampler を 1 つ、ポジティブ用とネガティブ用の CLIP Text Encode ノードをそれぞれ 1 つ配置してください。ワークフローの値が各グループの初期設定になり、Telegram での変更はグループごとに保存されます。再生成と高画質化では元画像の生成パラメーターを使用し、リクエスト元グループの現在のネガティブプロンプトと強制プロンプトを適用します。

TeleComfy は [Comfy CLI](https://docs.comfy.org/comfy-cli/reference) で `127.0.0.1:8188` の ComfyUI に処理を依頼します。グループのオーナーと管理者は `/start` の **ComfyUI 起動プロファイル**で、自動、Apple Silicon の Mac、または Linux／Windows の AMD か NVIDIA を選び、起動ボタンを押せます。プロファイルはホスト全体に適用され、手動起動と自動起動で共通です。すでに稼働している ComfyUI はそのまま利用します。返信画像は Telegram に送信されます。

通常のインストールでは、まず ComfyUI 作業ディレクトリ内の `.venv` または `venv` を探し、次に有効な ComfyUI 環境を探します。[Windows Portable](https://docs.comfy.org/installation/comfyui_portable_windows) では、`COMFYUI_DIR` にパッケージのルートか内側の `ComfyUI` フォルダーを指定できます。TeleComfy は組み込み Python の GPU バックエンドを確認し、その Python で起動します。ホストの起動オプションは `.env` の `COMFY_LAUNCH_ARGS` で指定できます。アイドル時の自動停止は、CLI の管理下にあるサーバーと、現在の TeleComfy プロセスが起動した Portable サーバーに適用されます。

`COMFY_UPSCALE_MODEL` にインストール済みの拡大モデルのファイル名を設定すると、高解像度での再描画ボタンが使えます。

### 画像からテキスト

[画像からテキストに変換するワークフロー](examples/image-to-text.json)は同梱の WDTagger ノードを使います。ComfyUI の Python 環境を有効にして、TeleComfy のディレクトリで実行してください。

```sh
COMFYUI_DIR=/path/to/ComfyUI
uv pip install --python "$(command -v python)" -r custom_nodes/telecomfy_wd_tagger/requirements.txt
ln -s "$PWD/custom_nodes/telecomfy_wd_tagger" "$COMFYUI_DIR/custom_nodes/telecomfy_wd_tagger"
mkdir -p "$COMFYUI_DIR/models/wd_tagger"
cp examples/image-to-text.json tagger.local.json
```

[SmilingWolf の WD EVA02-Large Tagger v3](https://huggingface.co/SmilingWolf/wd-eva02-large-tagger-v3/tree/main)（Apache 2.0）から `model.safetensors` と `selected_tags.csv` をダウンロードし、`ComfyUI/models/wd_tagger/` にそれぞれ `wd-eva02-large-tagger-v3.safetensors` と `wd-eva02-large-tagger-v3.csv` として保存します。

ComfyUI を再起動してノードを読み込み、ワークフローを開いて画像を選びます。Telegram で使う場合は `.env` の `COMFY_TAG_WORKFLOW` に `tagger.local.json` の絶対パスを指定して TeleComfy を再起動します。既存グループでは `/settings` で `wd tagger` トピックを作ります。そのトピックまたは自分で作ったトピックに画像を送ると、タグが返ります。

Bot に管理者権限の **メッセージの削除** を許可すると、`settings` トピックに投稿された写真や画像ファイルが自動で削除されます。Bot からの返信はありません。

## 開発

```sh
uv run --locked pre-commit install
uv run --locked pre-commit run --all-files
```

フックは `uv.lock` で固定されたバージョンの Black を使って Python ファイルを整形します。

## ライセンス

[MIT ライセンス](LICENSE)を採用しています。ComfyUI、サードパーティーのノード、モデルの重みにはそれぞれのライセンスが適用されます。
