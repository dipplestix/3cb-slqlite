"""Convert the public Tableau workbook to SQLite. Requires tableauhyperapi."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from shutil import copyfileobj
import sqlite3
import tempfile
from urllib.request import urlretrieve
from zipfile import ZipFile
import xml.etree.ElementTree as ET

SOURCE = "https://public.tableau.com/workbooks/3CardBlind.twb"
EXTRACTS = {
    "Games+ (3 Card Blind Tables)": "games_extract",
    "Sheet1 (June Exemplar Match Write Ups)": "match_writeups",
    "Export to Tableau (Ban List Tiers and Scores)": "ban_list",
}
VIEWS = {
    "games": {"Game ID": "game_id", "Submission ID": "submission_id",
              "Group": "group_name", "Date1": "date", "Username2": "username",
              "Opponent": "opponent", "Player ID2": "player_id",
              "Opponent ID": "opponent_id", "Deck 1 ID": "deck_id",
              "Deck 2 ID": "opponent_deck_id", "Match ID": "match_id",
              "P1 P2": "play_order", "Score": "score", "Player Elo": "player_elo",
              "Opponent Elo": "opponent_elo", "Change": "elo_change",
              "Decklist": "decklist", "Opponent Decklist": "opponent_decklist"},
    "decks": {"Deck ID1": "deck_id", "List1": "decklist"},
    "deck_cards": {"Deck ID": "deck_id", "Card ID1": "card_id",
                   "Card Name1": "card_name", "List": "decklist", "Check": "check_value"},
    "cards": {"Card ID": "card_id", "Card Name": "card_name", "Image": "image_url",
              "Scryfall": "scryfall_url", "Banned": "banned"},
    "players": {"Player ID": "player_id", "Username": "username", "Title": "title",
                "Current Elo": "current_elo", "Max Date": "max_date",
                "Min Date": "min_date", "Decay Bank": "decay_bank", "Rank": "rank"},
    "elo_transactions": {"Player ID1": "player_id", "Username1": "username",
                         "Date": "date", "Prior Date": "prior_date", "Elo": "elo",
                         "Elo Change": "elo_change", "Penalty": "penalty",
                         "xPenalty": "x_penalty"},
}
KEYS = {
    "games": "Game ID", "decks": "Deck ID1", "deck_cards": "Deck ID",
    "cards": "Card ID", "players": "Player ID", "elo_transactions": "Player ID1",
}
SQL_TYPES = {"BIG_INT": "INTEGER", "DOUBLE": "REAL", "TEXT": "TEXT",
             "DATE": "TEXT", "TIMESTAMP": "TEXT"}


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def value(item):
    if item is None or isinstance(item, (int, float, str, bytes)):
        return item
    return str(item)


def import_workbook(archive, destination):
    from tableauhyperapi import Connection, HyperProcess, Telemetry

    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        scratch = Path(scratch)
        if archive is None:
            archive = scratch / "source.twbx"
            urlretrieve(SOURCE, archive)
        staging = scratch / "data.sqlite"
        with ZipFile(archive) as workbook:
            document = next(name for name in workbook.namelist() if name.endswith(".twb"))
            root = ET.fromstring(workbook.read(document))
            sources = {}
            for source in root.findall("datasources/datasource"):
                extract = source.find("./extract/connection")
                if extract is not None:
                    sources[extract.attrib["dbname"]] = (source.attrib["caption"], extract)
            files = {name for name in workbook.namelist() if name.endswith(".hyper")}
            if files != sources.keys():
                raise ValueError("The workbook's extract list differs from its data source definitions.")
            if {caption for caption, _ in sources.values()} != EXTRACTS.keys():
                raise ValueError("The workbook's data sources have changed.")
            with closing(sqlite3.connect(staging)) as db, db, HyperProcess(
                Telemetry.DO_NOT_SEND_USAGE_DATA_TO_TABLEAU,
                parameters={"log_config": "", "hard_concurrent_query_thread_limit": "2"},
            ) as hyper:
                db.execute("""CREATE TABLE source_tables (
                    table_name TEXT PRIMARY KEY, tableau_source TEXT, archive_path TEXT,
                    hyper_table TEXT, extract_updated TEXT, imported_utc TEXT, row_count INTEGER
                )""")
                imported = datetime.now(timezone.utc).isoformat()
                for member, (caption, extract) in sources.items():
                    local = scratch / Path(member).name
                    with workbook.open(member) as source, local.open("wb") as target:
                        copyfileobj(source, target)
                    with Connection(hyper.endpoint, local) as connection:
                        tables = [table for schema in connection.catalog.get_schema_names()
                                  for table in connection.catalog.get_table_names(schema)]
                        if len(tables) != 1:
                            raise ValueError(f"Unexpected number of Hyper tables in {member}.")
                        table = tables[0]
                        name = EXTRACTS[caption]
                        columns = connection.catalog.get_table_definition(table).columns
                        definitions = ", ".join(
                            f"{quote(column.name.unescaped)} {SQL_TYPES[str(column.type)]}"
                            for column in columns
                        )
                        db.execute(f"CREATE TABLE {quote(name)} ({definitions})")
                        placeholders = ", ".join("?" for _ in columns)
                        with connection.execute_query(f"SELECT * FROM {table}") as rows:
                            db.executemany(f"INSERT INTO {quote(name)} VALUES ({placeholders})",
                                           (tuple(map(value, row)) for row in rows))
                        actual = db.execute(f"SELECT count(*) FROM {quote(name)}").fetchone()[0]
                        expected = connection.execute_scalar_query(f"SELECT count(*) FROM {table}")
                        if actual != expected:
                            raise ValueError(f"Row count mismatch for {name}: {actual} vs {expected}")
                        db.execute("INSERT INTO source_tables VALUES (?, ?, ?, ?, ?, ?, ?)",
                                   (name, caption, member, str(table),
                                    extract.get("update-time"), imported, actual))
                        print(f"{name}: {actual:,} rows, {len(columns)} columns")
                for name, columns in VIEWS.items():
                    fields = ", ".join(f"{quote(old)} AS {quote(new)}"
                                       for old, new in columns.items())
                    key = quote(KEYS[name])
                    db.execute(f"CREATE VIEW {name} AS SELECT DISTINCT {fields} "
                               f"FROM games_extract WHERE {key} IS NOT NULL")
                    db.execute(f"CREATE INDEX idx_{name} ON games_extract ({key})")
                db.execute('CREATE INDEX idx_match_id ON games_extract ("Match ID")')
                db.execute('CREATE INDEX idx_writeup_match_id ON match_writeups ("Match ID")')
                db.execute('CREATE INDEX idx_ban_card ON ban_list ("Card")')
            # Publish without overwriting an existing database and its local edits.
            destination.hardlink_to(staging)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--workbook", type=Path, help="Use an existing Tableau workbook archive.")
    args = parser.parse_args()
    if args.database.exists():
        parser.error("Choose a new database path to preserve any existing edits.")
    import_workbook(args.workbook, args.database)
