"""
pg-mcp: ローカルの PostgreSQL に「読み取り専用」でつなぐ MCP サーバー

- MCP Python SDK v2 (mcp>=2) の MCPServer を使っています。
  ※ v1 時代の記事にある `from mcp.server.fastmcp import FastMCP` は v2 では使えません
    （FastMCP は MCPServer に名前が変わりました）。
- 接続先は環境変数 DATABASE_URL で指定します。
  例: postgresql://mcp_readonly:パスワード@localhost:5432/mydb
  未設定なら libpq の環境変数（PGHOST / PGPORT / PGUSER / PGPASSWORD / PGDATABASE）を使います。
- stdio で通信するので、stdout に print() してはいけません（プロトコルが壊れます）。
  ログは stderr に出します。

安全のための多重防御:
  1. 専用の読み取り専用ロールで接続する（README の setup_readonly_role.sql）
  2. スーパーユーザーでの接続は既定で拒否する
  3. 毎回 READ ONLY トランザクションで実行し、最後は必ずロールバック
  4. 拡張クエリプロトコルで送るので、「SELECT 1; COMMIT; DROP ...」のような複文は PostgreSQL 側で拒否される
  5. 先頭キーワードが SELECT / WITH / VALUES / TABLE / SHOW / EXPLAIN 以外は実行しない
  6. statement_timeout と最大行数で、重いクエリ・巨大な結果を抑える
"""

from __future__ import annotations

import datetime as dt
import decimal
import logging
import math
import os
import re
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

# ---------------------------------------------------------------------------
# 設定（すべて環境変数で上書き可能）
# ---------------------------------------------------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL", "")
STATEMENT_TIMEOUT_MS = int(os.environ.get("PG_MCP_STATEMENT_TIMEOUT_MS", "10000"))
MAX_ROWS_LIMIT = int(os.environ.get("PG_MCP_MAX_ROWS", "1000"))
ALLOW_SUPERUSER = os.environ.get("PG_MCP_ALLOW_SUPERUSER") == "1"
MAX_CELL_CHARS = 2000  # 1セルあたりの最大文字数（長文カラム対策）

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="[pg-mcp] %(levelname)s %(message)s")
log = logging.getLogger("pg-mcp")

