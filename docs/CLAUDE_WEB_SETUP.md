# Claude Webから呼び出すための設定手順（Windows）

USBメモリ上のClaude CLIとAntigravity CLIを、Claude Webからサブエージェントとして呼び出すまでの手順です。USBは `F:`、このリポジトリは `F:\pcmc`、CLIなどを置くフォルダーは `F:\pcmc\portable-runtime` とします。PCにPython 3.11以上が必要です。コマンドはPowerShellで実行します。

ドライブ文字が変わった場合は、`cd F:\pcmc` の `F:` だけを読み替えてください。設定は `portable-runtime` からの相対パスなので、書き直しも `verify` のやり直しも不要です。

## 最初の1回

1. **インストールと初期化**

   ```powershell
   git clone -b claude/project-thread-fvtfr6 https://github.com/cocomohacomo/portable-cli-mcp-connecter.git F:\pcmc
   cd F:\pcmc
   py -m pip install ".[claude]"
   py -m portable_cli_mcp.cli --root portable-runtime init
   mkdir portable-runtime\bin, portable-runtime\work
   dir portable-runtime\config\runtime.json
   ```

   PR 18をマージした後は、`-b claude/project-thread-fvtfr6` を省きます。`pip install` に `-e` は付けません。付けるとドライブ文字が記録され、文字が変わったときに起動できなくなります。

   コードを更新するときは次を実行します。exFATなどのUSBでは普通の `git pull` が `dubious ownership` で止まるため、`-c safe.directory` を付けます。

   ```powershell
   git -c safe.directory=F:/pcmc pull
   py -m pip install ".[claude]"
   ```

