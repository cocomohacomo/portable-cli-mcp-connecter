# portable-cli-mcp-connecter

## 仕様書

- [CLI機能調査・仕様追補 v0.2](docs/CLI_CAPABILITY_SPEC_v0.2.md)

本仕様では、Claude CodeはClaude Agent SDKを第一経路、Antigravity CLIはACPを第一経路とし、各CLIのヘッドレス実行を補完経路として扱います。機能マトリクス、MCP公開要件、権限・承認、機能同等性監査に加え、障害分離、認証情報のUSBポータビリティ、クラッシュ整合性、再接続・復旧、Fault Injectionを含む高信頼アーキテクチャを定義しています。
