"""Export one SQLite table or view as CSS custom properties or CSV."""
import argparse
from contextlib import closing
import csv
import math
from pathlib import Path
import re
import sqlite3
import tempfile


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def css_string(value):
    # Hex escapes keep quotes, newlines and HTML-significant characters safe.
    return '"' + re.sub(
        r'[^a-zA-Z0-9 .,_:/-]', lambda match: f"\\{ord(match[0]):x} ", str(value)
    ) + '"'


def css_value(value):
    if isinstance(value, (int, float)) and math.isfinite(value):
        return str(value)
    return css_string(value)


def column_slug(name):
    return re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or "column"


def write_css(out, rows, table, columns):
    names = [f"--3cb-{column_slug(column)}" for column in columns]
    if len(set(names)) != len(names):
        raise ValueError("Selected columns produce duplicate CSS property names.")
    table_selector = f"[data-3cb-table={css_string(table)}]"
    out.write("/* Generated from the 3 Card Blind SQLite database. */\n")
    for key, *values in rows:
        selector = f"{table_selector}[data-3cb-key={css_string(key)}]"
        out.write(f"{selector} {{\n")
        for name, value in zip(names, values):
            if value is not None:
                out.write(f"  {name}: {css_value(value)};\n")
        out.write("}\n")


def export(args):
    uri = args.database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        source = db.execute(
            "SELECT type FROM sqlite_schema WHERE name = ? AND type IN ('table', 'view')",
            (args.table,),
        ).fetchone()
        if source is None:
            raise ValueError(f"Unknown table or view: {args.table}")
        columns = [row[1] for row in db.execute(f"PRAGMA table_info({quote(args.table)})")]
        selected = args.columns or columns
        if args.database.resolve() == args.output.resolve():
            raise ValueError("Choose an output path different from the database.")
        if args.output.suffix.lower() not in {".csv", ".css"}:
            raise ValueError("Output file must end in .csv or .css.")
        css = args.output.suffix.lower() == ".css"
        if css and source[0] == "view" and not args.key:
            raise ValueError("CSS exports from a view require a unique --key column.")
        required = selected + ([args.key] if args.key else []) + [item[0] for item in args.where]
        if unknown := sorted(set(required) - set(columns)):
            raise ValueError(f"Unknown columns: {', '.join(unknown)}")
        key = quote(args.key) if args.key else "rowid"
        fields = [quote(column) for column in selected]
        if css:
            fields.insert(0, key)
        sql = f"SELECT {', '.join(fields)} FROM {quote(args.table)}"
        if args.where:
            sql += " WHERE " + " AND ".join(f"{quote(column)} = ?" for column, _ in args.where)
        sql += f" ORDER BY {key}" if args.key or source[0] == "table" else (
            " ORDER BY " + ", ".join(fields)
        )
        params = [value for _, value in args.where]
        if args.limit is not None:
            sql += " LIMIT ?"
            params.append(args.limit)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                             dir=args.output.parent, delete=False) as out:
                temporary = Path(out.name)
                rows = db.execute(sql, params)
                if css:
                    write_css(out, unique_keys(rows), args.table, selected)
                else:
                    writer = csv.writer(out)
                    writer.writerow(selected)
                    writer.writerows(rows)
            temporary.replace(args.output)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def unique_keys(rows):
    previous = object()
    for row in rows:
        key = row[0]
        if key is None or key == previous:
            raise ValueError(f"CSS keys must be unique and non-null in the export. Found {key!r}.")
        previous = key
        yield row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("table", help="SQLite table or view")
    parser.add_argument("output", type=Path, help="A .css or .csv file")
    parser.add_argument("--columns", nargs="+", help="Exact SQLite column names")
    parser.add_argument("--key", help="Unique CSS key column. Tables default to SQLite rowid.")
    parser.add_argument("--where", nargs=2, metavar=("COLUMN", "VALUE"), action="append", default=[])
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    try:
        export(args)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.error(str(error))
