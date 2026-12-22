# portable-cli-mcp-connecter

USB上のCLIエージェントを安全に起動・管理し、MCP経由で公開するためのポータブルランタイムです。Claude CodeとGoogle Antigravity CLIの機能を、それぞれの公式プログラム連携インターフェースを通じて公開することを目指します。

## 現在の実装状況

ポータブルランタイム、SQLite状態台帳、認証付きIPC、Worker RPC、Guardian/Supervisor管理下の固定Worker起動、RuntimeからのClaude/Antigravity Worker登録、MCP GatewayのStreamable HTTP JSON/SSE経路を実装中です。WorkerのIPC秘密情報はRuntimeが起動時に生成し、GuardianからWorkerへstdinパイプで渡します。設定ファイル、argv、環境変数には保存しません。

Claude Agent SDKとAntigravity ACPのアダプターはWorker内で起動できます。Claude側では公式SDKのsession list / metadata / transcript / fork / delete / rename / tag / subagent helperを実装し、Antigravity側ではACPがinitializeで広告したsession capabilityに従ってlist / load / fork / resume / close / delete / set-titleを実行します。未広告の機能は呼び出しを拒否します。検出された機能は、個別の動作検証が終わるまでUNKNOWNのままです。Workerは最大3回の再起動を行い、新しい世代のidentityを確認してからProxyを再接続します。中断した要求はUNKNOWNにし、自動再実行しません。MCP tools/callにprogressTokenが指定された場合、SessionEventBridge経由のProviderイベントと進捗通知を、そのMCPセッション専用SSEへ配信します。各セッションは独立した512件の再開バッファを持ちます。MCP `notifications/cancelled` は実行中tools/callへ相関され、Providerへキャンセルを要求します。確認できた場合のみCANCELLED、確認できない場合はUNKNOWNとし、二重実行を防ぎます。単なるHTTP切断をキャンセル扱いする機能、全機能の同等性監査、認証済みCLIを使った実機検証は継続課題です。Windows Job Objectsによる子孫プロセス回収と、対象MCP Streamable HTTP conformanceシナリオはCIで検証しています。CI成功と実CLI実機検証を区別し、未検証機能を利用可能と表示しません。

## 開発環境

- Python 3.11以上
- 追加ランタイム依存なし（初期基盤はPython標準ライブラリのみ）
- 対応OS: Windows / Linux
- macOSは非対応（動作保証・CI対象外）

開発用インストール:

```bash
python -m pip install -e .
```

## クイックスタート

作業用ディレクトリをポータブルルートとして初期化します。

```bash
portable-cli-mcp --root ./portable-runtime init
portable-cli-mcp --root ./portable-runtime doctor
portable-cli-mcp --root ./portable-runtime status
portable-cli-mcp --root ./portable-runtime probe
```

既定の構成では外部CLIを起動しません。ネイティブWorkerを起動する場合は `workers` に `claude` または `antigravity` と許可されたオプションを指定します。旧来の任意プロセス監視は `adapters` に実行ファイルと引数の配列を指定します。シェル文字列は受け付けません。

```json
{
  "schema_version": 1,
  "shutdown_grace_seconds": 8.0,
  "store_busy_timeout_ms": 5000,
  "data_dir": "data",
  "log_dir": "logs",
  "backup_dir": "backups",
  "adapters": {
    "example": ["python", "-m", "your_adapter"]
  }
}
```

Supervisorを起動するコマンド:

```bash
portable-cli-mcp --root ./portable-runtime supervise
```

終了時はGuardian経由で子プロセスを段階的に停止し、ランタイムが異常終了した場合もGuardianが標準入力の切断を検知して子プロセスの回収を試みます。状態DBのバックアップを `backups/` に作成します。子プロセスの引数に秘密情報を含めないでください。CLIの認証は各CLIの公式認証フローとホストOSのセキュアストレージを標準とします。

### MCP接続資格情報（ホストOSのセキュアストレージ）

リモートMCPサーバーの `auth_ref` が参照する資格情報は、USB上の設定や環境変数ではなく、ホストOSのCredential Manager / Secret Service / KWalletへ保存します。資格情報コマンドを使う場合は追加依存を導入します。

```bash
python -m pip install -e ".[keyring]"
portable-cli-mcp --root ./portable-runtime credential-set docs-token
portable-cli-mcp --root ./portable-runtime credential-status docs-token
portable-cli-mcp --root ./portable-runtime credential-rotate docs-token
portable-cli-mcp --root ./portable-runtime credential-delete docs-token
```

