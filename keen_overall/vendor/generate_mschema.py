#!/usr/bin/env python3
"""Generate the enhanced M-schema format used by the local ReToolSQL study.

The model-visible .txt output intentionally contains only schema semantics,
observed data facts, and SQL-relevant quality notes. Build provenance and
complete audit data are written to the accompanying .profile.json files.
"""
import argparse
import csv
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple


WAREHOUSE = Path("/data1/XiYan-SQL/XiYan-SQLTraining/data/data_warehouse")
TOOLS_DIR = Path("/data1/keensql/data_tools")


class SourceConfig(object):
    def __init__(self, name, sample_candidates, sqlite_root, description_root,
                 fallback_sqlite_root=None, fallback_description_root=None):
        self.name = name
        self.sample_candidates = tuple(sample_candidates)
        self.sqlite_root = sqlite_root
        self.description_root = description_root
        self.fallback_sqlite_root = fallback_sqlite_root
        self.fallback_description_root = fallback_description_root


SOURCE_CONFIGS = {
    "bird_train": SourceConfig(
        name="bird_train",
        sample_candidates=(
            WAREHOUSE / "bird_train/download/train/train.json",
            WAREHOUSE / "bird_train/download/train/bird_train.json",
        ),
        sqlite_root=WAREHOUSE / "bird_train/download/train/databases",
        description_root=WAREHOUSE / "bird_train/download/train/databases",
    ),
    "omni-2k": SourceConfig(
        name="omni-2k",
        sample_candidates=(WAREHOUSE / "omni-2k/omni_train.json",),
        sqlite_root=WAREHOUSE / "omni-2k/databases",
        description_root=WAREHOUSE / "omni-2k/databases",
    ),
    "bird-verified-2.5k": SourceConfig(
        name="bird-verified-2.5k",
        sample_candidates=(WAREHOUSE / "bird-verified-2.5k/bird-verified.json",),
        sqlite_root=WAREHOUSE / "bird-verified-2.5k",
        description_root=WAREHOUSE / "bird-verified-2.5k",
        fallback_sqlite_root=WAREHOUSE / "bird_train/download/train/databases",
        fallback_description_root=WAREHOUSE / "bird_train/download/train/databases",
    ),
    "spider1": SourceConfig(
        name="spider1",
        sample_candidates=(
            WAREHOUSE / "spider1/spider_data/spider_train_moderate_challenging.json",
        ),
        sqlite_root=WAREHOUSE / "spider1/spider_data/databases",
        description_root=WAREHOUSE / "spider1/spider_data/databases",
    ),
}


TYPE_TEXT = {"TEXT", "CHAR", "VARCHAR", "CLOB", "NCHAR", "NVARCHAR", "VARCHAR2"}
TYPE_INTEGER = {
    "INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "MEDIUMINT", "INT2", "INT4", "INT8", "YEAR"
}
TYPE_REAL = {"REAL", "FLOAT", "DOUBLE", "DOUBLE PRECISION", "FLOAT4", "FLOAT8"}
TYPE_NUMERIC = {"NUMERIC", "DECIMAL", "NUMBER", "MONEY"}
TYPE_DATETIME = {"DATE", "DATETIME", "TIMESTAMP", "TIME"}
TYPE_BOOLEAN = {"BOOL", "BOOLEAN", "BIT"}
TYPE_BLOB = {"BLOB", "BINARY", "VARBINARY", "BYTEA", "IMAGE"}

FORBIDDEN_MODEL_TOKENS = (
    "Schema-Version",
    "Description-Source",
    "Profile-Source",
    "SQLite-SHA256",
    "| source=",
    "source=bird_csv",
    "source=database_values",
    "source=sqlite_declared_fk",
    "sample_exhaustive",
    "derivation=",
)

# Model-visible literals are capped so one stored image (``0x…`` hex text), XML
# document, or long natural-language cell cannot dominate the prompt. 256 keeps
# 99.85% of the observed non-binary literals intact (p99.9 is 257) and bounds
# worst-case Examples well below the prompt line budget. The full value remains
# in the companion ``.profile.json`` for auditing.
MAX_VALUE_CHARS = 256

# ``Domain``/``Top`` describe an enumerated set a query can filter on. A
# low-cardinality column whose values run to hundreds of characters is free
# text, not a category, so it lists Examples instead of pretending to be a
# domain. 120 admits real labels (party names, organization names, country
# names) while excluding prose and documents.
MAX_CATEGORICAL_CHARS = 120

# A hex payload is not a literal a SQL query should compare against. Image and
# document columns are rendered as one descriptor instead of repeated hex
# samples, which is both shorter and more informative than the header bytes.
HEX_PAYLOAD = re.compile(r"^0x[0-9A-Fa-f]{64,}$")
PAYLOAD_MAGIC = (
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"PNG\r\n\x1a\n", "image/png"),  # dumps that dropped the 0x89 lead byte
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"BM", "image/bmp"),
    (b"\xd0\xcf\x11\xe0", "application/x-ole-storage"),
    (b"%PDF-", "application/pdf"),
    (b"PK\x03\x04", "application/zip"),
)


class GenerationError(RuntimeError):
    pass


def qident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def compact_text(value: Any) -> str:
    text = "" if value is None else str(value)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def flatten_line_breaks(text: str) -> str:
    """Keep a literal on one physical line without collapsing inner spacing.

    A newline inside an ``[Observed]`` literal makes the M-Schema line-oriented
    format ambiguous: the prompt builder re-joins continuation lines and can
    swallow the table's closing ``]``. Only line breaks are replaced, so runs of
    spaces inside a value survive.
    """

    return re.sub(r"[\r\n\t]+", " ", text)


def json_scalar(value: Any) -> Any:
    if isinstance(value, bytes):
        return f"0x{value[:16].hex().upper()}" + ("..." if len(value) > 16 else "")
    return value


