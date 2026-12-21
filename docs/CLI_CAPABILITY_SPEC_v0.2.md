# CLI 機能調査・仕様追補 v0.2

- 対象リポジトリ: `cocomohacomo/portable-cli-mcp-connecter`
- 調査日: 2026-12-21
- 対象: Claude Code CLI / Antigravity CLI
- 状態: 公式ドキュメントに基づく設計追補。実機の各バージョンでの適合試験は未実施。
- 基本方針: CLIごとの機能を削らず、公式にサポートされたプログラム連携経路を優先してMCPへ公開する。

## 1. 調査結果と設計判断

### 1.1 Claude Code

AnthropicはClaude Codeをアプリケーションへ組み込む用途として **Claude Agent SDK** を公式提供している。SDKはClaude Codeのエージェントループとコンテキスト管理を利用し、組み込みツール、Hooks、サブエージェント、MCP、権限、セッション、Skills/Commands/Memory、Pluginsを扱える。PythonとTypeScriptが提供言語である。

SDKを使えない処理やCLI固有の補助操作では、CLIの非対話モード `claude -p` を使用する。CLIは `text` / `json` / `stream-json` の入出力形式、stdinからのストリーミング入力、セッション継続・再開・fork、モデル指定、権限モード、構造化出力、Hooksイベント、サブエージェント出力転送などを提供する。

**採用方針**
1. 第一経路: Claude Agent SDK (Python)。
2. 第二経路: `claude -p` + `--output-format stream-json`。SDKで公開されないCLI操作、互換性確認、診断用に使用。
3. インタラクティブTUIをPTY越しに操作する方式は、公式SDK/CLI連携で代替できない機能に限る。画面文字列の解析を通常経路にしない。
4. SDKの機能を独自の簡易エージェントループで再実装しない。

**重要な利用条件**
- Agent SDKを利用する製品が、Anthropicの事前承認なしに claude.ai ログインや claude.ai の利用枠を第三者へ提供することは認められていない。公式資料はAPIキー認証方式を案内している。
- SDK利用はAnthropic Commercial Terms等に従う。配布・商用化前に、SDK、CLI、依存コンポーネント、認証方式、利用者/顧客への提供形態を個別に確認する。
- 本アプリは利用者自身の認証情報を安全に利用する設計とし、認証情報の抽出・転送・共有を行わない。認証方式の適法性・規約適合性を確認できない場合、その方式を有効化しない。

### 1.2 Antigravity CLI

Googleの公式CLIは `agy`。プログラム連携に関して、次の2経路が公式に案内されている。

**ACP経路**
- `agy acp` は Agent Client Protocol (ACP) の stdio サーバを起動する。
- JSON-RPC over stdin/stdoutでACPクライアントと通信する。
- Antigravity CLIのエージェント、ツール、サインイン、設定を利用する。
- エディタ等のACPクライアントにCLIを組み込む用途として公式提供されている。

**Headless経路**
- `agy -p` / `--print` は非対話実行。
- 出力形式は `text` / `json` / `stream-json`。stream-jsonはNDJSONで、`init`、`step_update`、`result` 等のイベントを出力する。
- JSON結果にはconversation_id、status、response、duration、turn数、usage等が含まれる。
- `--continue` または `--conversation <id>` で会話を再開できる。
- `--input-format stream-json` と `--output-format stream-json` を組み合わせると、1プロセスに複数ターンの入力を送り、各ターンのresultイベントを受け取れる。
- `--json-schema` による構造化出力、モデル/agent/effort指定、権限モード等もサポートされる。

**採用方針**
1. 第一経路: `agy acp` をACPクライアントとして実装し、ACPが定義するセッション・プロンプト・更新・ツール・承認等の意味を保持する。
2. 第二経路: Headless NDJSON。ACP経路で利用できないCLI機能や、CLIコマンド固有の操作を補完する。
3. `agy` のTUIコマンドをMCPツールへ単純な文字列変換で置き換えない。UI専用操作は、API化できるか、操作結果を機械可読に取得できるかを個別判定する。
4. ACP仕様上の能力とAntigravity独自機能を区別し、ACP経由で利用できる範囲をバージョンごとに検証する。

## 2. 機能棚卸し

以下は公式資料で確認できた機能領域をMCP側の公開対象へ整理したもの。表の「実装状態」は未実装を意味する。公式APIでの公開可能性を実機・バージョン別に確認するまでは「完全対応」と扱わない。

### 2.1 Claude Code 機能マトリクス