秘密情報は対話TTYの非表示プロンプトから入力し、確認入力を照合します。リダイレクトされた標準入力からの秘密入力は拒否します。秘密情報をコマンド引数・環境変数へ渡すオプションは設けていません。削除は既定で対話確認を要求し、`--yes` は自動化時に限って使用してください。別PCへの移行時はOSキーチェーンをコピーせず、対象PCで公式認証・資格情報登録をやり直します。バックアップには資格情報の秘密値を含めません。

## CLIへのプロンプト送信（session.send）を公開する

検出しただけの機能はMCPのツール一覧に出ません。`verify` が実際のCLIへテスト用プロンプトを1回送り、正しい返答を確認できた機能だけを公開します。現在確認できるのは `session.send` だけです。

1. `config/runtime.json` にCLIを登録します。相対パスはポータブルルート（USB側）が起点です。名前だけを書くとPATHから探します。

   ```json
   {
     "workers": {
       "claude": {"options": {"cli_path": "bin/claude.exe", "cwd": "work", "permission_mode": "acceptEdits"}},
       "antigravity": {"options": {"command": "bin/agy.exe", "workspace": "work"}}
     }
   }
   ```

   使わないCLIの項目は書かないでください。`cwd` と `workspace` のフォルダーは先に作成します。Claudeの利用には `python -m pip install -e ".[claude]"` が必要です。`cli_path` を省略すると、SDK同梱のCLI、PATH上のCLIの順に使います。Windowsでは `claude.exe` を指定します（`.cmd` / `.bat` は不可）。`"permission_mode": "acceptEdits"` は `cwd` 内のファイルの編集と削除を承認なしで許可します。毎回承認したい場合はこの項目を消します。

2. 各CLIを直接起動してログインします。

3. `serve` を停止した状態で確認します。契約中のプランの利用枠を少し消費します。

   ```bash
   portable-cli-mcp --root ./portable-runtime verify claude
   portable-cli-mcp --root ./portable-runtime verify antigravity
   ```

   `"verified": true` なら成功です。失敗時は `detail` に理由が出て、以前の確認結果も取り消されます。

4. トークンを発行して起動します。ツール名は `claude__session__send` / `antigravity__session__send` です。

   ```bash
   portable-cli-mcp --root ./portable-runtime token-issue --scope mcp:connect --scope claude:session.send --scope antigravity:session.send
   portable-cli-mcp --root ./portable-runtime serve
   ```

確認結果は、CLIのバージョンとサイズ、主な設定、PC、OSユーザーの組み合わせに対して保存します。どれかが変わると公開を止めるので、`verify` をやり直してください。ログアウトは検知できず、その場合は呼び出しがエラーになります。

45秒を超えた依頼は裏で続き、`run_id` を返します。`claude__run__result` / `antigravity__run__result` に渡すと答えを受け取れます。

同じスコープで、次のツールも使えます。

| ツール | 働き |
|---|---|
| `run__result` | 答えを待つ。実行中なら、これまでの作業と承認待ちの操作を返す |
| `run__list` / `run__cancel` | 最近の実行の一覧 / 実行の中止 |
| `approval__decide` | 承認待ちの操作を許可または拒否する。`runtime.json` の `"remote_approvals": false` で無効になり、承認はPCの `approval-decide` だけになる |

`session.send` は、`session_id` を渡さなければ新しい会話を始めます。会話の継続は `verify claude` で `session.resume` を確認できた場合だけ公開します。

### Claude WebからのOAuth接続

最初から最後までの手順は [Claude Webから呼び出すための設定手順](docs/CLAUDE_WEB_SETUP.md) にあります。ここでは個々のコマンドを説明します。 起動と終了だけなら、`PortableCLI.pyw` をダブルクリックして開くウィンドウでもできます。

Claude Webのカスタムコネクターから接続する場合は、公開URLを指定して `serve` を起動します。指定しない限りOAuthは無効で、従来どおりローカル専用です。

```bash
# 1. トンネルの公開URLを指定して起動（待ち受けは127.0.0.1のまま）
portable-cli-mcp --root ./portable-runtime serve --public-url https://your-host.example.com
# 2. Claude Webのカスタムコネクターに https://your-host.example.com/mcp を登録し、接続を始める
# 3. 同じPCで接続コードを発行し、開いた許可画面に入力する（10分間有効・1回限り）
portable-cli-mcp --root ./portable-runtime oauth-code --scope claude:session.send
# 接続の一覧と切断
portable-cli-mcp --root ./portable-runtime oauth-list
portable-cli-mcp --root ./portable-runtime oauth-revoke --all
```