def abbreviate_value(text: str, limit: int = MAX_VALUE_CHARS) -> str:
    """Cap one model-visible literal and say how much was dropped.

    Line breaks are always flattened: an abbreviated literal must not span
    physical lines or the line-oriented format becomes ambiguous.
    """

    flat = flatten_line_breaks(text)
    if len(flat) <= limit:
        return flat
    keep = _marker_keep(flat, limit)
    return flat[:keep] + _omitted_marker(flat, keep)


def _omitted_marker(text: str, keep: int) -> str:
    return f"…[+{len(text) - keep:,} chars]"


def _marker_keep(text: str, limit: int) -> int:
    keep = max(1, limit - 20)
    for _ in range(4):  # the marker width depends on the omitted digit count
        marker = _omitted_marker(text, keep)
        next_keep = max(1, limit - len(marker))
        if next_keep == keep:
            break
        keep = next_keep
    return keep


def literal_body(value: str, limit: int = MAX_VALUE_CHARS) -> str:
    """Return the escaped body of an M-Schema string literal, at most ``limit``.

    Line breaks are flattened first (see :func:`flatten_line_breaks`). Escaping a
    quote adds a backslash, so the cap is applied to the escaped text: otherwise
    a 256-character value full of apostrophes would render longer than the cap
    and trip the validator. A trailing backslash is never kept, because it would
    escape the closing quote.
    """

    value = flatten_line_breaks(value)
    escaped = value.replace("'", "\\'")
    if len(escaped) <= limit:
        return escaped
    # Longest prefix whose escaped body plus the omitted-count marker fits.
    low, high, keep = 0, len(value), 0
    while low <= high:
        middle = (low + high) // 2
        if middle + value[:middle].count("'") + len(_omitted_marker(value, middle)) <= limit:
            keep, low = middle, middle + 1
        else:
            high = middle - 1
    body = value[:keep]
    while body.endswith("\\"):  # never leave an escape dangling
        body = body[:-1]
    return body.replace("'", "\\'") + _omitted_marker(value, len(body))


def payload_mime(value: str) -> Optional[str]:
    """Return the MIME type of a hex-encoded payload, or ``None`` for text."""

    if not HEX_PAYLOAD.match(value):
        return None
    try:
        raw = bytes.fromhex(value[2:])
    except ValueError:
        return None
    for offset in range(0, 4):  # some dumps carry a stray leading byte
        head = raw[offset:]
        for magic, mime in PAYLOAD_MAGIC:
            if head.startswith(magic):
                return mime
    return "binary/hex"


def is_payload_column(column: dict[str, Any], stats: dict[str, Any]) -> bool:
    examples = [v for v in (stats.get("examples") or []) if isinstance(v, str)]
    if not examples:
        return False
    return all(payload_mime(value) for value in examples)


def is_categorical(stats: dict[str, Any], top_threshold: int) -> bool:
    if not (0 < int(stats.get("distinct_count", 0)) <= top_threshold):
        return False
    values = [v for v in (stats.get("examples") or []) if isinstance(v, str)]
    return all(len(v) <= MAX_CATEGORICAL_CHARS for v in values)


def display_scalar(value: Any) -> str:
    value = json_scalar(value)
    if value is None:
        return "NULL"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:.6g}"
    if isinstance(value, str):
        return "'" + literal_body(value) + "'"
    return str(value)


def json_safe(value: Any) -> Any:
    if isinstance(value, bytes):
        return f"0x{value[:32].hex().upper()}" + ("..." if len(value) > 32 else "")
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def raw_base_type(declared_type: str | None) -> str:
    value = (declared_type or "").strip()
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"\(.*?\)", "", value)
    value = re.sub(r"\s+(UNSIGNED|SIGNED)$", "", value, flags=re.I).strip()
    return value.upper()


def normalized_type(declared_type: str | None) -> str:
    base = raw_base_type(declared_type)
    if not base:
        return "Unspecified"
    if base in TYPE_BLOB or "BLOB" in base:
        return "Blob"
    if base in TYPE_BOOLEAN:
        return "Boolean"
    if base in TYPE_DATETIME or "DATE" in base or "TIME" in base:
        return "Date/Time"
    if base in TYPE_INTEGER or "INT" in base:
        return "Integer"
    if base in TYPE_REAL or "REAL" in base or "FLOA" in base or "DOUB" in base:
        return "Real"
    if base in TYPE_NUMERIC or "DEC" in base or "NUM" in base or "NUMBER" in base:
        return "Numeric"
    if base in TYPE_TEXT or "CHAR" in base or "TEXT" in base or "CLOB" in base:
        return "Text"
    return "Other"


def is_numeric(declared_type: str | None) -> bool:
    return normalized_type(declared_type) in {"Integer", "Real", "Numeric"}


def is_text(declared_type: str | None) -> bool:
    return normalized_type(declared_type) == "Text"


def is_time_like(name: str, declared_type: str | None, examples: list[Any]) -> bool:
    lower = name.lower()
    if any(token in lower for token in ("time", "date", "year")):
        return True
    if normalized_type(declared_type) == "Date/Time":
        return True
    strings = [str(x) for x in examples if x is not None]
    return bool(strings and any(re.match(r"^\d{4}[/\-]\d{1,2}[/\-]\d{1,2}", x) for x in strings))


def is_identifier(name: str, pk: bool, fk: bool) -> bool:
    if pk or fk:
        return True
    lower = name.lower()
    return bool(re.search(r"(^|_)(id|code|key|number|num|seq|guid|uuid)($|_)", lower))


def source_sample_path(config: SourceConfig) -> Path:
    for path in config.sample_candidates:
        if path.is_file():
            return path
    raise GenerationError(f"No training sample JSON found for {config.name}: {config.sample_candidates}")


