# pg-mcp — ローカル PostgreSQL 用 MCP サーバー（読み取り専用）

Claude Desktop から、手元で動いている PostgreSQL のテーブル構造を調べたり、SELECT を実行したりできるようにする MCP サーバーです。
Python + MCP SDK v2 + psycopg 3 で書いています。データの変更はできません。

## ファイル

| ファイル | 内容 |
|---|---|
| `server.py` | MCP サーバー本体 |
| `requirements.txt` | 依存パッケージ（mcp 2.x / psycopg 3） |
| `setup_readonly_role.sql` | 読み取り専用ロール `mcp_readonly` を作る SQL |
| `test_client.py` | Claude Desktop につなぐ前の動作確認スクリプト |
| `sample_data.sql` | 試し用のサンプルテーブル（任意） |

## 提供するツール

| ツール | できること |
|---|---|
| `list_schemas` | 接続先 DB 名・ユーザー・スキーマ一覧 |
| `list_tables` | テーブル/ビュー一覧（推定行数・コメント・SELECT 権限） |
| `describe_table` | 列・型・NULL 可否・デフォルト・コメント、主キー/外部キー、インデックス、被参照関係 |
| `query` | 読み取り系 SQL を1文だけ実行（既定 100 行、最大 1000 行） |
| `explain_query` | 実行計画（`analyze: true` で実測つき） |

---

## セットアップ（Windows）

以下、フォルダを `C:\Users\<ユーザー名>\source\pg-mcp` に置いた前提で書いています。好きな場所で構いません。

### 1. 仮想環境とパッケージ（Python 3.10 以上）

```powershell
cd C:\Users\<ユーザー名>\source\pg-mcp
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
```

### 2. 読み取り専用ロールを作る

```powershell
psql -U postgres -d 対象DB名 -v pw=好きなパスワード -f setup_readonly_role.sql
```

- `psql` にパスが通っていなければ `"C:\Program Files\PostgreSQL\17\bin\psql.exe"` のようにフルパスで（数字はバージョン）。
- pgAdmin の Query Tool で流す場合は、`:'pw'` を `'好きなパスワード'` に書き換えてから実行してください。
- PostgreSQL 14 以上が前提です（`pg_read_all_data` ロールを使うため）。13 以前ならファイル下部のコメントにある GRANT 方式を使ってください。

> スーパーユーザー（postgres）のままでもつなげますが、サーバー側で既定で拒否しています。
> スーパーユーザーは READ ONLY トランザクション内でもサーバー上のファイルを読む関数などが使えてしまうためです。

### 3. 動作確認（PowerShell）

```powershell
$env:DATABASE_URL = "postgresql://mcp_readonly:パスワード@localhost:5432/対象DB名"
$env:TEST_TABLE = "何かのテーブル名"   # 任意。指定すると describe_table と query も試す
.\.venv\Scripts\python test_client.py
```

ツール一覧と結果が表示され、最後の3つ（`[拒否されるはず]`）が `NG(エラー)` になっていれば正常です。

- パスワードに `@ : / # ?` などの記号を含む場合は URL エンコードが必要です（例: `@` → `%40`）。
- 試し用の DB がほしければ: `createdb -U postgres mcp_sample` → `psql -U postgres -d mcp_sample -f sample_data.sql`

### 4. Claude Desktop に登録

Claude Desktop の **Settings → Developer → Edit Config** で `claude_desktop_config.json` が開きます
（場所は `%APPDATA%\Claude\claude_desktop_config.json`）。次を追記します。

```json
{
  "mcpServers": {
    "postgres-local": {
      "command": "C:\\Users\\<ユーザー名>\\source\\pg-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Users\\<ユーザー名>\\source\\pg-mcp\\server.py"],
      "env": {
        "DATABASE_URL": "postgresql://mcp_readonly:パスワード@localhost:5432/対象DB名"
      }
    }
  }
}
```

- JSON の中ではバックスラッシュを `\\` と二重にします。パスは絶対パスで。
- すでに `mcpServers` がある場合は、その中に `"postgres-local": {...}` を足してください。
- 保存したら Claude Desktop を**完全に終了**（タスクトレイのアイコンからも終了）して起動し直します。

### 5. 使ってみる

新しいチャットで、たとえば:

- 「postgres-local でどんなテーブルがあるか見せて」
- 「売上テーブルの構造を調べて、先週の商品別売上トップ10を出して」
- 「このクエリが遅い理由を explain で見て」

---

## 安全の仕組み

2025年に、公式のリファレンス実装だった Postgres MCP サーバーで、
`SELECT 1; COMMIT; DROP SCHEMA public CASCADE;` のように **COMMIT で READ ONLY トランザクションを抜けてしまう** 脆弱性が見つかり、そのサーバーはアーカイブされました。
このサーバーは同じ穴を塞いだうえで、何重かに守っています。

1. **読み取り専用ロール**で接続（DB 側の権限で書き込み不可）— いちばん大事な層
2. **スーパーユーザー接続を既定で拒否**
3. 毎回 **READ ONLY トランザクション**で実行し、最後は必ず**ロールバック**
4. psycopg の `stream()`（拡張クエリプロトコル）で送るので、**複文は PostgreSQL 自体が拒否**
5. 先頭キーワードが `SELECT / WITH / VALUES / TABLE / SHOW / EXPLAIN` 以外は実行しない
6. **statement_timeout**（既定10秒）と**最大行数**で重いクエリや巨大な結果を抑える

実際に、スーパーユーザーで接続を許可した状態でも、COMMIT 抜け・`SELECT INTO`・CTE 内 DELETE・`nextval()` がすべて拒否されることを確認しています。

## 環境変数

| 変数 | 既定値 | 説明 |
|---|---|---|
| `DATABASE_URL` | （なし） | 接続文字列。未設定なら `PGHOST` / `PGUSER` などの libpq 変数を使う |
| `PG_MCP_STATEMENT_TIMEOUT_MS` | `10000` | 1クエリのタイムアウト（ミリ秒） |
| `PG_MCP_MAX_ROWS` | `1000` | `query` が返す最大行数 |
| `PG_MCP_ALLOW_SUPERUSER` | （なし） | `1` でスーパーユーザー接続を許可 |

## つまずきやすいところ

- **ネットの記事のコードが動かない**: v1 時代の `from mcp.server.fastmcp import FastMCP` は MCP SDK v2 では使えません。v2 では `from mcp.server.mcpserver import MCPServer` です。
- **`print()` しない**: stdio サーバーは stdout がそのまま通信路なので、print するとプロトコルが壊れます。ログは stderr へ。
- **Claude Desktop にツールが出ない**: `%APPDATA%\Claude\logs\mcp-server-postgres-local.log` にサーバーのエラー出力が出ます。まずは手順3の `test_client.py` が通るか確認を。
- **接続できない**: Windows の「サービス」で `postgresql-x64-NN` が実行中か、ポート番号（既定 5432）、パスワードの記号のエンコードを確認。