mcp = MCPServer(
    name="postgres-local",
    version="0.1.0",
    instructions=(
        "ローカルの PostgreSQL を読み取り専用で調べるためのツール群です。"
        "まず list_tables でテーブルを確認し、クエリを書く前に describe_table で列名・型・外部キーを確認してください。"
        "query は SELECT などの読み取り系 SQL を1文だけ実行できます。大きなテーブルには LIMIT や集計を使ってください。"
    ),
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


# ---------------------------------------------------------------------------
# DB 接続まわり
# ---------------------------------------------------------------------------
def _connect() -> psycopg.Connection:
    try:
        conn = psycopg.connect(
            DATABASE_URL,
            autocommit=True,  # トランザクションは下の _readonly_cursor で明示的に張る
            connect_timeout=5,
            application_name="pg-mcp",
        )
    except psycopg.OperationalError as e:
        raise ToolError(
            "PostgreSQL に接続できませんでした。DATABASE_URL（ホスト・ポート・ユーザー・パスワード・DB名）と、"
            f"PostgreSQL サービスが起動しているかを確認してください。\n詳細: {e}"
        ) from e

    if conn.info.parameter_status("is_superuser") == "on" and not ALLOW_SUPERUSER:
        user = conn.info.user
        conn.close()
        raise ToolError(
            f"スーパーユーザー（{user}）での接続は安全のため拒否しています。"
            "README の setup_readonly_role.sql で読み取り専用ロールを作り、DATABASE_URL をそのロールに変えてください。"
            "（どうしてもスーパーユーザーで使う場合は環境変数 PG_MCP_ALLOW_SUPERUSER=1）"
        )
    return conn


@contextmanager
def _readonly_cursor() -> Iterator[psycopg.Cursor]:
    """READ ONLY トランザクション内のカーソルを返す。抜けるときは必ずロールバックする。"""
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            conn.execute("SET TRANSACTION READ ONLY")
            # SET LOCAL 相当（このトランザクションの中だけ有効）
            conn.execute("SELECT set_config('statement_timeout', %s, true)", [str(STATEMENT_TIMEOUT_MS)])
            with conn.cursor() as cur:
                yield cur


def _fetch_dicts(cur: psycopg.Cursor, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
    cur.execute(sql, params)
    if cur.description is None:
        return []
    names = [d.name for d in cur.description]
    return [{k: _to_json(v) for k, v in zip(names, row)} for row in cur.fetchall()]


def _to_json(v: Any) -> Any:
    """psycopg が返す Python の値を JSON にできる形へ変換する。"""
    if v is None or isinstance(v, (bool, int)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else str(v)
    if isinstance(v, str):
        return v if len(v) <= MAX_CELL_CHARS else v[:MAX_CELL_CHARS] + f"…（{len(v)}文字中 {MAX_CELL_CHARS}文字まで表示）"
    if isinstance(v, decimal.Decimal):
        # numeric は精度を落とさないよう、整数でなければ文字列で返す
        return int(v) if v.is_finite() and v == v.to_integral_value() else str(v)
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, (dt.timedelta, uuid.UUID)):
        return str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"<bytea {len(bytes(v))} bytes>"
    if isinstance(v, (list, tuple)):
        return [_to_json(x) for x in v]
    if isinstance(v, dict):  # json / jsonb
        return {str(k): _to_json(x) for k, x in v.items()}
    return str(v)  # inet, range 型などは文字列表現で


# ---------------------------------------------------------------------------
# SQL の簡易チェック（本命の防御は READ ONLY トランザクションと読み取り専用ロール）
# ---------------------------------------------------------------------------
ALLOWED_FIRST_WORDS = ("select", "with", "values", "table", "show", "explain")
_LEADING = re.compile(r"\s+|--[^\n]*|/\*.*?\*/|\(", re.S)


def _first_keyword(sql: str) -> str:
    pos = 0
    while m := _LEADING.match(sql, pos):  # 先頭の空白・コメント・開きカッコを読み飛ばす
        if m.end() == pos:
            break
        pos = m.end()
    word = re.match(r"[A-Za-z]*", sql[pos:])
    return word.group(0).lower() if word else ""


def _check_readonly_sql(sql: str) -> None:
    word = _first_keyword(sql)
    if word not in ALLOWED_FIRST_WORDS:
        raise ToolError(
            f"このツールでは読み取り系の SQL（{' / '.join(w.upper() for w in ALLOWED_FIRST_WORDS)}）だけ実行できます。"
            f"受け取った SQL の先頭: {word.upper() or '（キーワードなし）'}"
        )


def _split_name(table: str, schema: str) -> tuple[str, str]:
    """'public.products' のような書き方も受け付ける。"""
    if "." in table and schema == "public":
        schema, table = table.split(".", 1)
    return schema.strip('"'), table.strip('"')


# ---------------------------------------------------------------------------
# ツール
# ---------------------------------------------------------------------------
@mcp.tool(annotations=READ_ONLY)
def list_schemas() -> dict[str, Any]:
    """接続中のデータベース名・ユーザーと、スキーマの一覧（システムスキーマを除く）を返します。"""
    with _readonly_cursor() as cur:
        info = _fetch_dicts(
            cur,
            "SELECT current_database() AS database, current_user AS user, "
            "split_part(version(), ' on ', 1) AS server_version",
        )[0]
        schemas = _fetch_dicts(
            cur,
            """
            SELECT n.nspname AS schema,
                   pg_get_userbyid(n.nspowner) AS owner,
                   count(c.oid) FILTER (WHERE c.relkind IN ('r','p','v','m','f')) AS tables_and_views
            FROM pg_namespace n
            LEFT JOIN pg_class c ON c.relnamespace = n.oid
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
            GROUP BY n.oid, n.nspname
            ORDER BY n.nspname
            """,
        )
    return {**info, "schemas": schemas}


@mcp.tool(annotations=READ_ONLY)
def list_tables(schema: str = "public") -> dict[str, Any]:
    """指定スキーマのテーブル・ビュー一覧を返します（推定行数、コメント、SELECT 権限の有無つき）。"""
    with _readonly_cursor() as cur:
        tables = _fetch_dicts(
            cur,
            """
            SELECT c.relname AS name,
                   CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'partitioned table'
                                  WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized view'
                                  WHEN 'f' THEN 'foreign table' END AS kind,
                   CASE WHEN c.reltuples >= 0 THEN c.reltuples::bigint END AS estimated_rows,
                   obj_description(c.oid, 'pg_class') AS comment,
                   has_table_privilege(c.oid, 'SELECT') AS can_select
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s
              AND c.relkind IN ('r','p','v','m','f')
              AND NOT c.relispartition
            ORDER BY c.relname
            """,
            [schema],
        )
    return {"schema": schema, "tables": tables}


@mcp.tool(annotations=READ_ONLY)
def describe_table(table: str, schema: str = "public") -> dict[str, Any]:
    """テーブル（またはビュー）の列定義・制約（主キー/外部キーなど）・インデックス・被参照関係を返します。
    クエリを書く前に、列名や結合キーを確認するために使ってください。"""
    schema, table = _split_name(table, schema)
    with _readonly_cursor() as cur:
        found = _fetch_dicts(
            cur,
            """
            SELECT c.oid::bigint AS oid, c.relkind::text AS relkind,
                   obj_description(c.oid, 'pg_class') AS comment
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
            """,
            [schema, table],
        )
        if not found:
            raise ToolError(f"{schema}.{table} が見つかりません。list_tables で名前を確認してください。")
        oid, relkind, comment = found[0]["oid"], found[0]["relkind"], found[0]["comment"]

        columns = _fetch_dicts(
            cur,
            """
            SELECT a.attname AS column,
                   format_type(a.atttypid, a.atttypmod) AS type,
                   NOT a.attnotnull AS nullable,
                   pg_get_expr(d.adbin, d.adrelid) AS default,
                   col_description(a.attrelid, a.attnum) AS comment
            FROM pg_attribute a
            LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE a.attrelid = %s::oid AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum
            """,
            [oid],
        )
        constraints = _fetch_dicts(
            cur,
            """
            SELECT conname AS name,
                   CASE contype WHEN 'p' THEN 'primary key' WHEN 'f' THEN 'foreign key'
                                WHEN 'u' THEN 'unique' WHEN 'c' THEN 'check'
                                WHEN 'x' THEN 'exclusion' ELSE contype::text END AS type,
                   pg_get_constraintdef(oid) AS definition
            FROM pg_constraint
            WHERE conrelid = %s::oid
            ORDER BY contype, conname
            """,
            [oid],
        )
        indexes = _fetch_dicts(
            cur,
            """
            SELECT indexrelid::regclass::text AS name, pg_get_indexdef(indexrelid) AS definition
            FROM pg_index WHERE indrelid = %s::oid ORDER BY 1
            """,
            [oid],
        )
        referenced_by = _fetch_dicts(
            cur,
            """
            SELECT conrelid::regclass::text AS from_table, pg_get_constraintdef(oid) AS definition
            FROM pg_constraint WHERE confrelid = %s::oid AND contype = 'f' ORDER BY 1
            """,
            [oid],
        )
        result: dict[str, Any] = {
            "table": f"{schema}.{table}",
            "comment": comment,
            "columns": columns,
            "constraints": constraints,
            "indexes": indexes,
            "referenced_by": referenced_by,
        }
        if relkind in ("v", "m"):
            cur.execute("SELECT pg_get_viewdef(%s::oid, true)", [oid])
            result["view_definition"] = cur.fetchone()[0]
    return result


@mcp.tool(annotations=READ_ONLY)
def query(sql: str, max_rows: int = 100) -> dict[str, Any]:
    """読み取り系の SQL を1文だけ実行し、結果を返します。
    SELECT / WITH / VALUES / TABLE / SHOW / EXPLAIN で始まる1文のみ実行できます（複数文は不可）。
    データの変更はできません。結果は max_rows 行まで（上限は PG_MCP_MAX_ROWS、既定1000）で、
    それを超えると truncated が true になります。"""
    _check_readonly_sql(sql)
    max_rows = max(1, min(max_rows, MAX_ROWS_LIMIT))
    rows: list[list[Any]] = []
    truncated = False
    with _readonly_cursor() as cur:
        try:
            # stream() は拡張クエリプロトコルで送るため、複文はサーバー側でエラーになる。
            # また1行ずつ受け取るので、巨大な結果を全部メモリに載せずに途中で打ち切れる。
            for row in cur.stream(sql):
                if len(rows) >= max_rows:
                    truncated = True
                    break
                rows.append([_to_json(v) for v in row])
            columns = [d.name for d in cur.description] if cur.description else []
        except psycopg.errors.QueryCanceled as e:
            raise ToolError(
                f"{STATEMENT_TIMEOUT_MS / 1000:g} 秒でタイムアウトしました。条件を絞るか集計してください。"
            ) from e
        except psycopg.Error as e:
            # 構文エラー等はそのまま返して、Claude に SQL を直してもらう
            raise ToolError(f"SQL エラー: {e}") from e
    return {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated}


@mcp.tool(annotations=READ_ONLY)
def explain_query(sql: str, analyze: bool = False) -> dict[str, Any]:
    """SQL の実行計画を返します。analyze=true にすると実際に実行して実測時間も出します
    （読み取り専用トランザクション内で実行され、最後にロールバックされます）。"""
    _check_readonly_sql(sql)
    if _first_keyword(sql) in ("explain", "show"):
        raise ToolError("EXPLAIN / SHOW ではなく、調べたい SELECT 文そのものを渡してください。")
    options = "ANALYZE, BUFFERS, " if analyze else ""
    with _readonly_cursor() as cur:
        try:
            plan = [r[0] for r in cur.stream(f"EXPLAIN ({options}VERBOSE, COSTS) {sql}")]
        except psycopg.errors.QueryCanceled as e:
            raise ToolError(f"{STATEMENT_TIMEOUT_MS / 1000:g} 秒でタイムアウトしました。") from e
        except psycopg.Error as e:
            raise ToolError(f"SQL エラー: {e}") from e
    return {"analyze": analyze, "plan": "\n".join(plan)}


def main() -> None:
    if not DATABASE_URL and not os.environ.get("PGDATABASE"):
        log.warning("DATABASE_URL が未設定です。PG* 環境変数か既定値で接続を試みます。")
    mcp.run()  # 既定は stdio（Claude Desktop / Claude Code からサブプロセスとして起動される）


if __name__ == "__main__":
    main()