def load_db_ids(config: SourceConfig) -> tuple[Path, list[str]]:
    sample_path = source_sample_path(config)
    data = json.loads(sample_path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise GenerationError(f"Training sample must be a JSON list: {sample_path}")
    ids = sorted({str(row["db_id"]) for row in data if isinstance(row, dict) and row.get("db_id")})
    if not ids:
        raise GenerationError(f"No db_id found in {sample_path}")
    return sample_path, ids


def resolve_sqlite(config: SourceConfig, db_id: str) -> tuple[Path, str]:
    candidates: list[tuple[Path, str]] = []
    primary = config.sqlite_root / db_id / f"{db_id}.sqlite"
    if primary.is_file():
        candidates.append((primary, "primary"))
    if config.fallback_sqlite_root is not None:
        fallback = config.fallback_sqlite_root / db_id / f"{db_id}.sqlite"
        if fallback.is_file():
            candidates.append((fallback, "fallback"))
    if not candidates:
        raise GenerationError(f"SQLite database not found for {config.name}/{db_id}")
    return candidates[0]


def resolve_description_dir(config: SourceConfig, db_id: str, sqlite_source: str) -> Path | None:
    roots: list[Path] = []
    if sqlite_source == "fallback" and config.fallback_description_root is not None:
        roots.append(config.fallback_description_root)
    if config.description_root is not None:
        roots.append(config.description_root)
    for root in roots:
        candidate = root / db_id / "database_description"
        if candidate.is_dir():
            return candidate
    return None


def load_bird_csv_descriptions(directory: Path | None) -> dict[tuple[str, str], dict[str, Any]]:
    result: dict[tuple[str, str], dict[str, Any]] = {}
    if directory is None:
        return result
    for path in sorted(directory.glob("*.csv")):
        rows: list[dict[str, str]] = []
        for encoding in ("utf-8-sig", "cp1252", "latin1"):
            try:
                with path.open(newline="", encoding=encoding) as handle:
                    rows = list(csv.DictReader(handle))
                break
            except UnicodeDecodeError:
                continue
        for row in rows:
            column = compact_text(row.get("original_column_name"))
            if not column:
                continue
            result[(path.stem.lower(), column.lower())] = {
                "description": compact_text(row.get("column_description")),
                "value_description": compact_text(row.get("value_description")),
                "friendly_name": compact_text(row.get("column_name")),
                "format": compact_text(row.get("data_format")),
            }
    return result


def load_omni_descriptions(db_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    path = db_dir / "full_schema.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for table, columns in data.items():
        if not isinstance(columns, dict):
            continue
        for column, meta in columns.items():
            if isinstance(meta, dict):
                result[(str(table).lower(), str(column).lower())] = {
                    "description": compact_text(meta.get("column_description")),
                    "value_description": "",
                    "friendly_name": "",
                    "format": compact_text(meta.get("column_type")),
                }
    return result


def parse_schema_comments(db_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Best-effort inline comment parser; it never treats INSERT/task text as descriptions."""
    path = db_dir / "schema.sql"
    if not path.is_file():
        candidates = sorted(db_dir.glob("schemas/*.sql"))
        path = candidates[0] if candidates else path
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    result: dict[tuple[str, str], dict[str, Any]] = {}
    table_match = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"']?([^`\"'\s(]+)[`\"']?\s*\((.*?)\)", re.I | re.S)
    for match in table_match.finditer(text):
        table = match.group(1)
        body = match.group(2)
        for part in re.split(r",(?=(?:[^'\"]|'[^']*'|\"[^\"]*\")*$)", body):
            item = part.strip()
            if not item or re.match(r"^(PRIMARY|FOREIGN|UNIQUE|CONSTRAINT|CHECK|KEY|INDEX)\b", item, re.I):
                continue
            column_match = re.match(r"[`\"']?([^`\"'\s]+)[`\"']?\s+([A-Za-z][A-Za-z0-9_() ,]*)", item)
            if not column_match:
                continue
            column = column_match.group(1)
            comment_match = re.search(r"/\*\s*(.*?)\s*\*/|--\s*(.*)$", item, re.S)
            comment = compact_text((comment_match.group(1) or comment_match.group(2)) if comment_match else "")
            result[(table.lower(), column.lower())] = {
                "description": comment,
                "value_description": "",
                "friendly_name": "",
                "format": column_match.group(2).strip(),
            }
    return result


def merge_descriptions(*maps: dict[tuple[str, str], dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for mapping in maps:
        for key, value in mapping.items():
            existing = result.setdefault(key, {})
            for field, item in value.items():
                if item and not existing.get(field):
                    existing[field] = item
    return result


def open_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    # Large per-column aggregations create temporary B-trees. The default
    # temp_store=FILE writes them to the root filesystem, which is nearly full
    # and made multi-GB databases take hours; memory is far faster here.
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.execute("PRAGMA cache_size=-1000000")
    return connection


def table_names(connection: sqlite3.Connection) -> list[str]:
    return [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def table_columns(connection: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    rows = connection.execute(f"PRAGMA table_xinfo({qident(table)})").fetchall()
    result = []
    for row in rows:
        hidden = int(row[6]) if len(row) > 6 and row[6] is not None else 0
        if hidden not in (0,):
            continue
        result.append(
            {
                "cid": int(row[0]),
                "name": str(row[1]),
                "type": str(row[2] or ""),
                "notnull": bool(row[3]),
                "default": row[4],
                "pk": int(row[5] or 0),
            }
        )
    return result


def foreign_key_groups(connection: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    rows = connection.execute(f"PRAGMA foreign_key_list({qident(table)})").fetchall()
    groups: OrderedDict[int, dict[str, Any]] = OrderedDict()
    for row in rows:
        fk_id, seq, parent, child_col, parent_col, on_update, on_delete, match = row[:8]
        group = groups.setdefault(
            int(fk_id),
            {
                "id": int(fk_id),
                "parent_table": str(parent),
                "child_columns": [],
                "parent_columns": [],
                "on_update": str(on_update),
                "on_delete": str(on_delete),
                "match": str(match),
            },
        )
        group["child_columns"].append((int(seq), str(child_col) if child_col is not None else None))
        group["parent_columns"].append((int(seq), str(parent_col) if parent_col is not None else None))
    result = []
    for group in groups.values():
        group["child_columns"] = [value for _, value in sorted(group["child_columns"])]
        group["parent_columns"] = [value for _, value in sorted(group["parent_columns"])]
        if any(value is None for value in group["parent_columns"]):
            parent_pk = [column["name"] for column in table_columns(connection, group["parent_table"]) if column["pk"]]
            if len(parent_pk) == len(group["parent_columns"]):
                group["parent_columns"] = [
                    parent_pk[index] if value is None else value
                    for index, value in enumerate(group["parent_columns"])
                ]
        result.append(group)
    return result


def table_aggregate_stats(connection: sqlite3.Connection, table: str, columns: list,
                          measure_names: set, time2400_names: set) -> dict:
    """Collect all exact per-column aggregates in ONE table scan.

    Includes row/null/distinct counts, SQLite typeof() distributions, empty-string
    counts and optional measure/2400 statistics. Keeping this in a single SELECT
    avoids re-scanning multi-GB tables once per column.
    """
    expressions = ["COUNT(*)"]
    for column in columns:
        qc = qident(column["name"])
        expressions.extend([
            f"COUNT({qc})",
            f"COUNT(DISTINCT {qc})",
            f"COALESCE(SUM(CASE WHEN typeof({qc})='integer' THEN 1 ELSE 0 END),0)",
            f"COALESCE(SUM(CASE WHEN typeof({qc})='real' THEN 1 ELSE 0 END),0)",
            f"COALESCE(SUM(CASE WHEN typeof({qc})='text' THEN 1 ELSE 0 END),0)",
            f"COALESCE(SUM(CASE WHEN typeof({qc})='blob' THEN 1 ELSE 0 END),0)",
            f"COALESCE(SUM(CASE WHEN {qc} = '' THEN 1 ELSE 0 END),0)",
        ])
        if column["name"] in measure_names:
            expressions.extend([f"MIN({qc})", f"AVG({qc})", f"MAX({qc})"])
        if column["name"] in time2400_names:
            expressions.append(f"COALESCE(SUM(CASE WHEN {qc} = 2400 THEN 1 ELSE 0 END),0)")
    row = connection.execute(
        f"SELECT {', '.join(expressions)} FROM {qident(table)}"
    ).fetchone()
    index = 0
    total = int(row[index] or 0)
    index += 1
    result = {"row_count": total, "columns": {}}
    for column in columns:
        name = column["name"]
        non_null = int(row[index] or 0)
        distinct = int(row[index + 1] or 0)
        type_counts = {
            "integer": int(row[index + 2] or 0),
            "real": int(row[index + 3] or 0),
            "text": int(row[index + 4] or 0),
            "blob": int(row[index + 5] or 0),
        }
        empty_string_count = int(row[index + 6] or 0)
        index += 7
        item = {
            "row_count": total,
            "null_count": total - non_null,
            "non_null_count": non_null,
            "distinct_count": distinct,
            "type_counts": type_counts,
            "empty_string_count": empty_string_count,
        }
        if name in measure_names:
            item["numeric"] = {
                "min": json_safe(row[index]),
                "avg": json_safe(row[index + 1]),
                "max": json_safe(row[index + 2]),
            }
            index += 3
        if name in time2400_names:
            item["special_2400_count"] = int(row[index] or 0)
            index += 1
        result["columns"][name] = item
    return result


def scalar_stats(connection: sqlite3.Connection, table: str, column: str, aggregate: dict | None = None) -> dict:
    qc = qident(column)
    qt = qident(table)
    aggregate = aggregate or {}
    distinct = int(aggregate.get("distinct_count", 0))
    # Low-cardinality columns get a true DISTINCT scan (cheap and representative);
    # high-cardinality columns use a bounded first-rows scan because a DISTINCT
    # sort over tens of millions of unique values is prohibitively expensive.
    if 0 < distinct <= 1000:
        examples = [
            json_safe(row[0])
            for row in connection.execute(
                f"SELECT DISTINCT {qc} FROM {qt} WHERE {qc} IS NOT NULL "
                f"ORDER BY typeof({qc}), {qc} LIMIT 3"
            )
        ]
    else:
        examples = []
        seen = set()
        for row in connection.execute(
            f"SELECT {qc} FROM {qt} WHERE {qc} IS NOT NULL LIMIT 5000"
        ):
            value = json_safe(row[0])
            key = repr(value)
            if key in seen:
                continue
            seen.add(key)
            examples.append(value)
            if len(examples) == 3:
                break
    top_rows = []
    if 0 < distinct <= 5:
        top_rows = [
            (json_safe(row[0]), int(row[1]))
            for row in connection.execute(
                f"SELECT {qc}, COUNT(*) FROM {qt} WHERE {qc} IS NOT NULL "
                f"GROUP BY {qc} ORDER BY COUNT(*) DESC, {qc} LIMIT 5"
            )
        ]
    type_counts = dict(aggregate.get("type_counts") or {})
    if aggregate.get("null_count"):
        type_counts["null"] = int(aggregate["null_count"])
    storage = OrderedDict(
        (kind, type_counts[kind]) for kind in sorted(type_counts) if type_counts[kind]
    )
    result = dict(aggregate)
    result.update({
        "storage_types": dict(storage),
        "examples": examples,
        "top_values": [{"value": value, "count": count} for value, count in top_rows],
    })
    result.pop("type_counts", None)
    return result


def numeric_stats(connection: sqlite3.Connection, table: str, column: str) -> dict:
    qc = qident(column)
    row = connection.execute(
        f"SELECT MIN({qc}), AVG({qc}), MAX({qc}) FROM {qident(table)} WHERE {qc} IS NOT NULL"
    ).fetchone()
    return {"min": json_safe(row[0]), "avg": json_safe(row[1]), "max": json_safe(row[2])}


def text_format_hint(column: str, examples: list[Any]) -> str | None:
    values = [str(value) for value in examples if value is not None]
    if not values:
        return None
    if any(re.match(r"^\d{4}/\d{1,2}/\d{1,2}$", value) for value in values):
        return "observed_pattern=YYYY/M/D-like text"
    if all(re.fullmatch(r"[A-Z0-9]{3}", value) for value in values):
        return "observed_pattern=3-character code-like text"
    return None


def time_format_hint(column: str, examples: list[Any], declared_type: str) -> str | None:
    lower = column.lower()
    if "time" not in lower and "date" not in lower:
        return None
    if normalized_type(declared_type) not in {"Integer", "Date/Time", "Text"}:
        return None
    if normalized_type(declared_type) == "Integer" and examples and all(
        isinstance(value, (int, float)) and 0 <= float(value) <= 2400 for value in examples
    ):
        return "observed_pattern=HHMM-like integer"
    if any(re.match(r"^\d{4}[/\-]\d{1,2}[/\-]\d{1,2}", str(value)) for value in examples):
        return "observed_pattern=date-like text"
    return None


def source_description(desc: dict[str, Any]) -> str:
    parts = []
    if desc.get("description"):
        parts.append(desc["description"])
    if desc.get("value_description"):
        parts.append("value_note=" + desc["value_description"])
    return "; ".join(parts)


def description_unit(desc: dict[str, Any]) -> str | None:
    text = source_description(desc).lower()
    for unit in ("minutes", "seconds", "hours", "meters", "kilometers", "degrees", "percent", "currency"):
        if unit in text:
            return unit
    return None


def is_measure(column: dict[str, Any], fk_columns: set[str], stats: dict[str, Any]) -> bool:
    name = column["name"]
    if not is_numeric(column["type"]) or column["pk"] or name in fk_columns:
        return False
    lower = name.lower()
    if re.search(r"(^|_)(id|code|key|seq|number|num|year)($|_)", lower):
        return False
    if any(token in lower for token in ("time", "date")):
        return False
    return True


def relation_profile(connection: sqlite3.Connection, group: dict[str, Any]) -> dict[str, Any]:
    child = group["child_table"]
    parent = group["parent_table"]
    child_cols = group["child_columns"]
    parent_cols = group["parent_columns"]
    if any(column is None for column in child_cols + parent_cols):
        return {
            "child_non_null": None,
            "matched": None,
            "orphan": None,
            "match_rate": None,
            "parent_non_null": None,
            "parent_distinct": None,
            "declared_parent_unique": None,
            "unavailable_reason": "foreign-key column mapping is incomplete",
        }
    parent_column_names = {column["name"] for column in table_columns(connection, parent)}
    child_column_names = {column["name"] for column in table_columns(connection, child)}
    if not set(parent_cols).issubset(parent_column_names) or not set(child_cols).issubset(child_column_names):
        return {
            "child_non_null": None,
            "matched": None,
            "orphan": None,
            "match_rate": None,
            "parent_non_null": None,
            "parent_distinct": None,
            "declared_parent_unique": None,
            "unavailable_reason": "foreign-key column is missing from the current table schema",
        }
    child_conditions = " AND ".join(f"c.{qident(column)} IS NOT NULL" for column in child_cols)
    child_non_null = int(
        connection.execute(
            f"SELECT COUNT(*) FROM {qident(child)} c WHERE {child_conditions}"
        ).fetchone()[0]
    )
    # IN (SELECT ...) lets SQLite build one parent-side hash/B-tree and probe it,
    # while an EXISTS correlated subquery degenerates on large unindexed tables.
    parent_key_sql = ", ".join(qident(column) for column in parent_cols)
    child_key_sql = ", ".join(f"c.{qident(column)}" for column in child_cols)
    if len(child_cols) == 1:
        matched_condition = f"c.{qident(child_cols[0])} IN (SELECT {qident(parent_cols[0])} FROM {qident(parent)} WHERE {qident(parent_cols[0])} IS NOT NULL)"
    else:
        parent_not_null = " AND ".join(f"{qident(column)} IS NOT NULL" for column in parent_cols)
        matched_condition = (
            f"({child_key_sql}) IN (SELECT {parent_key_sql} FROM {qident(parent)} WHERE {parent_not_null})"
        )
    matched = int(
        connection.execute(
            f"SELECT COUNT(*) FROM {qident(child)} c WHERE {child_conditions} AND {matched_condition}"
        ).fetchone()[0]
    )
    parent_non_null = " AND ".join(f"{qident(column)} IS NOT NULL" for column in parent_cols)
    parent_total = int(
        connection.execute(
            f"SELECT COUNT(*) FROM {qident(parent)} WHERE {parent_non_null}"
        ).fetchone()[0]
    )
    parent_distinct = int(
        connection.execute(
            f"SELECT COUNT(*) FROM (SELECT DISTINCT {', '.join(qident(c) for c in parent_cols)} "
            f"FROM {qident(parent)} WHERE {parent_non_null})"
        ).fetchone()[0]
    )
    return {
        "child_non_null": child_non_null,
        "matched": matched,
        "orphan": child_non_null - matched,
        "match_rate": (matched / child_non_null) if child_non_null else None,
        "parent_non_null": parent_total,
        "parent_distinct": parent_distinct,
        "declared_parent_unique": parent_total == parent_distinct,
    }


def file_sha256(path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def log_progress(message: str) -> None:
    print("[progress] " + message, file=sys.stderr, flush=True)


def log_verbose(message: str) -> None:
    if os.environ.get("KSQL_MSCHEMA_VERBOSE"):
        print("[verbose] " + message, file=sys.stderr, flush=True)


def profile_database(
    config: SourceConfig,
    db_id: str,
    sqlite_path: Path,
    description_dir: Optional[Path],
    top_threshold: int,
) -> Dict[str, Any]:
    log_progress(f"{db_id}: open database {sqlite_path}")
    connection = open_readonly(sqlite_path)
    try:
        tables = table_names(connection)
        log_progress(f"{db_id}: {len(tables)} tables")
        descriptions = merge_descriptions(
            load_bird_csv_descriptions(description_dir),
            load_omni_descriptions(sqlite_path.parent),
            parse_schema_comments(sqlite_path.parent),
        )
        table_profiles = []
        fk_groups: List[Dict[str, Any]] = []
        declared_counts = Counter()
        total_rows = 0
        empty_tables = 0
        for table in tables:
            columns = table_columns(connection, table)
            table_fks = foreign_key_groups(connection, table)
            fk_groups.extend(
                {
                    **group,
                    "child_table": table,
                }
                for group in table_fks
            )
            fk_columns = {
                column
                for group in table_fks
                for column in group["child_columns"]
                if column is not None
            }
            measure_names = {
                column["name"]
                for column in columns
                if is_measure(column, fk_columns, {})
            }
            time2400_names = {
                column["name"]
                for column in columns
                if column["name"].lower().endswith("time")
                and normalized_type(column["type"]) == "Integer"
            }
            log_verbose(f"{db_id}.{table}: aggregate {len(columns)} columns")
            aggregate = table_aggregate_stats(connection, table, columns, measure_names, time2400_names)
            row_count = aggregate["row_count"]
            log_progress(f"{db_id}.{table}: rows={row_count}")
            total_rows += row_count
            if row_count == 0:
                empty_tables += 1
            profile_columns = []
            for column in columns:
                raw_type = column["type"]
                declared_counts[raw_type or "(unspecified)"] += 1
                desc = descriptions.get((table.lower(), column["name"].lower()), {})
                aggregate_column = dict(aggregate["columns"][column["name"]])
                stats = scalar_stats(connection, table, column["name"], aggregate_column)
                stats["format_hint"] = text_format_hint(column["name"], stats["examples"])
                stats["time_format_hint"] = (
                    None if stats["format_hint"] else time_format_hint(column["name"], stats["examples"], raw_type)
                )
                profile_columns.append({
                    **column,
                    "normalized_type": normalized_type(raw_type),
                    "description": desc,
                    "unit": description_unit(desc),
                    "stats": stats,
                })
            table_profiles.append({
                "name": table,
                "row_count": row_count,
                "columns": profile_columns,
                "primary_key": [column["name"] for column in columns if column["pk"]],
                "foreign_keys": table_fks,
                "empty": row_count == 0,
            })
        relation_profiles = []
        for group in fk_groups:
            relation_profiles.append({**group, "profile": relation_profile(connection, group)})
        return {
            "database_id": db_id,
            "source": config.name,
            "sqlite_path": str(sqlite_path),
            "sqlite_sha256": hashlib.sha256(sqlite_path.read_bytes()).hexdigest(),
            "tables": table_profiles,
            "relations": relation_profiles,
            "summary": {
                "table_count": len(tables),
                "total_row_count": total_rows,
                "column_count": sum(len(table["columns"]) for table in table_profiles),
                "declared_foreign_key_count": len(fk_groups),
                "empty_table_count": empty_tables,
                "declared_type_counts": dict(declared_counts),
                "top_distinct_threshold": top_threshold,
            },
        }
    finally:
        connection.close()


def format_count(value: int | float | None) -> str:
    if value is None:
        return "unavailable"
    if isinstance(value, float):
        return f"{value:.6g}"
    return f"{value:,}"


def format_value(value: Any) -> str:
    return display_scalar(value)


def render_quality(column: dict[str, Any], stats: dict[str, Any], null_threshold: float) -> list[str]:
    total = stats["row_count"]
    null_count = stats["null_count"]
    lines = []
    lower = column["name"].lower()
    null_rate = null_count / total if total else 0.0
    if total and null_rate >= null_threshold and (
        is_time_like(column["name"], column["type"], stats["examples"])
        or is_numeric(column["type"])
        or lower in {"status", "state", "active", "cancelled"}
    ):
        lines.append(
            f"{format_count(null_count)} NULL values ({null_rate:.2%}); "
            "statistics use non-NULL rows"
        )
    if stats.get("format_hint") and "date" in stats["format_hint"]:
        lines.append("date-like text may need normalization before date functions")
    if stats.get("time_format_hint") and stats.get("special_2400_count", 0):
        lines.append(
            f"HHMM-like integer contains special value 2400 "
            f"({format_count(stats['special_2400_count'])} rows)"
        )
    storage_without_null = [key for key in stats["storage_types"] if key != "null"]
    if len(storage_without_null) > 1:
        lines.append("multiple observed SQLite storage types")
    declared_blob = normalized_type(column["type"]) == "Blob"
    if declared_blob and storage_without_null and "blob" not in storage_without_null:
        lines.append(
            "declared Blob but stored as "
            + "/".join(storage_without_null)
            + " (hex-encoded payload; typeof() is not 'blob')"
        )
    if stats["empty_string_count"] and is_numeric(column["type"]):
        lines.append(f"empty-string values observed ({format_count(stats['empty_string_count'])})")
    return lines


def render_observed(column: dict[str, Any], fk_columns: set[str], top_threshold: int) -> str:
    stats = column["stats"]
    storage = "{" + ", ".join(f"{key}:{format_count(value)}" for key, value in stats["storage_types"].items()) + "}"
    bits = []
    if is_identifier(column["name"], bool(column["pk"]), column["name"] in fk_columns):
        bits.append("Role=identifier")
    elif is_numeric(column["type"]) and "numeric" in stats:
        if column.get("unit"):
            bits.append("Unit=" + column["unit"])
    bits.extend([
        f"Storage={storage}",
        f"Nulls={format_count(stats['null_count'])}",
        f"NonNull={format_count(stats['non_null_count'])}",
        f"Distinct={format_count(stats['distinct_count'])}",
    ])
    examples = [v for v in (stats.get("examples") or []) if isinstance(v, str)]
    if is_payload_column(column, stats):
        # A stored image/document is a payload, not a filterable literal. One
        # descriptor replaces three hex samples that carried only header bytes.
        # Examples is omitted on purpose: any quoted sample here would read as a
        # value a query could compare against.
        mime = payload_mime(examples[0]) or "binary/hex"
        longest = max(len(value) for value in examples)
        bits.append(f"Payload={mime}")
        bits.append(f"PayloadChars={format_count(longest)}")
    elif stats["top_values"] and is_categorical(stats, top_threshold):
        domain = ", ".join(format_value(item["value"]) for item in stats["top_values"])
        top = ", ".join(f"{format_value(item['value'])}:{format_count(item['count'])}" for item in stats["top_values"])
        bits.append(f"Domain=[{domain}]")
        bits.append(f"Top=[{top}]")
    else:
        bits.append("Examples=[" + ", ".join(format_value(value) for value in stats["examples"]) + "]")
    if stats.get("format_hint"):
        bits.append(stats["format_hint"])
    if stats.get("time_format_hint"):
        bits.append(stats["time_format_hint"])
        if stats.get("special_2400_count"):
            bits.append("special_value=2400")
    numeric = stats.get("numeric")
    if numeric and not is_identifier(column["name"], bool(column["pk"]), column["name"] in fk_columns):
        bits.extend([
            f"Min={format_value(numeric['min'])}",
            f"Avg={format_value(numeric['avg'])}",
            f"Max={format_value(numeric['max'])}",
        ])
    return "; ".join(bits)


def render_database(profile: dict[str, Any], null_threshold: float, top_threshold: int) -> str:
    summary = profile["summary"]
    lines = [
        f"【DB_ID】 {profile['database_id']}",
        "【Dialect】 SQLite",
        "【Database Summary】",
        f"  Tables: {format_count(summary['table_count'])} | Rows: {format_count(summary['total_row_count'])} | "
        f"Columns: {format_count(summary['column_count'])} | Declared Foreign Keys: {format_count(summary['declared_foreign_key_count'])} | "
        f"Empty Tables: {format_count(summary['empty_table_count'])}",
        "  Declared types: " + ", ".join(
            f"{key}={format_count(value)}" for key, value in summary["declared_type_counts"].items()
        ),
        "  Statistics: Nulls and Distinct are exact; Examples are representative; Top is shown for low-cardinality columns.",
        "",
    ]
    relation_by_table: dict[str, list[dict[str, Any]]] = {}
    for relation in profile["relations"]:
        relation_by_table.setdefault(relation["child_table"], []).append(relation)
    for table in profile["tables"]:
        primary = ",".join(table["primary_key"]) if table["primary_key"] else "none"
        lines.extend([
            f"# Table: {table['name']} | Rows: {format_count(table['row_count'])} | Columns: {format_count(len(table['columns']))}",
            f"  [Table Summary] PK={primary}; declared_FKs={format_count(len(table['foreign_keys']))}; empty={str(table['empty']).lower()}",
            "[",
        ])
        fk_columns = {column for relation in relation_by_table.get(table["name"], []) for column in relation["child_columns"]}
        for column in table["columns"]:
            raw = column["type"] or "(unspecified)"
            marker = []
            if column["pk"]:
                marker.append("PK")
            marker.append("Not Null" if column["notnull"] or column["pk"] else "Nullable")
            lines.append(
                f"  {column['name']}:{raw} normalized={column['normalized_type']}, {', '.join(marker)}"
            )
            description = source_description(column["description"])
            if description:
                lines.append(f"    [Description] {description}")
            observed = render_observed(column, fk_columns, top_threshold)
            if observed:
                lines.append(f"    [Observed] {observed}")
            for quality in render_quality(column, column["stats"], null_threshold):
                lines.append(f"    [Quality] {quality}")
        lines.extend(["]", ""])
    if profile["relations"]:
        lines.append("[Foreign Keys]")
        for relation in profile["relations"]:
            profile_stats = relation["profile"]
            rate = "unavailable" if profile_stats["match_rate"] is None else f"{profile_stats['match_rate'] * 100:.2f}%"
            relation_suffix = ""
            if profile_stats.get("unavailable_reason"):
                relation_suffix = "; Quality=" + profile_stats["unavailable_reason"]
            for child_col, parent_col in zip(relation["child_columns"], relation["parent_columns"]):
                lines.append(
                    f"{relation['child_table']}.{child_col} = {relation['parent_table']}.{parent_col}"
                )
                lines.append(
                    "  [Relation] active=true; "
                    f"on_delete={relation['on_delete']}; on_update={relation['on_update']}; "
                    f"declared_parent_unique={'yes' if profile_stats['declared_parent_unique'] else 'no'}; "
                    f"child_non_null={format_count(profile_stats['child_non_null'])}; "
                    f"matched={format_count(profile_stats['matched'])}; "
                    f"orphan={format_count(profile_stats['orphan'])}; match_rate={rate}{relation_suffix}"
                )
    return "\n".join(lines).rstrip() + "\n"


def validate_model_text(text: str) -> None:
    for token in FORBIDDEN_MODEL_TOKENS:
        if token in text:
            raise GenerationError(f"Forbidden model metadata in output: {token}")
    if "【Database Summary】" not in text or "【DB_ID】" not in text:
        raise GenerationError("Required database header missing")
    if "[Foreign Keys]" in text and " = " not in text:
        raise GenerationError("Foreign key formatting is invalid")
    for line in text.splitlines():
        if not line.lstrip().startswith("[Observed]"):
            continue
        for literal in re.findall(r"'(?:[^'\\]|\\.)*'", line):
            if len(literal) > MAX_VALUE_CHARS + 2:
                raise GenerationError(
                    f"Observed literal is {len(literal)} chars; "
                    f"the cap is {MAX_VALUE_CHARS}"
                )


def generate_one(
    config: SourceConfig,
    db_id: str,
    output_root: Path,
    top_threshold: int,
    null_threshold: float,
    strict: bool,
) -> dict[str, Any]:
    sqlite_path, sqlite_source = resolve_sqlite(config, db_id)
    description_dir = resolve_description_dir(config, db_id, sqlite_source)
    profile = profile_database(config, db_id, sqlite_path, description_dir, top_threshold)
    profile["build_metadata"] = {
        "description_dir": str(description_dir) if description_dir else None,
        "sqlite_source": sqlite_source,
        "null_quality_threshold": null_threshold,
        "top_distinct_threshold": top_threshold,
    }
    text = render_database(profile, null_threshold, top_threshold)
    validate_model_text(text)
    destination = output_root / config.name
    destination.mkdir(parents=True, exist_ok=True)
    (destination / f"{db_id}.txt").write_text(text, encoding="utf-8")
    (destination / f"{db_id}.profile.json").write_text(
        json.dumps(profile, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    return {
        "db_id": db_id,
        "txt": str(destination / f"{db_id}.txt"),
        "profile": str(destination / f"{db_id}.profile.json"),
        "sqlite_source": sqlite_source,
        "table_count": profile["summary"]["table_count"],
        "column_count": profile["summary"]["column_count"],
        "row_count": profile["summary"]["total_row_count"],
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=["all", *SOURCE_CONFIGS], default="all")
    parser.add_argument("--output-dir", type=Path, default=TOOLS_DIR / "output")
    parser.add_argument("--sample-limit", type=int, default=3, help="Reserved compatibility option; output uses stable examples")
    parser.add_argument("--top-distinct-threshold", type=int, default=5)
    parser.add_argument("--top-k", type=int, default=5, help="Reserved compatibility option; target format displays at most five values")
    parser.add_argument("--quality-null-threshold", type=float, default=0.20)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--db-id", action="append", help="Restrict generation to one or more database ids")
    parser.add_argument("--skip-existing", action="store_true", help="Skip databases with both txt and profile outputs")
    parser.add_argument("--validate-only", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.sample_limit <= 0 or args.top_distinct_threshold <= 0 or args.top_k <= 0:
        raise SystemExit("sample/top limits must be positive")
    if not 0 <= args.quality_null_threshold <= 1:
        raise SystemExit("--quality-null-threshold must be between 0 and 1")
    if args.validate_only:
        failures = []
        for text_path in sorted(args.validate_only.glob("**/*.txt")):
            try:
                validate_model_text(text_path.read_text(encoding="utf-8"))
            except Exception as exc:
                failures.append({"path": str(text_path), "error": str(exc)})
        print(json.dumps({"validated": len(list(args.validate_only.glob('**/*.txt'))), "failures": failures}, ensure_ascii=False, indent=2))
        return 1 if failures else 0
    selected = list(SOURCE_CONFIGS) if args.source == "all" else [args.source]
    args.output_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "sources": {},
        "statistics": {
            "nulls": "COUNT(*)-COUNT(column)",
            "nonnull": "COUNT(column)",
            "distinct": "COUNT(DISTINCT column), excludes NULL",
            "examples": "up to three representative non-NULL distinct values",
            "top": f"distinct_count <= {args.top_distinct_threshold}, up to five values",
            "quality_null_threshold": args.quality_null_threshold,
            "max_value_chars": MAX_VALUE_CHARS,
            "max_categorical_chars": MAX_CATEGORICAL_CHARS,
            "payload_columns": "Domain/Top/Examples replaced by Payload=<mime>; PayloadChars=<longest sample>",
        },
    }
    failures = []
    for source_name in selected:
        config = SOURCE_CONFIGS[source_name]
        sample_path, all_db_ids = load_db_ids(config)
        db_ids = list(all_db_ids)
        if args.db_id:
            requested = set(args.db_id)
            db_ids = [db_id for db_id in db_ids if db_id in requested]
            missing_requested = sorted(requested - set(db_ids))
        else:
            missing_requested = []
        destination = args.output_dir / source_name
        skipped_existing = []
        if args.skip_existing:
            pending = []
            for db_id in db_ids:
                if (destination / f"{db_id}.txt").is_file() and (destination / f"{db_id}.profile.json").is_file():
                    skipped_existing.append(db_id)
                else:
                    pending.append(db_id)
            db_ids = pending
        source_result = {
            "sample_path": str(sample_path),
            "referenced_db_count": len(all_db_ids),
            "selected_db_count": len(db_ids),
            "skipped_existing": skipped_existing,
            "requested_missing_db_ids": missing_requested,
            "generated": [],
            "failed": [],
        }
        for db_id in db_ids:
            try:
                source_result["generated"].append(
                    generate_one(
                        config,
                        db_id,
                        args.output_dir,
                        args.top_distinct_threshold,
                        args.quality_null_threshold,
                        args.strict,
                    )
                )
            except Exception as exc:
                item = {"db_id": db_id, "error": str(exc)}
                source_result["failed"].append(item)
                failures.append({"source": source_name, **item})
                if args.strict:
                    raise
        manifest["sources"][source_name] = source_result
        print(f"{source_name}: generated={len(source_result['generated'])} failed={len(source_result['failed'])}")
    (args.output_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if failures:
        print(json.dumps({"failures": failures}, ensure_ascii=False, indent=2), file=sys.stderr)
    return 1 if failures and args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