| 機能領域 | 公式の連携経路/根拠 | MCP公開要件 | 状態 |
|---|---|---|---|
| 新規プロンプト実行 | Agent SDK / `claude -p` | 新規セッション、プロンプト送信 | 未実装 |
| 複数ターン対話 | SDK streaming/query / CLI stream-json | 既存実行への追加入力 | 未実装 |
| セッション一覧・状態 | SDK sessions / CLI resume・agents | 一覧、状態、詳細 | 未実装 |
| セッション再開・継続 | SDK sessions / `--continue`・`--resume` | ID指定再開、最新継続 | 未実装 |
| セッションfork | CLI `--fork-session` | forkと元セッションの識別 | 未実装 |
| 応答ストリーミング | SDK streaming / CLI stream-json | イベントを欠落させず転送 | 未実装 |
| 部分メッセージ | CLI `--include-partial-messages` | 部分応答イベント | 未実装 |
| 組み込みツール | SDK tools | Read/Write/Edit/Search/Bash等の実行状況・結果 | 未実装 |
| 権限・承認 | SDK permissions/canUseTool/hooks | ask/allow/deny、承認待ち、タイムアウト | 未実装 |
| Hooks | SDK hooks / CLI hook events | ライフサイクルイベントと決定結果 | 未実装 |
| サブエージェント | SDK subagents / CLI agents・forward-subagent-text | 起動、状態、親子関係、出力 | 未実装 |
| MCPサーバ連携 | SDK MCP / CLI --mcp-config | 接続状態、ツール公開、設定 | 未実装 |
| Skills / Commands / Memory | SDK configuration loading | 有効状態、読み込み元、利用状況 | 未実装 |
| Plugins | SDK plugins | インストール済みプラグインの認識・管理 | 未実装 |
| モデル・effort | CLI flags / SDK options | 現在値・指定・切替可能性 | 未実装 |
| 構造化出力 | CLI --json-schema / SDK structured output | JSON Schema指定と検証結果 | 未実装 |
| コスト・使用量 | SDK cost/usage | 実行ごとのusage・コスト情報 | 未実装 |
| ファイル変更巻き戻し | SDK checkpointing | checkpoint作成・一覧・復元 | 未実装 |
| 作業ディレクトリ | CLI --cwd/--add-dir等 | ワークスペースと許可範囲の管理 | 未実装 |
| 認証状態 | CLI auth status | 状態確認のみ。秘密情報は返さない | 未実装 |
| CLI更新・診断 | CLI commands | バージョン・診断・更新操作 | 未実装 |

### 2.2 Antigravity CLI 機能マトリクス

| 機能領域 | 公式の連携経路/根拠 | MCP公開要件 | 状態 |
|---|---|---|---|
| 新規会話・タスク | ACP / Headless -p | 新規セッション、プロンプト送信 | 未実装 |
| 複数ターン対話 | ACP / stream-json stdin | 既存セッションへの追加入力 | 未実装 |
| 会話再開・継続 | Headless --continue / --conversation | ID指定・最新会話の継続 | 未実装 |
| 応答ストリーミング | ACP updates / Headless NDJSON | イベント順序を保持して転送 | 未実装 |
| 実行ステップ・ツール | Headless step_update/tool_info | ツール名、引数、出力、エラー | 未実装 |
| 承認・権限 | ACP capability / CLI permission modes | 承認要求・応答、権限モード | 未実装 |
| ワークスペース | CLI cwd/project/add-dir関連 | 作業対象・追加ディレクトリ | 未実装 |
| モデル・effort | CLI flags / /model / /effort | 選択可能モデル、effortの照会・設定 | 未実装 |
| カスタムAgent | `agy agents`, `/agents`, ACP | agent一覧・選択・実行 | 未実装 |
| サブエージェント・Swarm | /agents /swarm /teamwork等 | 親子タスク・worker状態・結果 | 未実装 |
| ファイル編集・成果物 | ACP / Headless tool_info | ファイル変更・差分・成果物の取得 | 未実装 |
| Diff・レビュー | /diff / Artifact Review | 差分・レビューコメント等の取得可能性を検証 | 未実装 |
| Browser / Webツール | CLI機能・tool stream | 実行可能性と操作ログの公開 | 未実装 |
| Skills / Rules / Hooks | CLI設定・カスタマイズ | 読み込み状態・管理・実行イベント | 未実装 |
| Plugins | `agy plugin` / /plugin | 一覧・有効化・無効化・導入 | 未実装 |
| MCPサーバ管理 | `agy mcp` / /mcp | 一覧・追加・削除・有効/無効 | 未実装 |
| スケジュール・自動化 | /schedule等 | 登録・状態・取消のAPI可否を検証 | 未実装 |
| 使用量・クォータ | `agy usage` | 使用量・クォータ照会 | 未実装 |
| 認証状態 | `agy login --status` | 状態確認のみ。秘密情報は返さない | 未実装 |
| 会話管理 | `agy conversations` | 一覧・clean・compactの安全な公開 | 未実装 |
| CLI管理 | install/update/changelog等 | バージョン・診断・更新 | 未実装 |
| Voice / mic-serve | CLI専用機能 | 音声入出力の公開可否とMCP転送方式を検証 | 未実装 |

