"""Zero-trust, read-only DuckDB SQL research sandbox over the APEX data-lake catalog.

W7-C (Lane A, offline research only). Lets operators and licensees run institutional SQL over the
zero-copy views registered in ``state/catalog.duckdb`` (built by :mod:`apex.data_catalog`), plus a small
set of curated BQL-style research presets, without any path to mutation, filesystem exfiltration,
extension loading, configuration changes or host-path leakage.

Defence in depth (every layer fails closed):

1. ``validate_readonly_sql`` -- a real lexer (strings, quoted identifiers, ``--`` and ``/* */`` comments;
   nested/unclosed comments, escape strings, dollar quotes and parameters are rejected) followed by
   token-level rules: single statement, first keyword ``SELECT``/``WITH``, forbidden DML/DDL/admin keywords,
   forbidden file/system/external functions, no string-literal or path-like table references, length cap,
   and an optional registered-view allowlist that excludes CTE names declared in ``WITH``.
2. ``execute_readonly_query`` -- opens the catalog with ``read_only=True``, disables extension autoload,
   caps threads/memory, restricts file access to the catalog's own dataset directories, disables external
   access, locks the configuration, wraps the query as ``SELECT * FROM (<q>) AS _apex_q LIMIT n+1`` and
   interrupts long-running queries.
3. Viewer sanitisation of every output cell and error string (finite numbers only, exact ``Decimal``
   strings, ISO timestamps, masked ``0x`` addresses, redacted 32-byte hex secrets, scrubbed host paths,
   redacted secret-named columns).

``duckdb`` is imported lazily so the firewall, presets and sanitisation work where DuckDB is not installed.

Usage:
    python -m apex.sql_workbench --db state/catalog.duckdb --manifest state/catalog_manifest.json \
        --out state/sql_workbench.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, TypedDict
from uuid import UUID

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.sql_workbench.v1"

MAX_SQL_CHARS = 4000
MAX_ROWS_CAP = 500
DEFAULT_MAX_ROWS = 200
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_THREADS = 2
DEFAULT_MEMORY_LIMIT = "1GB"
MAX_CELL_CHARS = 2000
MAX_ERROR_CHARS = 300
MAX_MANIFEST_BYTES = 32 * 1024 * 1024
TOP_DATASETS = 10

_VIEW_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class SqlSandboxError(ValueError):
    """Raised when SQL is rejected by the firewall or fails inside the read-only sandbox (message is viewer-safe)."""


# ---------------------------------------------------------------------------------------------------------
# Component 1 -- lexer + read-only SQL firewall
# ---------------------------------------------------------------------------------------------------------

FORBIDDEN_KEYWORDS: FrozenSet[str] = frozenset(
    {
        "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "REPLACE", "TRUNCATE", "MERGE", "UPSERT",
        "ATTACH", "DETACH", "COPY", "EXPORT", "IMPORT", "LOAD", "INSTALL", "PRAGMA", "CALL", "SET", "RESET",
        "USE", "VACUUM", "CHECKPOINT", "EXEC", "EXECUTE", "PREPARE", "DEALLOCATE", "TRANSACTION", "BEGIN",
        "COMMIT", "ROLLBACK", "ABORT", "GRANT", "REVOKE", "PIVOT", "UNPIVOT", "DESCRIBE", "SHOW", "SUMMARIZE",
        "EXPLAIN", "TABLE", "ANALYZE",
    }
)

FORBIDDEN_FUNCTIONS: FrozenSet[str] = frozenset(
    {
        "read_parquet", "read_csv", "read_csv_auto", "read_json", "read_json_auto", "read_json_objects",
        "read_ndjson", "read_ndjson_auto", "read_ndjson_objects", "read_text", "read_blob", "read_xlsx",
        "parquet_scan", "parquet_metadata", "parquet_schema", "parquet_file_metadata", "parquet_kv_metadata",
        "csv_scan", "sniff_csv", "glob", "getenv", "current_setting", "which_secret", "duckdb_settings",
        "duckdb_secrets", "duckdb_extensions", "duckdb_databases", "duckdb_views", "duckdb_tables",
        "sqlite_scan", "sqlite_attach", "postgres_scan", "postgres_attach", "mysql_scan", "http_get",
        "http_post", "httpfs", "iceberg_scan", "iceberg_metadata", "delta_scan", "query_table",
        "json_execute_serialized_sql", "load_aws_credentials", "force_checkpoint", "st_read",
    }
)
# Whole families blocked by prefix/suffix so new DuckDB readers/scanners cannot slip through.
FORBIDDEN_FUNCTION_PREFIXES: Tuple[str, ...] = (
    "read_", "duckdb_", "parquet_", "sqlite_", "postgres_", "mysql_", "pragma_", "http", "iceberg_",
    "json_execute",
)
FORBIDDEN_FUNCTION_SUFFIXES: Tuple[str, ...] = ("_scan",)
# Blocked only when called (``query('...')`` executes an arbitrary SQL string); plain columns named so stay legal.
FORBIDDEN_CALLS: FrozenSet[str] = frozenset({"query"})

SAFE_SYSTEM_RELATIONS: FrozenSet[str] = frozenset({"information_schema.tables", "information_schema.columns"})
SAFE_TABLE_FUNCTIONS: FrozenSet[str] = frozenset({"range", "generate_series", "unnest"})

_PUNCT = frozenset("(),.+-*/%=<>!|&^~:[]{}@#")
_CLAUSE_END = frozenset(
    {
        "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET", "UNION", "EXCEPT", "INTERSECT", "WINDOW",
        "QUALIFY", "ON", "USING", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL", "POSITIONAL",
        "ASOF", "ANTI", "SEMI", "OUTER", "LATERAL", "SAMPLE", "TABLESAMPLE", "SELECT", "RETURNING", "FETCH",
    }
)


@dataclass(frozen=True)
class _Tok:
    kind: str  # WORD | QIDENT | STRING | NUMBER | OP
    value: str
    start: int
    end: int

    @property
    def upper(self) -> str:
        return self.value.upper()


def _lex(sql: str) -> Tuple[List[_Tok], List[Tuple[int, int]]]:
    """Tokenise ``sql`` into significant tokens plus comment spans, rejecting anything ambiguous."""
    toks: List[_Tok] = []
    comments: List[Tuple[int, int]] = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c in " \t\r\n\f":
            i += 1
            continue
        if ord(c) < 32 or c == "\x7f":
            raise SqlSandboxError("control characters are not allowed in SQL")
        if c == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            comments.append((i, j))
            i = j
            continue
        if c == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            if j < 0:
                raise SqlSandboxError("unclosed block comment")
            if "/*" in sql[i + 2 : j]:
                raise SqlSandboxError("nested block comments are not allowed")
            comments.append((i, j + 2))
            i = j + 2
            continue
        if c == "*" and sql.startswith("*/", i):
            raise SqlSandboxError("stray block-comment terminator")
        if c == "'":
            j = i + 1
            while True:
                k = sql.find("'", j)
                if k < 0:
                    raise SqlSandboxError("unterminated string literal")
                if k + 1 < n and sql[k + 1] == "'":
                    j = k + 2
                    continue
                break
            if toks and toks[-1].kind == "WORD" and toks[-1].end == i and toks[-1].upper == "E":
                raise SqlSandboxError("escape-string literals are not allowed")
            toks.append(_Tok("STRING", sql[i + 1 : k].replace("''", "'"), i, k + 1))
            i = k + 1
            continue
        if c == '"':
            j = i + 1
            while True:
                k = sql.find('"', j)
                if k < 0:
                    raise SqlSandboxError("unterminated quoted identifier")
                if k + 1 < n and sql[k + 1] == '"':
                    j = k + 2
                    continue
                break
            ident = sql[i + 1 : k].replace('""', '"')
            if not ident or any(ch in ident for ch in "/\\:.") or any(ord(ch) < 32 for ch in ident):
                raise SqlSandboxError("quoted identifier is empty or path-like")
            toks.append(_Tok("QIDENT", ident, i, k + 1))
            i = k + 1
            continue
        if c == "$":
            raise SqlSandboxError("dollar-quoted strings and positional parameters are not allowed")
        if c == "?":
            raise SqlSandboxError("prepared-statement parameters are not allowed")
        if c == "`":
            raise SqlSandboxError("backtick identifiers are not allowed")
        if c.isdigit() or (c == "." and i + 1 < n and sql[i + 1].isdigit()):
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in "._"):
                if sql[j] in "eE" and j + 1 < n and sql[j + 1] in "+-":
                    j += 1
                j += 1
            toks.append(_Tok("NUMBER", sql[i:j], i, j))
            i = j
            continue
        if c.isalpha() or c == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            toks.append(_Tok("WORD", sql[i:j], i, j))
            i = j
            continue
        if c == ";":
            toks.append(_Tok("OP", ";", i, i + 1))
            i += 1
            continue
        if c in _PUNCT:
            toks.append(_Tok("OP", c, i, i + 1))
            i += 1
            continue
        raise SqlSandboxError(f"unexpected character {c!r} in SQL")
    return toks, comments


def _is_forbidden_function(name: str) -> bool:
    low = name.lower()
    return (
        low in FORBIDDEN_FUNCTIONS
        or low.startswith(FORBIDDEN_FUNCTION_PREFIXES)
        or low.endswith(FORBIDDEN_FUNCTION_SUFFIXES)
    )


def _is_ident(tok: Optional[_Tok]) -> bool:
    return tok is not None and tok.kind in {"WORD", "QIDENT"}


def _match_paren(toks: Sequence[_Tok], j: int) -> int:
    """Return index of the ``)`` matching ``toks[j] == '('``."""
    depth = 0
    for k in range(j, len(toks)):
        if toks[k].value == "(" and toks[k].kind == "OP":
            depth += 1
        elif toks[k].value == ")" and toks[k].kind == "OP":
            depth -= 1
            if depth == 0:
                return k
    raise SqlSandboxError("unbalanced parentheses")


def _collect_cte_names(toks: Sequence[_Tok]) -> FrozenSet[str]:
    names: set = set()
    for idx, tok in enumerate(toks):
        if tok.kind != "WORD" or tok.upper != "WITH":
            continue
        j = idx + 1
        if j < len(toks) and toks[j].kind == "WORD" and toks[j].upper == "RECURSIVE":
            j += 1
        while j < len(toks) and _is_ident(toks[j]):
            names.add(toks[j].value.lower())
            j += 1
            if j < len(toks) and toks[j].value == "(":
                j = _match_paren(toks, j) + 1
            if j >= len(toks) or toks[j].upper != "AS":
                break
            j += 1
            while j < len(toks) and toks[j].kind == "WORD" and toks[j].upper in {"NOT", "MATERIALIZED"}:
                j += 1
            if j >= len(toks) or toks[j].value != "(":
                break
            j = _match_paren(toks, j) + 1
            if j < len(toks) and toks[j].value == ",":
                j += 1
                continue
            break
    return frozenset(names)


def _collect_table_refs(toks: Sequence[_Tok]) -> List[Tuple[str, str]]:
    """Return ``(kind, dotted_name)`` for every relation/table-function referenced after a table ``FROM``/``JOIN``.

    A ``FROM`` counts as a table FROM when a ``SELECT`` already appeared in the same parenthesis frame (or it is
    the frame's first token), so ``EXTRACT(year FROM ts)`` / ``TRIM(' ' FROM s)`` are not mistaken for tables while
    ``ARRAY(SELECT ... FROM t)`` still is.
    """
    refs: List[Tuple[str, str]] = []
    frames: List[Dict[str, Any]] = [{"seen_select": False, "first": 0}]
    n = len(toks)

    def parse_ref_list(j: int) -> None:
        while j < n:
            if toks[j].kind == "WORD" and toks[j].upper == "LATERAL":
                j += 1
                continue
            tok = toks[j]
            if tok.kind == "STRING":
                raise SqlSandboxError("string-literal table references (file scans) are not allowed")
            if tok.value == "(" and tok.kind == "OP":
                j = _match_paren(toks, j) + 1
            elif _is_ident(tok):
                parts = [tok.value.lower()]
                j += 1
                while j + 1 < n and toks[j].value == "." and toks[j].kind == "OP" and _is_ident(toks[j + 1]):
                    parts.append(toks[j + 1].value.lower())
                    j += 2
                if j < n and toks[j].value == "(" and toks[j].kind == "OP":
                    refs.append(("function", ".".join(parts)))
                    j = _match_paren(toks, j) + 1
                else:
                    refs.append(("relation", ".".join(parts)))
            else:
                return
            # optional alias: [AS] name [(col, ...)]
            if j < n and toks[j].kind == "WORD" and toks[j].upper == "AS":
                j += 1
            if j < n and _is_ident(toks[j]) and toks[j].upper not in _CLAUSE_END:
                j += 1
                if j < n and toks[j].value == "(" and toks[j].kind == "OP":
                    j = _match_paren(toks, j) + 1
            if j < n and toks[j].value == "," and toks[j].kind == "OP":
                j += 1
                continue
            return

    for idx, tok in enumerate(toks):
        if tok.kind == "OP" and tok.value == "(":
            frames.append({"seen_select": False, "first": idx + 1})
            continue
        if tok.kind == "OP" and tok.value == ")":
            if len(frames) > 1:
                frames.pop()
            continue
        if tok.kind != "WORD":
            continue
        up = tok.upper
        if up == "SELECT":
            frames[-1]["seen_select"] = True
        elif up == "FROM" and (frames[-1]["seen_select"] or frames[-1]["first"] == idx):
            parse_ref_list(idx + 1)
        elif up == "JOIN":
            parse_ref_list(idx + 1)
    return refs


def validate_readonly_sql(
    sql: str,
    *,
    allowed_views: Optional[Iterable[str]] = None,
    max_sql_chars: int = MAX_SQL_CHARS,
) -> str:
    """Validate ``sql`` as a single read-only ``SELECT``/``WITH`` statement and return it comment-free.

    Raises :class:`SqlSandboxError` on any violation. When ``allowed_views`` is given, every referenced relation
    must be one of those view names (optionally ``main.``-qualified), a CTE declared in the query, or one of
    :data:`SAFE_SYSTEM_RELATIONS`; table functions are limited to :data:`SAFE_TABLE_FUNCTIONS`.
    """
    if not isinstance(sql, str):
        raise SqlSandboxError("SQL must be a string")
    if len(sql) > int(max_sql_chars):
        raise SqlSandboxError(f"SQL exceeds max length of {int(max_sql_chars)} characters")
    toks, comments = _lex(sql)
    if not toks:
        raise SqlSandboxError("empty SQL")

    semis = [k for k, t in enumerate(toks) if t.kind == "OP" and t.value == ";"]
    if semis:
        if semis != [len(toks) - 1]:
            raise SqlSandboxError("multiple statements are not allowed")
        toks = toks[:-1]
        if not toks:
            raise SqlSandboxError("empty SQL")

    first = toks[0]
    if first.kind != "WORD" or first.upper not in {"SELECT", "WITH"}:
        raise SqlSandboxError("query must start with SELECT or WITH")

    for k, tok in enumerate(toks):
        if tok.kind == "WORD" and tok.upper in FORBIDDEN_KEYWORDS:
            raise SqlSandboxError(f"forbidden keyword: {tok.upper}")
        if tok.kind in {"WORD", "QIDENT"}:
            if _is_forbidden_function(tok.value):
                raise SqlSandboxError(f"forbidden function: {tok.value.lower()}")
            nxt = toks[k + 1] if k + 1 < len(toks) else None
            if tok.value.lower() in FORBIDDEN_CALLS and nxt is not None and nxt.value == "(":
                raise SqlSandboxError(f"forbidden function: {tok.value.lower()}")

    depth = 0
    for tok in toks:
        if tok.kind == "OP" and tok.value == "(":
            depth += 1
        elif tok.kind == "OP" and tok.value == ")":
            depth -= 1
            if depth < 0:
                raise SqlSandboxError("unbalanced parentheses")
    if depth != 0:
        raise SqlSandboxError("unbalanced parentheses")

    refs = _collect_table_refs(toks)
    if allowed_views is not None:
        allowed = {str(v).lower() for v in allowed_views}
        ctes = _collect_cte_names(toks)
        for kind, name in refs:
            if kind == "function":
                if name not in SAFE_TABLE_FUNCTIONS:
                    raise SqlSandboxError(f"table function not allowed: {name}")
                continue
            parts = name.split(".")
            if len(parts) == 1 and (parts[0] in allowed or parts[0] in ctes):
                continue
            if len(parts) == 2 and parts[0] == "main" and parts[1] in allowed:
                continue
            if name in SAFE_SYSTEM_RELATIONS:
                continue
            raise SqlSandboxError(f"relation is not a registered catalog view: {name}")

    # Rebuild the statement from significant tokens' source span with comments blanked out.
    chars = list(sql)
    for a, b in comments:
        for p in range(a, b):
            chars[p] = " " if chars[p] not in "\r\n" else chars[p]
    return "".join(chars)[toks[0].start : toks[-1].end].strip()


# ---------------------------------------------------------------------------------------------------------
# Viewer sanitisation
# ---------------------------------------------------------------------------------------------------------

_HEX_SECRET_RE = re.compile(r"(?<![0-9A-Za-z])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_ADDRESS_RE = re.compile(r"(?<![0-9A-Za-z])0x([0-9a-fA-F]{40})(?![0-9a-fA-F])")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s'\"<>|,;)]*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s'\"<>|,;)]+")
_FILE_URI_RE = re.compile(r"file:/{1,3}[^\s'\"<>|,;)]*", re.IGNORECASE)
_POSIX_PATH_RE = re.compile(r"(?<![\w.:/\\])(?:~|\.{1,2})?/(?:[^\s/'\"<>|,;)]+/)+[^\s'\"<>|,;)]*")
_BACKSLASH_FRAGMENT_RE = re.compile(r"[^\s'\"<>|]*\\[^\s'\"<>|]*")
_SECRET_TEXT_RE = re.compile(
    r"(?i)\b(?:bearer\s+[A-Za-z0-9._~+/=-]{16,}|sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})"
)
_SECRET_COLUMN_RE = re.compile(
    r"(?i)(private[_ ]?key|privkey|secret|password|passwd|api[_ ]?key|mnemonic|seed[_ ]?phrase|"
    r"access[_ ]?key|auth[_ ]?token|bearer|credential|session[_ ]?token|signing[_ ]?key|^token$|_token$)"
)
_JSON_SAFE_INT = 2**53


def mask_address(addr_hex40: str) -> str:
    return f"0x{addr_hex40[:4]}…{addr_hex40[-4:]}"


def scrub_text(text: str) -> str:
    """Remove host paths and secrets from free text and mask ``0x`` addresses (viewer-safe)."""
    s = _HEX_SECRET_RE.sub("<redacted-hex>", text)
    s = _ADDRESS_RE.sub(lambda m: mask_address(m.group(1)), s)
    s = _SECRET_TEXT_RE.sub("<redacted>", s)
    s = _FILE_URI_RE.sub("<path>", s)
    s = _UNC_PATH_RE.sub("<path>", s)
    s = _WIN_PATH_RE.sub("<path>", s)
    s = _POSIX_PATH_RE.sub("<path>", s)
    s = _BACKSLASH_FRAGMENT_RE.sub("<path>", s)
    return s


def sanitize_error_message(exc: BaseException | str) -> str:
    raw = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    s = scrub_text(" ".join(str(raw).split()))
    return s if len(s) <= MAX_ERROR_CHARS else s[: MAX_ERROR_CHARS - 1] + "…"


def is_secret_column(name: str) -> bool:
    return bool(_SECRET_COLUMN_RE.search(str(name)))


def sanitize_cell(value: Any, _depth: int = 0) -> Any:
    """Convert one DuckDB output value into a JSON-safe, viewer-clean value."""
    if _depth > 8:
        return "<nested>"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if -_JSON_SAFE_INT <= value <= _JSON_SAFE_INT else str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() else None
    if isinstance(value, (datetime, date, dtime)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<blob {len(bytes(value))} bytes>"
    if isinstance(value, str):
        s = scrub_text(value)
        return s if len(s) <= MAX_CELL_CHARS else s[: MAX_CELL_CHARS - 1] + "…"
    if isinstance(value, Mapping):
        return {
            str(sanitize_cell(str(k), _depth + 1)): ("<redacted>" if is_secret_column(str(k)) else sanitize_cell(v, _depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=repr) if isinstance(value, (set, frozenset)) else value
        return [sanitize_cell(v, _depth + 1) for v in items]
    try:
        f = float(value)  # numpy scalars and friends
    except (TypeError, ValueError, OverflowError):
        return sanitize_cell(str(value), _depth + 1)
    return f if math.isfinite(f) else None


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical(obj)).hexdigest()


def result_digest(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    return _sha256({"columns": list(columns), "rows": [list(r) for r in rows]})


# ---------------------------------------------------------------------------------------------------------
# Component 2 -- hardened read-only DuckDB executor
# ---------------------------------------------------------------------------------------------------------


class SqlQueryResult(TypedDict):
    schema: str
    status: str
    preset_id: Optional[str]
    columns: List[str]
    column_types: List[str]
    rows: List[List[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: int
    result_sha256: str
    warnings: List[str]
    paper_shadow_only: bool


def _make_result(
    preset_id: Optional[str],
    columns: List[str],
    column_types: List[str],
    rows: List[List[Any]],
    truncated: bool,
    elapsed_ms: int,
    warnings: List[str],
) -> SqlQueryResult:
    return SqlQueryResult(
        schema=SCHEMA,
        status="OK",
        preset_id=preset_id,
        columns=columns,
        column_types=column_types,
        rows=rows,
        row_count=len(rows),
        truncated=bool(truncated),
        elapsed_ms=int(elapsed_ms),
        result_sha256=result_digest(columns, rows),
        warnings=sorted(set(warnings)),
        paper_shadow_only=True,
    )


def _import_duckdb():
    try:
        import duckdb  # noqa: PLC0415 -- lazy by design (not in the Linux CI lock file)
    except ImportError as exc:  # pragma: no cover - exercised only where duckdb is absent
        raise SqlSandboxError("duckdb is not installed; SQL execution unavailable") from exc
    return duckdb


def _glob_base_dir(pattern: str) -> Optional[str]:
    cut = len(pattern)
    for ch in "*?[{":
        p = pattern.find(ch)
        if p >= 0:
            cut = min(cut, p)
    prefix = pattern[:cut].replace("\\", "/")
    if "/" not in prefix:
        return None
    base = prefix[: prefix.rfind("/") + 1]
    return base if len(base.strip("/")) > 0 else None


def _open_sandbox(db_path: Path, *, threads: int, memory_limit: str):
    """Open the catalog read-only and lock it down; return ``(con, registered_views, warnings)``."""
    duckdb = _import_duckdb()
    db_file = Path(db_path)
    if not db_file.is_file():
        raise SqlSandboxError("catalog database missing")
    if not re.fullmatch(r"\d{1,6}(?:\.\d+)?\s?(?:[KMG]i?B)", str(memory_limit)):
        raise SqlSandboxError("invalid memory_limit")
    threads = max(1, min(int(threads), 8))
    config = {
        "threads": threads,
        "memory_limit": str(memory_limit),
        "autoload_known_extensions": False,
        "autoinstall_known_extensions": False,
    }
    try:
        con = duckdb.connect(str(db_file), read_only=True, config=config)
    except Exception as exc:
        raise SqlSandboxError(f"cannot open catalog read-only: {sanitize_error_message(exc)}") from None
    warnings: List[str] = []
    try:
        dirs: List[str] = []
        try:
            for (pattern,) in con.execute("SELECT glob_pattern FROM main._catalog_datasets").fetchall():
                base = _glob_base_dir(str(pattern or ""))
                if base and base not in dirs:
                    dirs.append(base)
        except Exception:
            warnings.append("catalog_dataset_registry_missing")
        if dirs:
            con.execute("SET allowed_directories = " + "[" + ", ".join("'" + d.replace("'", "''") + "'" for d in dirs) + "]")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
        views = sorted(
            str(r[0]).lower()
            for r in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_type = 'VIEW' AND table_schema = 'main'"
            ).fetchall()
            if _VIEW_IDENT_RE.fullmatch(str(r[0]).lower())
        )
    except Exception as exc:
        con.close()
        raise SqlSandboxError(f"cannot harden sandbox connection: {sanitize_error_message(exc)}") from None
    return con, views, warnings


def registered_views(db_path: Path) -> List[str]:
    """Return the sorted registered view names in the catalog (empty if the DB is missing)."""
    if not Path(db_path).is_file():
        return []
    con, views, _ = _open_sandbox(Path(db_path), threads=1, memory_limit=DEFAULT_MEMORY_LIMIT)
    con.close()
    return views


def execute_readonly_query(
    db_path: Path,
    sql: str,
    *,
    max_rows: int = DEFAULT_MAX_ROWS,
    allowed_views: Optional[Iterable[str]] = None,
    enforce_view_allowlist: bool = True,
    preset_id: Optional[str] = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    threads: int = DEFAULT_THREADS,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
) -> SqlQueryResult:
    """Validate and run ``sql`` inside the hardened read-only sandbox, returning a viewer-safe result."""
    warnings: List[str] = []
    try:
        req_rows = int(max_rows)
    except (TypeError, ValueError):
        raise SqlSandboxError("max_rows must be an integer") from None
    cap = max(1, min(req_rows, MAX_ROWS_CAP))
    if cap != req_rows:
        warnings.append(f"max_rows_clamped_to_{cap}")

    explicit_allow = None if allowed_views is None else sorted({str(v).lower() for v in allowed_views})
    # Lexical firewall first: blocked SQL never reaches (or even opens) the database.
    clean = validate_readonly_sql(sql, allowed_views=explicit_allow)

    con, views, open_warn = _open_sandbox(Path(db_path), threads=threads, memory_limit=memory_limit)
    warnings.extend(open_warn)
    timer: Optional[threading.Timer] = None
    timed_out = threading.Event()
    try:
        if enforce_view_allowlist:
            allow = views if explicit_allow is None else sorted(set(explicit_allow) & set(views))
            clean = validate_readonly_sql(clean, allowed_views=allow)
        wrapped = f"SELECT * FROM (\n{clean}\n) AS _apex_q LIMIT {cap + 1}"

        def _interrupt() -> None:
            timed_out.set()
            try:
                con.interrupt()
            except Exception:
                pass

        timer = threading.Timer(max(0.1, float(timeout_s)), _interrupt)
        timer.daemon = True
        t0 = time.perf_counter()
        timer.start()
        try:
            cur = con.execute(wrapped)
            desc = cur.description or []
            raw_rows = cur.fetchmany(cap + 1)
        except Exception as exc:
            if timed_out.is_set():
                raise SqlSandboxError(f"query timed out after {float(timeout_s):g}s") from None
            raise SqlSandboxError(f"query failed: {sanitize_error_message(exc)}") from None
        finally:
            timer.cancel()
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000.0))
    finally:
        if timer is not None:
            timer.cancel()
        con.close()

    columns = [str(sanitize_cell(str(d[0]))) for d in desc]
    column_types = [str(sanitize_cell(str(d[1]))) if len(d) > 1 else "" for d in desc]
    secret_idx = {k for k, name in enumerate(columns) if is_secret_column(name)}
    for k in sorted(secret_idx):
        warnings.append(f"secret_column_redacted:{columns[k]}")
    truncated = len(raw_rows) > cap
    if truncated:
        warnings.append("truncated_at_max_rows")
    rows = [
        ["<redacted>" if k in secret_idx else sanitize_cell(v) for k, v in enumerate(r)]
        for r in raw_rows[:cap]
    ]
    return _make_result(preset_id, columns, column_types, rows, truncated, elapsed_ms, warnings)


# ---------------------------------------------------------------------------------------------------------
# Component 3 -- curated institutional presets + snapshot
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CuratedQuery:
    id: str
    title: str
    description: str
    kind: str  # "sql" | "manifest"
    sql_template: str = ""
    view_keywords: Tuple[str, ...] = ()
    bql_analogue: str = ""

    @property
    def needs_view(self) -> bool:
        return "{view}" in self.sql_template


_PRESETS: Tuple[CuratedQuery, ...] = (
    CuratedQuery(
        id="lake_catalog_views",
        title="Lake catalog views",
        description="Registered zero-copy views (schema + name only; never view SQL or file paths).",
        kind="sql",
        sql_template=(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_type = 'VIEW' ORDER BY table_schema, table_name"
        ),
        bql_analogue="BQL universe listing / QC Research data library",
    ),
    CuratedQuery(
        id="dataset_inventory_top",
        title="Largest datasets",
        description="Largest catalog datasets by bytes from the manifest (pure Python; no DuckDB needed).",
        kind="manifest",
        bql_analogue="Bloomberg data-license inventory",
    ),
    CuratedQuery(
        id="funding_rates_preview",
        title="Funding rates preview",
        description="First 50 rows of a registered funding-rate view.",
        kind="sql",
        sql_template="SELECT * FROM {view} LIMIT 50",
        view_keywords=("funding",),
        bql_analogue="BQL get(funding_rate) for(perps)",
    ),
    CuratedQuery(
        id="hip3_markets_preview",
        title="HIP-3 markets preview",
        description="First 50 rows of a registered HIP-3 / xyz builder-deployed market view.",
        kind="sql",
        sql_template="SELECT * FROM {view} LIMIT 50",
        view_keywords=("hip3", "xyz"),
        bql_analogue="BQL get(px_last) for(members('HIP3'))",
    ),
    CuratedQuery(
        id="schema_columns_inspect",
        title="Schema column inspector",
        description="Column names and types of every registered relation in the main schema.",
        kind="sql",
        sql_template=(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'main' ORDER BY table_name, ordinal_position LIMIT 200"
        ),
        bql_analogue="BQL field search (FLDS)",
    ),
    CuratedQuery(
        id="row_count_audit",
        title="Row count audit",
        description="Exact row count of one allowlisted view.",
        kind="sql",
        sql_template="SELECT '{view}' AS view_name, COUNT(*) AS row_count FROM {view}",
        bql_analogue="QC Research history() coverage check",
    ),
)

CURATED_QUERIES: Mapping[str, CuratedQuery] = MappingProxyType({p.id: p for p in _PRESETS})


def _get_sql_preset(preset_id: str) -> CuratedQuery:
    preset = CURATED_QUERIES.get(preset_id)
    if preset is None:
        raise SqlSandboxError(f"unknown preset: {preset_id!r}")
    if preset.kind != "sql":
        raise SqlSandboxError(f"preset {preset_id!r} is not a SQL preset")
    return preset


def choose_preset_view(preset_id: str, views: Iterable[str], *, view: Optional[str] = None) -> Optional[str]:
    """Pick the registered view a ``{view}`` preset runs against (``None`` if the preset needs no view or none fits)."""
    preset = _get_sql_preset(preset_id)
    if not preset.needs_view:
        return None
    reg = sorted({str(v).lower() for v in views if _VIEW_IDENT_RE.fullmatch(str(v).lower())})
    if view is not None:
        chosen = str(view).lower()
        if not _VIEW_IDENT_RE.fullmatch(chosen) or chosen not in reg:
            raise SqlSandboxError("view is not a registered catalog view")
        return chosen
    matches = [v for v in reg if any(kw in v for kw in preset.view_keywords)] if preset.view_keywords else reg
    return matches[0] if matches else None


def resolve_preset_sql(preset_id: str, views: Iterable[str], *, view: Optional[str] = None) -> Optional[str]:
    """Render a curated SQL preset against registered ``views``; ``None`` when no suitable view exists."""
    preset = _get_sql_preset(preset_id)
    if not preset.needs_view:
        return preset.sql_template
    chosen = choose_preset_view(preset_id, views, view=view)
    return None if chosen is None else preset.sql_template.replace("{view}", chosen)


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def sanitize_manifest(raw: Any) -> Optional[dict]:
    """Reduce an untrusted catalog manifest to path-free, validated dataset facts."""
    if not isinstance(raw, dict) or not isinstance(raw.get("datasets"), list):
        return None
    datasets: List[dict] = []
    for d in raw["datasets"]:
        if not isinstance(d, dict):
            continue
        name = str(d.get("name", "")).lower()
        fc, tb = _int_or_none(d.get("file_count")), _int_or_none(d.get("total_bytes"))
        if not _VIEW_IDENT_RE.fullmatch(name) or fc is None or tb is None:
            continue
        fmt = str(d.get("fmt", ""))
        datasets.append(
            {
                "name": name,
                "fmt": fmt if fmt in {"parquet", "csv_gz"} else "other",
                "file_count": fc,
                "total_bytes": tb,
                "hive_partitioning": bool(d.get("hive_partitioning", False)),
            }
        )
    datasets.sort(key=lambda d: d["name"])
    created = raw.get("views_created")
    views_created = (
        sorted({str(v).lower() for v in created if _VIEW_IDENT_RE.fullmatch(str(v).lower())})
        if isinstance(created, list)
        else None
    )
    return {
        "dataset_count": len(datasets),
        "total_files": sum(d["file_count"] for d in datasets),
        "total_bytes": sum(d["total_bytes"] for d in datasets),
        "datasets": datasets,
        "views_created": views_created,
    }


def load_manifest(manifest_path: Optional[Path]) -> Tuple[str, Optional[dict]]:
    """Return ``(status, sanitized_manifest)`` where status is ``OK`` / ``MISSING`` / ``INVALID``."""
    if manifest_path is None:
        return "MISSING", None
    mp = Path(manifest_path)
    if not mp.is_file():
        return "MISSING", None
    try:
        if mp.stat().st_size > MAX_MANIFEST_BYTES:
            return "INVALID", None
        raw = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "INVALID", None
    clean = sanitize_manifest(raw)
    return ("OK", clean) if clean is not None else ("INVALID", None)


def dataset_inventory_top(manifest: Optional[dict], *, top_n: int = TOP_DATASETS) -> SqlQueryResult:
    """``dataset_inventory_top`` preset: largest datasets by bytes from a sanitized manifest."""
    t0 = time.perf_counter()
    datasets = list((manifest or {}).get("datasets") or [])
    datasets.sort(key=lambda d: (-int(d["total_bytes"]), d["name"]))
    n = max(1, min(int(top_n), MAX_ROWS_CAP))
    columns = ["name", "fmt", "file_count", "total_bytes", "total_mib", "hive_partitioning"]
    rows = [
        [d["name"], d["fmt"], d["file_count"], d["total_bytes"], round(d["total_bytes"] / (1024 * 1024), 3), d["hive_partitioning"]]
        for d in datasets[:n]
    ]
    warnings = [] if manifest is not None else ["manifest_missing"]
    if len(datasets) > n:
        warnings.append("truncated_at_max_rows")
    elapsed = int(round((time.perf_counter() - t0) * 1000.0))
    return _make_result(
        "dataset_inventory_top",
        columns,
        ["VARCHAR", "VARCHAR", "BIGINT", "BIGINT", "DOUBLE", "BOOLEAN"],
        rows,
        len(datasets) > n,
        elapsed,
        warnings,
    )


def run_preset(
    preset_id: str,
    *,
    db_path: Optional[Path] = None,
    manifest: Optional[dict] = None,
    view: Optional[str] = None,
    max_rows: int = 50,
) -> SqlQueryResult:
    """Run one curated preset (SQL presets need ``db_path``; the manifest preset needs ``manifest``)."""
    preset = CURATED_QUERIES.get(preset_id)
    if preset is None:
        raise SqlSandboxError(f"unknown preset: {preset_id!r}")
    if preset.kind == "manifest":
        return dataset_inventory_top(manifest, top_n=max_rows)
    if db_path is None:
        raise SqlSandboxError("catalog database missing")
    views = registered_views(Path(db_path))
    sql = resolve_preset_sql(preset_id, views, view=view)
    if sql is None:
        raise SqlSandboxError(f"no registered view matches preset {preset_id!r}")
    return execute_readonly_query(Path(db_path), sql, max_rows=max_rows, allowed_views=views, preset_id=preset_id)


def sandbox_policy() -> dict:
    return {
        "read_only": True,
        "single_statement": True,
        "first_keyword": ["SELECT", "WITH"],
        "max_sql_chars": MAX_SQL_CHARS,
        "max_rows_cap": MAX_ROWS_CAP,
        "timeout_s": DEFAULT_TIMEOUT_S,
        "threads": DEFAULT_THREADS,
        "memory_limit": DEFAULT_MEMORY_LIMIT,
        "external_access": "disabled; file reads limited to catalog dataset directories; configuration locked",
        "extensions": "autoload and autoinstall disabled",
        "view_allowlist": "registered catalog views + CTE names + " + ", ".join(sorted(SAFE_SYSTEM_RELATIONS)),
        "forbidden_keywords": sorted(FORBIDDEN_KEYWORDS),
        "forbidden_functions": sorted(FORBIDDEN_FUNCTIONS | FORBIDDEN_CALLS),
        "forbidden_function_prefixes": list(FORBIDDEN_FUNCTION_PREFIXES),
        "forbidden_function_suffixes": list(FORBIDDEN_FUNCTION_SUFFIXES),
        "output_sanitization": [
            "non-finite numbers -> null",
            "Decimal -> exact string",
            "timestamps/dates -> ISO-8601",
            "0x addresses masked",
            "32-byte hex secrets redacted",
            "host filesystem paths scrubbed",
            "secret-named columns redacted",
        ],
    }


def _deep_scrub(obj: Any) -> Any:
    if isinstance(obj, str):
        return scrub_text(obj)
    if isinstance(obj, list):
        return [_deep_scrub(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _deep_scrub(v) for k, v in obj.items()}
    return obj


def _strip_volatile(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items() if k not in {"elapsed_ms", "snapshot_sha256"}}
    if isinstance(obj, list):
        return [_strip_volatile(v) for v in obj]
    return obj


def build_workbench_snapshot(db_path: Optional[Path], manifest_path: Optional[Path], now_ms: int) -> dict:
    """Build the canonical viewer-safe ``apex.sql_workbench.v1`` summary (no host filesystem paths)."""
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise SqlSandboxError("now_ms must be a non-negative integer")
    manifest_status, manifest = load_manifest(manifest_path)
    warnings: List[str] = []

    db_status = "MISSING"
    db_error: Optional[str] = None
    views: List[str] = []
    sample: Optional[SqlQueryResult] = None
    if db_path is not None and Path(db_path).is_file():
        try:
            views = registered_views(Path(db_path))
            db_status = "OK"
        except SqlSandboxError as exc:
            msg = str(exc)
            db_status = "DUCKDB_UNAVAILABLE" if "not installed" in msg else "ERROR"
            db_error = sanitize_error_message(msg)
    if db_status == "OK":
        try:
            sample = run_preset("lake_catalog_views", db_path=Path(db_path), max_rows=50)
        except SqlSandboxError as exc:
            warnings.append("sample_query_failed: " + sanitize_error_message(str(exc)))

    if db_status == "OK":
        view_count, view_source = len(views), "duckdb"
    elif manifest is not None and manifest.get("views_created") is not None:
        view_count, view_source = len(manifest["views_created"]), "manifest"
    elif manifest is not None:
        view_count, view_source = int(manifest["dataset_count"]), "manifest"
    else:
        view_count, view_source = 0, "none"

    presets: List[dict] = []
    for p in _PRESETS:
        if p.kind == "manifest":
            available, resolved = manifest is not None, None
        elif db_status != "OK":
            available, resolved = False, None
        else:
            resolved = choose_preset_view(p.id, views)
            available = (not p.needs_view) or resolved is not None
        presets.append(
            {
                "id": p.id,
                "title": p.title,
                "description": p.description,
                "kind": p.kind,
                "bql_analogue": p.bql_analogue,
                "sql_template": p.sql_template,
                "available": bool(available),
                "resolved_view": resolved,
            }
        )

    top = dataset_inventory_top(manifest) if manifest is not None else None
    snapshot: Dict[str, Any] = {
        "schema": SCHEMA,
        "generated_ms": now_ms,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "db_status": db_status,
        "db_error": db_error,
        "manifest_status": manifest_status,
        "registered_view_count": view_count,
        "registered_view_source": view_source,
        "registered_views": views[:MAX_ROWS_CAP],
        "dataset_count": int(manifest["dataset_count"]) if manifest else 0,
        "total_files": int(manifest["total_files"]) if manifest else 0,
        "total_bytes": int(manifest["total_bytes"]) if manifest else 0,
        "top_datasets": [dict(zip(top["columns"], row)) for row in top["rows"]] if top else [],
        "presets": presets,
        "sample_query_result": sample,
        "sandbox_policy": sandbox_policy(),
        "warnings": sorted(set(warnings)),
    }
    snapshot = _deep_scrub(snapshot)
    snapshot["snapshot_sha256"] = _sha256(_strip_volatile(snapshot))
    return snapshot


def write_json_atomic(path: Path, payload: Any) -> None:
    """Write JSON via temp file + fsync + ``os.replace`` in the destination directory."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix="." + dest.name + ".", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Build the zero-trust read-only DuckDB SQL research workbench snapshot.")
    ap.add_argument("--db", default="state/catalog.duckdb", help="DuckDB catalog (opened read-only)")
    ap.add_argument("--manifest", default="state/catalog_manifest.json", help="Catalog manifest JSON")
    ap.add_argument("--out", default="state/sql_workbench.json", help="Snapshot output path (atomic write)")
    ap.add_argument("--now-ms", type=int, default=None, help="Snapshot timestamp in UTC epoch ms (default: now)")
    args = ap.parse_args(argv)
    now_ms = args.now_ms if args.now_ms is not None else int(time.time() * 1000)
    snap = build_workbench_snapshot(
        Path(args.db) if args.db else None,
        Path(args.manifest) if args.manifest else None,
        now_ms,
    )
    write_json_atomic(Path(args.out), snap)
    print(
        f"sql_workbench {snap['db_status']}: views={snap['registered_view_count']} "
        f"presets={sum(1 for p in snap['presets'] if p['available'])}/{len(snap['presets'])} "
        f"manifest={snap['manifest_status']} sha={snap['snapshot_sha256'][:12]}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
