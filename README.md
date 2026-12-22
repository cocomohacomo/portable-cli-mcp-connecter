# portable-cli-mcp-connecter

USB上のCLIエージェントを安全に起動・管理し、MCP経由で公開するためのポータブルランタイムです。Claude CodeとGoogle Antigravity CLIの機能を、それぞれの公式プログラム連携インターフェースを通じて公開することを目指します。

## 現在の実装状況

ポータブルランタイム、SQLite状態台帳、認証付きIPC、Worker RPC、Guardian/Supervisor管理下の固定Worker起動、RuntimeからのClaude/Antigravity Worker登録、MCP GatewayのStreamable HTTP JSON/SSE経路を実装中です。WorkerのIPC秘密情報はRuntimeが起動時に生成し、GuardianからWorkerへstdinパイプで渡します。設定ファイル、argv、環境変数には保存しません。

Claude Agent SDKとAntigravity ACPのアダプターはWorker内で起動できます。Claude側では公式SDKのsession list / metadata / transcript / fork / delete / rename / tag / subagent helperを実装し、Antigravity側ではACPがinitializeで広告したsession capabilityに従ってlist / load / fork / resume / close / delete / set-titleを実行します。未広告の機能は呼び出しを拒否します。検出された機能は、個別の動作検証が終わるまでUNKNOWNのままです。Workerは最大3回の再起動を行い、新しい世代のidentityを確認してからProxyを再接続します。中断した要求はUNKNOWNにし、自動再実行しません。MCP tools/callにprogressTokenが指定された場合、SessionEventBridge経由のProviderイベントと進捗通知を、そのMCPセッション専用SSEへ配信します。各セッションは独立した512件の再開バッファを持ちます。MCP `notifications/cancelled` は実行中tools/callへ相関され、Providerへキャンセルを要求します。確認できた場合のみCANCELLED、確認できない場合はUNKNOWNとし、二重実行を防ぎます。単なるHTTP切断の自動キャンセル、Windows Job Objects、完全な機能同等性監査、公式MCP conformance試験は継続課題です。CI成功と実CLI実機検証を区別し、未検証機能を利用可能と表示しません。

## 開発環境

- Python 3.11以上
- 追加ランタイム依存なし（初期基盤はPython標準ライブラリのみ）
- Windows / macOS / LinuxをCI対象とする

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

CIはUbuntu / Windows / macOSとPython 3.11 / 3.12 / 3.13の組み合わせで実行します。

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


## Native adapter parity progress

Claude Agent SDK now routes permission callbacks through the durable approval queue and exposes public session controls plus MCP server status/toggle/reconnect. Declarative PreToolUse deny rules are supported; arbitrary Python callbacks and secret-bearing MCP configuration are not accepted.

Antigravity ACP now handles workspace-confined file reads/writes, approval-gated terminal processes, permission decisions, form elicitation, and pending request cancellation. File writes and terminal execution require an operator decision. Form elicitation can be answered with `approval-decide --decision-json`; URL elicitation is declined. These are partial parity increments, not a claim that every CLI/TUI feature is exposed. Capabilities remain UNKNOWN until behaviorally verified. See [Native Adapter Stage](docs/NATIVE_ADAPTERS_STAGE_v0.1.md) and [Residual Work Register](docs/RESIDUAL_WORK_REGISTER_2026-12-22.md).

## Security and local MCP endpoint

The current implementation includes scoped bearer tokens, a durable approval queue, authenticated loopback IPC, and an authenticated MCP Streamable HTTP endpoint. Native provider stream selection is explicit and has a regression fix ensuring the stream branch is reachable only when the namespaced stream extension and progress token are both present. POST supports negotiated JSON or one-message SSE responses; GET supports session-bound SSE notifications with per-session `Last-Event-ID` recovery (512-event bounded window). Supplying `_meta.progressToken` on `tools/call` enables MCP progress notifications while preserving the normal invoke/result path. To explicitly select the provider's native stream path, also set the extension `_meta.portable-cli-mcp.stream: true`; persisted provider events and progress notifications are then forwarded to that session's GET stream. Token revocation and session deletion terminate open SSE streams. MCP `notifications/cancelled` requests are correlated to active tool calls and forwarded to the provider; unconfirmed cancellation is recorded as UNKNOWN. A raw HTTP disconnect is not treated as cancellation. See [Security and Transport Stage](docs/SECURITY_AND_TRANSPORT_STAGE_v0.1.md) for setup and limitations. The endpoint binds to loopback only; tunnel lifecycle and remote exposure remain disabled.