2. **ngrokとCLIの準備**: [ngrok](https://dashboard.ngrok.com/)の無料アカウントを作り、Windows版の `ngrok.exe` を `portable-runtime\bin` に置きます。ダッシュボードで固定ドメイン（Domains）と認証トークン（Your Authtoken）を確認し、トークンをこのPCに登録します。トークンはUSBではなく、PCの `%LocalAppData%\ngrok\ngrok.yml` に保存されます。

   ```powershell
   .\portable-runtime\bin\ngrok.exe config add-authtoken 自分のトークン
   ```

   続けて、2つのCLIも `bin` に置きます。USBの別の場所に既にある場合は、コピーせずに手順3でその場所を書いても構いません。まだなければ、公式のインストーラーで一度PCに入れてからコピーします（[Claude Code](https://code.claude.com/docs/en/setup)、[Antigravity CLI](https://antigravity.google/docs/cli/acp/)）。

   ```powershell
   irm https://claude.ai/install.ps1 | iex
   irm https://antigravity.google/cli/install.ps1 | iex
   copy "$env:USERPROFILE\.local\bin\claude.exe" portable-runtime\bin\
   copy "$env:LOCALAPPDATA\agy\bin\agy.exe" portable-runtime\bin\
   .\portable-runtime\bin\claude.exe --version
   .\portable-runtime\bin\agy.exe --version
   ```

3. **設定**: `portable-runtime\config\runtime.json` の `workers` と `tunnel` を次のように書き換えます。`cli_path` と `command` は実際の場所に合わせます。相対パスは `portable-runtime` が起点です。使わないCLIの項目は削除します。

   ```json
   {
     "workers": {
       "claude": {"options": {"cli_path": "bin/claude.exe", "cwd": "work", "permission_mode": "acceptEdits"}},
       "antigravity": {"options": {"command": "bin/agy.exe", "workspace": "work"}}
     },
     "tunnel": {
       "provider": "ngrok",
       "command": "bin/ngrok.exe",
       "public_url": "https://自分の固定ドメイン"
     }
   }
   ```

4. **CLIへのログインと動作確認**: `.\portable-runtime\bin\claude.exe` と `.\portable-runtime\bin\agy.exe` をそれぞれ直接起動してログインし、終了します。続けて次を実行し、どちらも `"verified": true` になることを確認します。契約中の利用枠を少し使います。

   ```powershell
   py -m portable_cli_mcp.cli --root portable-runtime verify claude
   py -m portable_cli_mcp.cli --root portable-runtime verify antigravity
   ```

5. **起動**: `"state": "serving"` と表示されたら公開されています。使う間は、このウィンドウを開いたままにします。

   ```powershell
   py -m portable_cli_mcp.cli --root portable-runtime serve --tunnel
   ```

6. **Claude Webに登録**: [コネクターの設定](https://claude.ai/customize/connectors)でカスタムコネクターを追加し、URLに `https://自分の固定ドメイン/mcp` を入力して接続します。このURLは `PortableCLI.pyw` の画面にも表示され、「コピー」で写せます。ngrokの確認画面が出たら「Visit Site」を押します。
7. **接続を許可**: `F:\pcmc\PortableCLI.pyw` で起動した場合は、「接続コードを発行」を押します。コードが表示され、自動でコピーされるので、開いた許可画面に貼り付けます（10分間有効・1回限り）。手順5のPowerShellで起動した場合は、別のPowerShellでコードを発行します。

   ```powershell
   cd F:\pcmc
   py -m portable_cli_mcp.cli --root portable-runtime oauth-code --scope claude:session.send --scope antigravity:session.send
   ```

8. **試す**: 新しいチャットでコネクターを有効にし、「USBのClaudeに『1から10まで足して』と頼んで」のように依頼します。

## 2回目以降

USBを挿し、`F:\pcmc\PortableCLI.pyw` をダブルクリックして「起動」を押します。「動作中」になればClaudeから使えます。終わるときは「終了」を押し、「USBを取り外せます。」と出てからUSBを取り外します。ウィンドウを閉じても同じように終了します。

別の画面でサーバーが既に動いている場合は、終了して起動し直すかを確認します。ローカルのポートは空いている番号を自動で選びます。この画面は `src` のコードを直接使うため、コードの更新は `git pull` だけで済みます。CLIや `runtime.json` を変えた後の最初の起動では、CLIの動作確認（`verify`）も自動で行います。PowerShellで手順5を実行しても起動できます（終了は `Ctrl+C`）。

コネクターを接続し直すときは、「動作中」の間に「接続コードを発行」を押し、許可画面に貼り付けます。コードを持つ人はこのPCのCLIを使えるようになるため、チャットなどには貼らないでください。

ngrokのトークンは、「表示」を押したときだけ画面に出し、1分後に隠します。PC側のngrokの設定から読むだけで、USBやログには保存しません。トークンを知られると自分のngrokアカウントを使われるため、画面の写真やチャットに載せないでください。

別のPCでは、手順1の `pip install`、手順2のトークン登録、手順4をそのPCでも行います。

## 使い方の注意

- **長い依頼**: Claude側は1回の呼び出しを一定時間で打ち切ります（チャットは240秒、Claude Codeのセッションでは60秒を確認）。そのため45秒を超えた依頼は裏で続け、Claudeが `run__result` で答えを受け取ります。1件の上限は1時間です。
- **ファイルの変更**: 手順3の設定（`"permission_mode": "acceptEdits"`）では、Claude CLIは `work` 内のファイルの作成・編集・移動・削除を承認なしで行います。Claude Webからの依頼だけでファイルが変わるため、`work` には消えて困るファイルの原本を置かないでください。
- **Antigravityのファイル変更**: Antigravityは標準の設定のままなので、`work` 内のファイルの作成や編集にも承認が必要です。
- **承認が必要な操作**: コマンドの実行、`work` の外の変更、Webページの取得などは、1件ずつ承認が必要です。エージェントが承認を待つと、Claudeのチャットに操作の内容が表示されます。許可するか拒否するかを答えると、Claudeが `approval__decide` で伝えます。10分以内に答えないと拒否されます。コネクターの設定では、`approval__decide` を「常に確認」のままにしてください。自動許可にすると、あなたが見ないままコマンドが動くことがあります。
- **承認の設定**: `runtime.json` の最上位に `"remote_approvals": false` を加えると、承認はPCでしかできなくなります（`approval-list` と `approval-decide 表示されたID --allow`）。Claude CLIのファイル編集も毎回承認したい場合は、`permission_mode` の項目を消します。
- **使えるツール**: Claude CLIは、ファイルの読み書き、検索、PowerShell、Web検索、サブエージェントなど、そのCLIが標準で持つツールをすべて使えます。`work` に置いた `CLAUDE.md` やスキルも読ませる場合は、`claude` の `options` に `"setting_sources": ["project"]` を加えます。
- **続きの依頼**: 答えに付く `session_id` を使って、Claudeが同じ会話を続けられます。会話の記録は、USBではなくそのPCのユーザーフォルダー（`.claude` と `.gemini`）に残ります。
- **同時実行と中止**: 複数の依頼を同時に進められます（1つのCLIにつき4件まで）。「止めて」と頼むと `run__cancel` で中止します。
- **接続の取り消し**: `oauth-revoke --all` ですべての接続を無効にします。
- **ngrok無料プランの上限**: 月に1 GB、20,000リクエストです。

## うまくいかないとき

| 表示 | 対応 |
|---|---|
| `verified: false` で `auth_required` や `Not logged in` | そのCLIを直接起動してログインし直す |
| Antigravityで `auth_required` が続く | `.\portable-runtime\bin\agy.exe acp --login` でログインする |
| `InstanceAlreadyRunning` | サーバーが別の画面で既に動いている。`PortableCLI.pyw` の「起動」を押し、確認画面で「はい」を選ぶと切り替わる |
| `Errno 10048` | ポートを別のプログラムが使用中。`--port` を付けずに `serve --tunnel` を実行すると、空いている番号を自動で選ぶ |
| `Invalid control character` や `Cannot read ... runtime.json` | 表示された行のJSONを直す。文字列の途中の改行や、閉じ忘れた `"` が原因のことが多い |
| `ngrok is not signed in on this PC` | 手順2のトークン登録を行う |
| `ERR_NGROK_334` | 同じURLを使っている別のngrokを終了する |
| `did not reach this server` | `public_url` が自分の固定ドメインと一致しているか確認する |
| 許可画面で「コードが正しくない」 | 「接続コードを発行」か `oauth-code` で新しいコードを発行する |
| ツールが一覧に出ない | `verify` が成功しているか、`oauth-code` の `--scope` に含めたか確認する |
