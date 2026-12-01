"""Import a round-robin month from submissions and results CSV files."""
import argparse
from collections import defaultdict
from contextlib import closing
import csv
from datetime import date
from itertools import permutations
import json
import math
from pathlib import Path
import re
import sqlite3

from ratings import CURRENT_K, SCORES, rebuild

SUBMISSIONS = ("month", "group", "username", "card_1", "card_2", "card_3")
RESULTS = ("month", "group", "on_play", "on_draw", "on_play_score")
ADJUSTMENTS = ("month", "username", "elo_adjustment")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS monthly_imports (month TEXT PRIMARY KEY)""",
    """CREATE TABLE IF NOT EXISTS monthly_ids (
        kind TEXT, input_key TEXT, assigned_id INTEGER, PRIMARY KEY(kind, input_key),
        UNIQUE(kind, assigned_id)
    )""",
    """CREATE TABLE IF NOT EXISTS monthly_submissions (
        month TEXT, group_name TEXT, player_id INTEGER, username TEXT, submission_id TEXT UNIQUE,
        deck_id INTEGER, card_1 INTEGER, card_2 INTEGER, card_3 INTEGER,
        PRIMARY KEY (month, player_id)
    )""",
    """CREATE TABLE IF NOT EXISTS monthly_adjustments (
        month TEXT, player_id INTEGER, amount REAL, PRIMARY KEY (month, player_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_import_date ON games_extract ("Date1")""",
    """CREATE VIEW IF NOT EXISTS monthly_standings AS
       SELECT s.submission_id, s.month, s.group_name, s.player_id, s.username, s.deck_id,
              count(g.game_id) AS games, coalesce(sum(g.score),0) AS points, avg(g.score) AS score_rate
       FROM monthly_submissions s LEFT JOIN games g ON g.submission_id = s.submission_id
       GROUP BY s.submission_id""",
    """CREATE VIEW IF NOT EXISTS monthly_deck_stats AS
       SELECT month || '|' || group_name || '|' || deck_id AS stat_id,
              month, group_name, deck_id, count(*) AS submissions,
              sum(games) AS games, sum(points) AS points,
              sum(points)/nullif(sum(games),0) AS score_rate
       FROM monthly_standings GROUP BY month, group_name, deck_id""",
    """CREATE VIEW IF NOT EXISTS monthly_card_stats AS
       WITH slots AS (
           SELECT submission_id, card_1 AS card_id FROM monthly_submissions
           UNION ALL SELECT submission_id, card_2 FROM monthly_submissions
           UNION ALL SELECT submission_id, card_3 FROM monthly_submissions
       ), copies AS (
           SELECT submission_id, card_id, count(*) AS copies
           FROM slots GROUP BY submission_id, card_id
       )
       SELECT month || '|' || group_name || '|' || card_id AS stat_id,
              month, group_name, card_id,
              (SELECT min(card_name) FROM cards c WHERE c.card_id = copies.card_id) AS card_name,
              count(*) AS submissions, sum(copies) AS copies,
              sum(games) AS games, sum(points) AS points,
              sum(points)/nullif(sum(games),0) AS score_rate
       FROM monthly_standings JOIN copies USING (submission_id)
       GROUP BY month, group_name, card_id""",
)


def read_csv(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames is None or set(reader.fieldnames) != set(fields) or len(reader.fieldnames) != len(fields):
            raise ValueError(f"{path}: expected columns {', '.join(fields)}")
        rows = []
        for row in reader:
            if None in row or any(not value or not value.strip() for value in row.values()):
                raise ValueError(f"{path}:{reader.line_num}: missing or extra field")
            rows.append(tuple(row[field].strip() for field in fields))
        return rows


def normal(value):
    return value.casefold()


def parse_inputs(submissions, results, adjustments):
    roster = {}
    groups = defaultdict(set)
    months = {row[0] for row in submissions + results + adjustments}
    if len(months) != 1 or not submissions:
        raise ValueError("Supply submissions and results for exactly one month.")
    month = months.pop()
    parsed = date.fromisoformat(month)
    if parsed.isoformat() != month or parsed.day != 1:
        raise ValueError("Use YYYY-MM-01 for the month.")
    for _, group, username, *cards in submissions:
        if group.split()[0] not in CURRENT_K or "|" in group:
            raise ValueError(f"Unknown or invalid group: {group}")
        key = normal(username)
        if key in roster:
            raise ValueError(f"Duplicate submission for {username}")
        roster[key] = (group, username, cards)
        groups[group].add(key)
    scores = {}
    for _, group, on_play, on_draw, value in results:
        key = (group, normal(on_play), normal(on_draw))
        score = float(value)
        if score not in SCORES or key in scores:
            raise ValueError(f"Invalid or duplicate result for {on_play} vs {on_draw} in {group}")
        scores[key] = score
    required = {(group, p, q) for group, players in groups.items() for p, q in permutations(players, 2)}
    missing, extra = required - scores.keys(), scores.keys() - required
    if missing or extra:
        raise ValueError(
            f"Results must cover both play orders for every pairing in each group. "
            f"Missing {len(missing)} (example: {min(missing) if missing else 'none'}). "
            f"Extra {len(extra)} (example: {min(extra) if extra else 'none'})."
        )
    changes = {}
    for _, username, value in adjustments:
        key = normal(username)
        amount = float(value)
        if key in changes or not math.isfinite(amount):
            raise ValueError(f"Invalid or duplicate Elo adjustment for {username}")
        changes[key] = amount
    return month, roster, scores, changes


def assigner(db):
    high = {}
    for kind, column in {"player": "Player ID", "card": "Card ID", "deck": "Deck ID1",
                         "match": "Match ID"}.items():
        historical = db.execute(f'SELECT max("{column}") FROM games_extract').fetchone()[0]
        reserved = db.execute(
            "SELECT max(assigned_id) FROM monthly_ids WHERE kind = ?", (kind,)
        ).fetchone()[0]
        high[kind] = max(historical or 0, reserved or 0)

    def assign(kind, key):
        existing = db.execute(
            "SELECT assigned_id FROM monthly_ids WHERE kind = ? AND input_key = ?", (kind, key)
        ).fetchone()
        if existing:
            return existing[0]
        high[kind] += 1
        db.execute("INSERT INTO monthly_ids VALUES (?, ?, ?)", (kind, key, high[kind]))
        return high[kind]

    return assign


def unique_id(index, key, label):
    ids = index.get(key, set())
    if len(ids) > 1:
        raise ValueError(f"Ambiguous {label}. Use an explicit existing ID.")
    return next(iter(ids), None)


def catalogs(db):
    players = defaultdict(set)
    for player, name in db.execute("""
        SELECT player_id, username FROM players
        UNION SELECT player_id, username FROM monthly_submissions
    """):
        players[normal(name)].add(player)
    for player in {player for ids in players.values() for player in ids}:
        players[f"id:{player}"].add(player)
    cards = defaultdict(set)
    card_info = {}
    for card, name, image, url, banned in db.execute(
        "SELECT card_id, card_name, image_url, scryfall_url, banned FROM cards ORDER BY card_id"
    ):
        card_info[card] = (name, image, url, banned)
        cards[normal(name)].add(card)
        cards[f"id:{card}"].add(card)
        for text in (image or "", url or ""):
            found = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", text, re.I)
            if found:
                cards[normal(found[0])].add(card)
    decks = {}
    deck_lists = {}
    for deck, decklist in db.execute("SELECT deck_id, decklist FROM decks ORDER BY deck_id"):
        deck_lists[deck] = decklist
        names = [normal(name.strip()) for name in decklist.split(" | ")] if decklist else []
        if len(names) == 3:
            decks.setdefault(tuple(sorted(names)), deck)
    return players, cards, card_info, decks, deck_lists


def add_month(db, inputs, replace):
    month, roster, results, adjustments = inputs
    db.execute("BEGIN IMMEDIATE")
    for statement in SCHEMA:
        db.execute(statement)
    old = db.execute("SELECT 1 FROM monthly_imports WHERE month = ?", (month,)).fetchone()
    snapshot = db.execute(
        'SELECT max("Date1") FROM games_extract WHERE "Player Elo" IS NOT NULL'
    ).fetchone()[0]
    if snapshot is None or month <= snapshot:
        raise ValueError(f"Month must follow the published snapshot ({snapshot}).")
    if old and not replace:
        raise ValueError(f"{month} was already imported. Use --replace to apply the full revised month.")
    assign = assigner(db)
    players, cards, card_info, decks, deck_lists = catalogs(db)
    published_names = dict(db.execute(
        "SELECT player_id, username FROM players WHERE current_elo IS NOT NULL"
    ))
    local_names = dict(db.execute(
        "SELECT player_id, min(username) FROM monthly_submissions GROUP BY player_id"
    ))
    known = set(published_names) | set(local_names)
    for player in roster:
        existing_id = unique_id(players, player, f"player name {player!r}")
        if existing_id is None:
            if player.startswith("id:"):
                raise ValueError(f"Unrecognized player reference: {player}")
            existing_id = assign("player", player)
            players[player].add(existing_id)
    entries = {}
    assigned_players = set()
    for key, (group, username, names) in sorted(roster.items()):
        player = unique_id(players, key, f"player name {username!r}")
        if player in assigned_players:
            raise ValueError(f"Multiple submissions resolve to player ID {player}")
        assigned_players.add(player)
        username = published_names.get(player, local_names.get(player, username))
        card_ids = []
        for name in names:
            card_key = normal(name)
            card = unique_id(cards, card_key, f"card name {name!r}")
            if card is None:
                if "|" in name or card_key.startswith("id:") or re.fullmatch(
                    r"[0-9a-f-]{36}", card_key
                ):
                    raise ValueError(f"Unrecognized card reference: {name!r}")
                card = assign("card", card_key)
                cards[card_key].add(card)
                card_info[card] = (name, None, None, None)
            card_ids.append(card)
        canonical = [card_info[card][0] for card in card_ids]
        deck_key = tuple(sorted(map(normal, canonical)))
        if deck_key not in decks:
            decks[deck_key] = assign("deck", json.dumps(deck_key))
            deck_lists[decks[deck_key]] = " | ".join(sorted(canonical, key=normal))
        deck = decks[deck_key]
        entries[key] = (player, username, deck, f"monthly|{month}|{player}", group, card_ids)

    if old:
        db.execute('DELETE FROM games_extract WHERE "Date1" = ?', (month,))
        db.execute("DELETE FROM monthly_submissions WHERE month = ?", (month,))
        db.execute("DELETE FROM monthly_adjustments WHERE month = ?", (month,))
    else:
        db.execute("INSERT INTO monthly_imports VALUES (?)", (month,))
    for player, username, deck, submission, group, card_ids in entries.values():
        db.execute("INSERT INTO monthly_submissions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (month, group, player, username, submission, deck, *card_ids))
        decklist = deck_lists[deck]
        for card in sorted(set(card_ids)):
            name, image, url, banned = card_info[card]
            db.execute('''INSERT INTO games_extract (
                "Date1", "Deck ID1", "List1", "Deck ID", "Card ID1", "Card Name1",
                "List", "Card ID", "Card Name", "Image", "Scryfall", "Banned"
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                       (month, deck, decklist, deck, card, name, decklist,
                        card, name, image, url, banned))
        if player not in published_names:
            db.execute('INSERT INTO games_extract ("Date1", "Player ID", "Username") VALUES (?, ?, ?)',
                       (month, player, username))
    for key, amount in adjustments.items():
        player = unique_id(players, key, f"player name {key!r}")
        if player is None or (player not in known and key not in entries):
            raise ValueError(f"Elo adjustment refers to an unknown player: {key}")
        db.execute("INSERT INTO monthly_adjustments VALUES (?, ?, ?)", (month, player, amount))
    for (group, first, second), score in sorted(results.items()):
        p, p_name, p_deck, p_submission, _, _ = entries[first]
        q, q_name, q_deck, q_submission, _, _ = entries[second]
        match = assign("match", f"{month}|{group}|{p}|{q}")
        for order, player, player_name, deck, submission, opponent, opponent_name, opp_deck, value in (
            (1, p, p_name, p_deck, p_submission, q, q_name, q_deck, score),
            (2, q, q_name, q_deck, q_submission, p, p_name, p_deck, 1 - score),
        ):
            db.execute('''INSERT INTO games_extract (
                "Game ID", "Submission ID", "Group", "Date1", "Username2", "Opponent",
                "Player ID2", "Opponent ID", "Deck 1 ID", "Deck 2 ID", "Match ID",
                "P1 P2", "Score", "Decklist", "Opponent Decklist"
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                       (f"monthly|{match}|{order}", submission, group, month, player_name,
                        opponent_name, player, opponent, deck, opp_deck, match, order, value,
                        deck_lists[deck], deck_lists[opp_deck]))
    return rebuild(db)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("submissions", type=Path)
    parser.add_argument("results", type=Path)
    parser.add_argument("--adjustments", type=Path, help="Optional manual Elo adjustments CSV.")
    parser.add_argument("--replace", action="store_true", help="Replace a previously imported month.")
    args = parser.parse_args()
    try:
        inputs = parse_inputs(read_csv(args.submissions, SUBMISSIONS),
                              read_csv(args.results, RESULTS),
                              read_csv(args.adjustments, ADJUSTMENTS) if args.adjustments else [])
        uri = args.database.resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db, db:
            games, players = add_month(db, inputs, args.replace)
        print(f"Imported {inputs[0]}: {len(inputs[1])} submissions, {len(inputs[2])} games. "
              f"Replayed {games:,} games for {players:,} players.")
    except (OSError, csv.Error, sqlite3.Error, ValueError, KeyError, OverflowError) as error:
        parser.exit(1, f"Import error: {error}\n")
