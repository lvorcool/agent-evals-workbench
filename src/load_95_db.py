#!/usr/bin/env python3
"""Import the 95-table listed-company MySQL dump into a SQLite sandbox.

The importer intentionally keeps the data local and writes the database atomically.
It converts only the MySQL DDL constructs that SQLite cannot parse, while retaining
tables, columns, primary/unique constraints, and all INSERT data.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DUMP = Path(os.environ.get("T2SQL_DUMP_PATH", ROOT / "data" / "listedcompany_full.sql.gz"))
DEFAULT_DB = ROOT / "data" / "enterprise_95.db"
DEFAULT_SCHEMA = ROOT / "data" / "enterprise_95_schema.sql"
DEFAULT_MANIFEST = ROOT / "data" / "enterprise_95_manifest.json"


def read_dump(path: Path) -> str:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    return path.read_text(encoding="utf-8", errors="replace")


def split_sql_statements(sql: str) -> list[str]:
    """Split on semicolons while respecting quotes and backticks."""
    statements: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    escaped = False
    for char in sql:
        if quote is not None:
            buffer.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"', "`"):
            quote = char
            buffer.append(char)
            continue
        if char == ";":
            statement = "".join(buffer).strip()
            if statement:
                statements.append(statement)
            buffer = []
        else:
            buffer.append(char)
    tail = "".join(buffer).strip()
    if tail:
        statements.append(tail)
    return statements


def strip_mysql_noise(sql: str) -> str:
    sql = re.sub(r"/\*!.*?\*/;?", "", sql, flags=re.S)
    # Dump section comments are useful to humans but not to SQLite.
    sql = re.sub(r"^\s*--[^\n]*", "", sql, flags=re.M)
    patterns = (
        r"(?im)^CREATE\s+DATABASE[^\n]*(?:\n|$)",
        r"(?im)^USE\s+.*?;\s*$",
        r"(?im)^LOCK\s+TABLES.*?;\s*$",
        r"(?im)^UNLOCK\s+TABLES.*?\s*$",
        r"(?im)^DROP\s+TABLE.*?;\s*$",
        r"(?im)^SET\s+.*?;\s*$",
    )
    for pattern in patterns:
        sql = re.sub(pattern, "", sql)
    return sql


def normalize_create_table(statement: str) -> str | None:
    """Normalize a MySQL CREATE TABLE statement for SQLite."""
    match = re.match(
        r"CREATE\s+TABLE\s+`([^`]+)`\s*\((.*?)\n\)\s*ENGINE=.*$",
        statement,
        re.I | re.S,
    )
    if not match:
        return None
    table, body = match.groups()
    definitions: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.strip().rstrip(",").strip()
        if not line or line.startswith("--"):
            continue
        # Secondary KEY definitions are not valid inside SQLite CREATE TABLE.
        if re.match(r"^(KEY|FULLTEXT\s+KEY|SPATIAL\s+KEY)\b", line, re.I):
            continue
        if re.match(r"^UNIQUE\s+KEY\b", line, re.I):
            line = re.sub(
                r"^UNIQUE\s+KEY\s+`[^`]+`\s*", "UNIQUE ", line, flags=re.I
            )
        line = re.sub(r"\bunsigned\b", "", line, flags=re.I)
        line = re.sub(r"\bAUTO_INCREMENT\b", "", line, flags=re.I)
        # MySQL column COMMENT is not part of SQLite DDL.
        line = re.sub(r"\s+COMMENT\s+'(?:[^']|'')*'", "", line, flags=re.I)
        line = re.sub(r"\s+COLLATE\s+\S+", "", line, flags=re.I)
        line = re.sub(
            r"(\b(?:tinyint|smallint|mediumint|int|bigint))\s*\(\d+\)",
            r"\1",
            line,
            flags=re.I,
        )
        definitions.append("  " + line + ",")
    if definitions:
        definitions[-1] = definitions[-1].rstrip(",")
    return f"CREATE TABLE `{table}` (\n" + "\n".join(definitions) + "\n);"


def import_dump(dump_path: Path, db_path: Path, expected_tables: int = 95) -> dict:
    raw = strip_mysql_noise(read_dump(dump_path))
    statements = split_sql_statements(raw)
    create_count = insert_count = 0
    table_names: list[str] = []

    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".enterprise_95_", suffix=".db", dir=db_path.parent)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        connection = sqlite3.connect(temp_path)
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=OFF")
        for statement in statements:
            normalized = normalize_create_table(statement)
            if normalized is not None:
                connection.execute(normalized)
                create_count += 1
                table_name = re.search(r"`([^`]+)`", normalized)
                if table_name:
                    table_names.append(table_name.group(1))
            elif re.match(r"^INSERT\s+INTO\b", statement, re.I):
                connection.execute(statement)
                insert_count += 1
        connection.commit()
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity check failed: {integrity}")
        actual_tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        actual_count = len(actual_tables)
        if actual_count != expected_tables:
            raise RuntimeError(
                f"Expected {expected_tables} tables, imported {actual_count}"
            )
        row_counts = {
            name: connection.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            for (name,) in actual_tables
        }
        connection.close()

        db_path.unlink(missing_ok=True)
        os.replace(temp_path, db_path)
        temp_path = None  # type: ignore[assignment]
    except Exception:
        try:
            connection.close()
        except Exception:
            pass
        if temp_path and temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise

    sha256 = hashlib.sha256(db_path.read_bytes()).hexdigest()
    def display_path(path: Path) -> str:
        try:
            return path.resolve().relative_to(ROOT).as_posix()
        except ValueError:
            return path.name

    return {
        "source_dump": display_path(dump_path),
        "database": display_path(db_path),
        "table_count": create_count,
        "insert_statement_count": insert_count,
        "row_count_by_table": row_counts,
        "total_row_count": sum(row_counts.values()),
        "sha256": sha256,
        "integrity_check": "ok",
        "tables_with_zero_rows": [k for k, v in row_counts.items() if v == 0],
    }


def export_schema(db_path: Path, schema_path: Path) -> int:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    connection.close()
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "-- SQLite-compatible schema for the 95-table listed-company sandbox.\n"
        "-- Generated by src/load_95_db.py; secondary MySQL KEY clauses are omitted.\n\n"
    )
    schema_path.write_text(
        header + "\n\n".join(sql.rstrip(";") + ";" for _, sql in rows),
        encoding="utf-8",
    )
    return len(rows)


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dump", type=Path, default=DEFAULT_DUMP)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--expected-tables", type=int, default=95)
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.dump.exists():
        parser.error(f"dump does not exist: {args.dump}")

    report = import_dump(args.dump, args.db, args.expected_tables)
    report["schema_file"] = args.schema.name
    report["schema_table_count"] = export_schema(args.db, args.schema)
    args.manifest.parent.mkdir(parents=True, exist_ok=True)
    args.manifest.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"Imported {report['table_count']} tables and {report['total_row_count']} rows "
        f"into {args.db} ({report['insert_statement_count']} INSERT statements)."
    )
    print(f"Schema exported to {args.schema}; integrity check: {report['integrity_check']}.")
    if report["tables_with_zero_rows"]:
        print("Zero-row tables: " + ", ".join(report["tables_with_zero_rows"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