## 3. MCP Gateway API設計要件

### 3.1 共通リソース

- `agents://`: 利用可能なCLI Adapterとそのバージョン・能力一覧
- `sessions://{provider}/{session_id}`: セッション状態・メタデータ
- `runs://{run_id}`: 実行状態・終了理由・usage
- `artifacts://{artifact_id}`: 成果物メタデータと安全な取得口
- `events://{run_id}`: 実行イベントストリーム（クライアント/transportが対応する場合）

### 3.2 共通ツール群

共通化するのはライフサイクルと運用管理に限定し、CLI固有能力はprovider名前空間のツールとして残す。

- `provider.list_capabilities`
- `provider.get_status`
- `provider.auth_status`
- `provider.list_sessions`
- `provider.get_session`
- `provider.create_session`
- `provider.send_message`
- `provider.resume_session`
- `provider.fork_session`（対応providerのみ）
- `provider.cancel_run`
- `provider.get_run`
- `provider.list_artifacts`
- `provider.get_usage`
- `provider.get_events`

### 3.3 CLI固有ツール群

- Claude: hooks、plugins、skills、agents/subagents、checkpoint、permission mode、model/effort、MCP設定等を公式SDK/CLIが許す範囲で個別公開する。
- Antigravity: ACPセッション機能、agent管理、conversation管理、model/effort、permission mode、plugins、MCP管理、usage、swarm等を個別公開する。
- 同名でも意味・引数・権限・戻り値が異なる機能を、無理に共通スキーマへ押し込まない。
- 各ツールに `provider`、`provider_version`、`capability_id`、`risk_level`、`required_approval` を持たせる。

### 3.4 イベントモデル

内部イベントはprovider固有ペイロードを保持しつつ、共通の外枠を付与する。

- `event_id`, `run_id`, `session_id`, `provider`, `provider_version`
- `sequence`, `timestamp`, `event_type`
- `payload`（原データ。秘密情報のマスキング後）
- `is_terminal`, `correlation_id`

イベント順序、重複排除、再接続後の再送、バッファ上限、遅いクライアントへのバックプレッシャーを仕様化する。ストリームが切断してもCLI実行を勝手に終了せず、run_idで再取得できるようにする。

## 4. Capability Registry と機能同等性監査

各Adapterは起動時にCLI/SDKバージョン、OS、認証状態、利用可能な機能を検出し、Capability Registryへ登録する。

Capabilityレコード:
- `id`, `provider`, `provider_version`, `source_interface`
- `availability`: available / unavailable / unsupported / unknown
- `exposure`: native / mapped / partial / not_exposed
- `limitations`, `reason`, `alternative`
- `permission_class`, `required_scopes`

機能同等性監査では、公式ドキュメント・CLIヘルプ・SDK/ACPの能力情報をバージョンごとに取得し、公開ツールとの対応表を生成する。UI専用機能やAPI非公開機能を「対応済み」と偽装しない。非対応の場合は理由と代替手段を明示する。

**品質ゲート**
- 未調査の機能領域: 0（リリース対象バージョンについて）
- 公式インターフェースで利用可能かつ対象とした機能の未公開: 0
- 部分対応・非対応機能: 理由、制約、代替手段を必須記録
- CLI更新時: Capability差分レポートを自動生成
- バージョン未検証時: 機能を推測で有効化せず unknown とする

## 5. セキュリティ・承認要件

1. Cloudflare TunnelのURLは認証手段ではない。MCP Gateway側で強固な認証・認可を必須とする。
2. MCPクライアント単位の資格情報、権限スコープ、失効、監査ログを実装する。
3. CLIの承認をGatewayが勝手に許可してはならない。承認要求はクライアントへ伝達し、明示的な許可/拒否/期限切れを処理する。
4. `--dangerously-skip-permissions`、`bypassPermissions`等の危険モードは既定で禁止。管理者がローカル画面で明示的に許可し、警告と監査ログを残す場合のみ利用可能とする。
5. CLIの標準出力・イベント・tool arguments・ログからAPIキー、OAuth token、環境変数、個人情報をマスキングする。
6. 任意シェルコマンド実行をGateway自身の汎用ツールとして提供しない。CLIエージェントが必要とするコマンド実行はCLIの権限・sandbox・approval機構に委ねる。
7. 作業ディレクトリ、追加ディレクトリ、ファイルアクセス範囲を明示し、パストラバーサルとシンボリックリンクを検査する。
8. 実行キャンセル、最大実行時間、同時実行数、出力サイズ、イベントバッファ、トークン/コスト上限を設定可能にする。
9. USB取り外し・PCスリープ・プロセス異常終了・Tunnel切断時の状態遷移と復旧を定義する。