許可される操作は `--scope` で指定した範囲だけです。`token-issue` のトークンは公開URLでは受け付けません。`config/runtime.json` に `tunnel` を設定して `serve --tunnel` を使うと、サーバーの準備後にngrokを起動し、公開URLが届くことを確かめてから公開します。終了時は先にトンネルを閉じます。ほかのトンネルを使う場合は `--public-url` だけを指定し、元の `Host` ヘッダーを保って転送してください。公開URLを変えた場合は接続をやり直してください。設計と制限は [Security and Transport Stage](docs/SECURITY_AND_TRANSPORT_STAGE_v0.1.md) を参照してください。

## ポータブルルート構成

```text
portable-runtime/
  config/       runtime.json（秘密情報を置かない）
  data/         runtime.sqlite3（run/event台帳）
  sessions/     provider session data（後続実装）
  events/       event payloads（後続実装）
  artifacts/    実行成果物（後続実装）
  logs/         診断ログ（後続実装）
  backups/      世代バックアップ
```

データベースはSQLite WALとFULL synchronousを使用します。USBメモリのファイルシステムによってWAL/flush/atomic renameの保証は異なるため、安全な取り外しを必須とし、突然の抜去に対する完全なデータ保全は保証しません。

## テスト

```bash
python -m unittest discover -s tests -v
```

CIはUbuntu / WindowsとPython 3.11 / 3.12 / 3.13の組み合わせで実行します。macOSは対応対象外であり、CIにも含めません。

## 仕様

- [CLI機能調査・高信頼アーキテクチャ仕様](docs/CLI_CAPABILITY_SPEC_v0.2.md)
- [Capability Registry / Native Adapter Contract](docs/ADAPTER_CONTRACT_v0.1.md)
- [Durable Bridge / MCP Gateway Service](docs/BRIDGE_GATEWAY_STAGE_v0.1.md)
- [2026-12-22 実装バッチ・検証範囲](docs/IMPLEMENTATION_BATCH_2026-12-22.md)
- [残課題一覧・実装順序](docs/RESIDUAL_WORK_REGISTER_2026-12-22.md)

仕様ではClaude CodeのAgent SDK、Antigravity CLIのACPを第一経路とし、各CLIのHeadless経路を補完として扱います。公式プログラム連携インターフェースで利用できる機能の同等性監査を目標とします。

## セキュリティ上の注意

- Tunnel URLだけを認証手段にしません。
- 認証情報を設定ファイル、CLI引数、ログ、MCP応答へ保存・出力しません。
- request_idが同じ要求は二重登録しません。同じIDで異なるpayloadを送ると拒否します。
- Gateway再起動後に結果を照合できない実行は `unknown` とし、自動再実行しません。
- 危険な権限回避モードを既定で有効にしません。
- 本リポジトリの初期段階はMCPサーバとして完成していません。


## Security and local MCP endpoint

The current implementation includes scoped bearer tokens, a durable approval queue, authenticated loopback IPC, and an authenticated MCP Streamable HTTP endpoint. Native provider stream selection is explicit and has a regression fix ensuring the stream branch is reachable only when the namespaced stream extension and progress token are both present. POST supports negotiated JSON or one-message SSE responses; GET supports session-bound SSE notifications with per-session `Last-Event-ID` recovery (512-event bounded window). Supplying `_meta.progressToken` on `tools/call` enables MCP progress notifications while preserving the normal invoke/result path. To explicitly select the provider's native stream path, also set the extension `_meta.portable-cli-mcp.stream: true`; persisted provider events and progress notifications are then forwarded to that session's GET stream. Token revocation and session deletion terminate open SSE streams. MCP `notifications/cancelled` requests are correlated to active tool calls and forwarded to the provider; unconfirmed cancellation is recorded as UNKNOWN. A raw HTTP disconnect is not treated as cancellation. See [Security and Transport Stage](docs/SECURITY_AND_TRANSPORT_STAGE_v0.1.md) for setup and limitations. The endpoint binds to loopback only and starts a tunnel only with `serve --tunnel`; requests for a public host name are served only with `serve --public-url`, and only with OAuth access tokens.