## 6. 実装優先順位

1. **調査基盤**: 対象CLIのバージョン検出、`--help`、公式機能一覧、ACP/SDK能力の収集。
2. **Claude Adapter**: Agent SDKでセッション・ストリーミング・承認・組み込みツール・Hooks・subagentsを接続。CLI stream-jsonとの整合性テスト。
3. **Antigravity Adapter**: ACP stdio JSON-RPCクライアントを実装。Headless NDJSONを補完経路として接続。
4. **Session/Event Bridge**: 実行状態永続化、イベント順序・再接続・キャンセル・復旧。
5. **Capability Registry**: 能力検出と未公開機能監査。
6. **MCP Gateway**: 共通ライフサイクルAPIとprovider固有ツールを公開。
7. **Approval/Security Bridge**: クライアント承認UI/プロトコル、資格情報、権限スコープ、監査。
8. **Tunnel/Portable Runtime**: Cloudflare Tunnel、USB起動、停止、異常復旧。
9. **Parity Test**: CLI/SDK/ACPの機能ごとに、MCP経由で同等の操作・結果・承認・イベントが得られるか自動検証。

## 7. 受け入れテスト要件

各機能について、最低限以下を自動テストする。

- 機能の存在検出と未対応判定
- MCPツールの入力検証、出力スキーマ、エラー伝播
- 新規/継続/再開/分岐セッション
- ストリーム途中切断、再接続、イベント重複/欠落、順序
- 承認待ち、許可、拒否、期限切れ、クライアント切断
- CLI異常終了、Gateway再起動、USB取り外し
- ファイル変更・コマンド実行の権限境界
- 機密情報のログ/イベント漏えい防止
- CLI更新前後のCapability差分
- 同一タスクをCLIネイティブ経路とMCP経路で実行した結果の比較

## 8. 調査で確認できた制約・未確定事項

- AntigravityのACPは公式に提供されるが、ACPの公開機能とAntigravity CLI固有の全UIコマンドが一対一でAPI化されているわけではない。各コマンドをACP、Headless、CLI subcommand、UI専用に分類する追加調査が必要。
- Headlessのstream-jsonは実行イベント・tool情報を提供するが、すべての対話UI操作を再現するAPIではない。
- Claude Agent SDKはCLIの主要機能を公開する公式経路だが、CLIの全TUI操作がSDK APIとして存在することを意味しない。
- MCPのツール呼び出しは通常request/responseである。長時間実行・継続イベント・承認待ちをどう表現するかはMCP transportとクライアント実装の対応を踏まえて決定する。
- したがって「全機能対応」は、公式に提供されたプログラム連携インターフェースで到達可能な機能を対象とする。非公開内部API、UI操作の画面座標再現、規約に反する認証再利用は対象外とする。

## 9. 公式参照資料

### Anthropic / Claude Code
- CLI reference: https://code.claude.com/docs/en/cli-reference
- Agent SDK overview: https://code.claude.com/docs/en/agent-sdk/overview
- Hooks reference: https://code.claude.com/docs/en/hooks
- Agent SDK sessions: https://code.claude.com/docs/en/agent-sdk/sessions
- Agent SDK streaming: https://code.claude.com/docs/en/agent-sdk/streaming
- Agent SDK permissions: https://code.claude.com/docs/en/agent-sdk/permissions

### Google / Antigravity
- CLI commands reference: https://antigravity.google/docs/cli/reference/
- Headless mode: https://antigravity.google/docs/cli/headless/
- ACP server: https://antigravity.google/docs/cli/acp/
- CLI features: https://antigravity.google/docs/features/?tab=cli
- MCP: https://antigravity.google/docs/mcp/

---

## 変更履歴

- v0.2 (2026-12-21): 公式SDK/ACP/Headlessの調査を反映。Claude Agent SDKを第一経路、Antigravity ACPを第一経路、両者のHeadless CLIを補完経路とする方針、機能マトリクス、MCP API要件、Capability監査、セキュリティ、受け入れテストを追加。
