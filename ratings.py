"""Replay monthly 3 Card Blind Elo or correct both scores for one game."""
import argparse
from collections import defaultdict
from contextlib import closing
from itertools import groupby
import math
from pathlib import Path
import sqlite3

K_CHANGE = "2025-01-01"
CURRENT_K = {"Novice": 10, "Aspirant": 10, "Contender": 7.5, "Exemplar": 5}
SCORES = (0.0, 0.5, 1.0)


def k_factor(date, group):
    current = CURRENT_K[group.split()[0]]
    return 10 if date < K_CHANGE else current


def expected(rating, opponent):
    exponent = (opponent - rating) / 400
    if exponent > 0:
        inverse = 10 ** -exponent
        return inverse / (1 + inverse)
    return 1 / (1 + 10 ** exponent)


def replay(db):
    games = db.execute("""
        SELECT date, group_name, match_id,
               CASE WHEN play_order = 1 THEN player_id ELSE opponent_id END AS on_play,
               CASE WHEN play_order = 2 THEN player_id ELSE opponent_id END AS on_draw,
               play_order, game_id, username, score, player_elo, elo_change
        FROM games WHERE player_elo IS NOT NULL
        ORDER BY date, group_name, match_id, on_play, on_draw, play_order
    """)
    calculated = {}
    source_after = {}
    names = {}
    history = []
    game_count = 0
    for date, month in groupby(games, key=lambda row: row[0]):
        source_start = {}
        source_delta = defaultdict(float)
        starting = {}
        deltas = defaultdict(float)
        counts = defaultdict(int)
        for (_, league, match_id, on_play, on_draw), rows in groupby(
            month, key=lambda row: row[:5]
        ):
            pair = list(rows)
            if len(pair) != 2 or [row[5] for row in pair] != [1, 2]:
                raise ValueError(f"{date} {league} match {match_id} has unmatched game records.")
            first, second = pair
            if first[8] not in SCORES or second[8] != 1 - first[8]:
                raise ValueError(
                    f"Game {first[6]} and its counterpart have inconsistent scores. "
                    "Use set-score to update both perspectives."
                )
            for player, row in zip((on_play, on_draw), pair):
                name, original_elo, original_change = row[7], row[9], row[10]
                if player not in starting:
                    source_start[player] = original_elo
                    adjustment = original_elo - source_after.get(player, 1500.0)
                    starting[player] = calculated.get(player, 1500.0) + adjustment
                elif not math.isclose(source_start[player], original_elo, abs_tol=1e-7):
                    raise ValueError(f"Different monthly starting ratings for player {player} on {date}.")
                names[player] = name
                source_delta[player] += original_change
            if on_play != on_draw:
                change = k_factor(date, league) * (
                    first[8] - expected(starting[on_play], starting[on_draw])
                )
                deltas[on_play] += change
                deltas[on_draw] -= change
                counts[on_play] += 1
                counts[on_draw] += 1
                game_count += 1
        for player, before in starting.items():
            adjustment = source_start[player] - source_after.get(player, 1500.0)
            after = before + deltas[player]
            history.append((player, date, names[player], before, deltas[player],
                            adjustment, after, counts[player]))
            calculated[player] = after
            source_after[player] = source_start[player] + source_delta[player]

    published = {
        player: (name, elo, title, last_date, bank or 0)
        for player, name, elo, title, last_date, bank in db.execute(
            "SELECT player_id, username, current_elo, title, max_date, decay_bank "
            "FROM players WHERE current_elo IS NOT NULL"
        )
    }
    differences = {
        player: calculated[player] - source_after[player] for player in calculated
    }
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'monthly_imports'").fetchone():
        local, leaderboard, count = replay_imports(
            db, published, differences, source_after
        )
        return history + local, leaderboard, game_count + count
    leaderboard = [
        (player, name, elo, elo + differences.get(player, 0), differences.get(player, 0))
        for player, (name, elo, _, _, _) in published.items()
    ]
    return history, leaderboard, game_count


def month_number(date):
    return int(date[:4]) * 12 + int(date[5:7])


def replay_imports(db, published, differences, source_after):
    snapshot_date = db.execute(
        'SELECT max("Date1") FROM games_extract WHERE "Player Elo" IS NOT NULL'
    ).fetchone()[0]
    snapshot_month = month_number(snapshot_date)
    names = {}
    earned = {}
    last_play = {}
    titles = {}
    banks = {}
    for player, (name, elo, title, last_date, bank) in published.items():
        names[player] = name
        # At the published floor, the decay bank can exceed the restored rating.
        restored = source_after.get(player, bank) if elo == 0 and bank else elo + bank
        earned[player] = restored + differences.get(player, 0)
        last_play[player] = month_number(last_date or snapshot_date)
        titles[player] = title
        banks[player] = bank

    history = []
    game_count = 0
    previous_month = snapshot_month
    for (date,) in db.execute("SELECT month FROM monthly_imports ORDER BY month"):
        month = month_number(date)
        roster = {player: (name, group) for player, name, group in db.execute(
            "SELECT player_id, username, group_name FROM monthly_submissions WHERE month = ?",
            (date,),
        )}
        adjustments = dict(db.execute(
            "SELECT player_id, amount FROM monthly_adjustments WHERE month = ?", (date,)
        ))
        for player, (name, group) in roster.items():
            names[player] = name
            earned.setdefault(player, 1500.0)
            last_play[player] = month
            titles[player] = group.split()[0]
            banks[player] = 0
        unknown = adjustments.keys() - earned.keys()
        if unknown:
            raise ValueError(f"{date}: Elo adjustments precede registration for: {sorted(unknown)}.")
        played = defaultdict(int)
        deltas = defaultdict(float)
        for player in earned:
            if player not in roster:
                grace = 0 if titles[player] == "Exemplar" else 1
                missed = max(0, month - last_play[player] - grace)
                prior = max(0, previous_month - last_play[player] - grace)
                banks[player] += 100 * (missed - prior)
            earned[player] += adjustments.get(player, 0)
        games = db.execute("""
            SELECT "Match ID", "P1 P2", "Game ID", "Player ID2", "Opponent ID", "Group", "Score"
            FROM games_extract WHERE "Date1" = ? AND "Game ID" IS NOT NULL
            GROUP BY "Match ID", "P1 P2", "Game ID", "Player ID2", "Opponent ID", "Group", "Score"
            ORDER BY "Match ID", "P1 P2"
        """, (date,))
        for match, rows in groupby(games, key=lambda row: row[0]):
            pair = list(rows)
            if len(pair) != 2 or [row[1] for row in pair] != [1, 2]:
                raise ValueError(f"{date} match {match} has unmatched game records.")
            _, _, game_id, player, opponent, group, score = pair[0]
            if score not in SCORES or pair[1][6] != 1 - score:
                raise ValueError(f"Game {game_id} has inconsistent scores. Use set-score.")
            change = k_factor(date, group) * (score - expected(earned[player], earned[opponent]))
            deltas[player] += change
            deltas[opponent] -= change
            played[player] += 1
            played[opponent] += 1
            game_count += 1
        for player in roster.keys() | adjustments.keys():
            start = earned[player]
            earned[player] += deltas[player]
            history.append((player, date, names[player], start, deltas[player],
                            adjustments.get(player, 0), earned[player], played[player]))
        previous_month = month

    leaderboard = []
    for player, elo in earned.items():
        snapshot = published[player][1] if player in published else None
        current = max(0, elo - banks[player])
        difference = current - snapshot if snapshot is not None else None
        leaderboard.append((player, names[player], snapshot, current, difference))
    return history, leaderboard, game_count


def rebuild(db):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    history, leaderboard, game_count = replay(db)
    db.execute("""CREATE TABLE IF NOT EXISTS calculated_elo_history (
        player_id INTEGER, date TEXT, username TEXT, elo_before REAL, game_change REAL,
        historical_adjustment REAL, elo_after REAL, games INTEGER, PRIMARY KEY(player_id, date)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS calculated_ratings (
        player_id INTEGER PRIMARY KEY, username TEXT, published_elo REAL,
        current_elo REAL, difference REAL, rank INTEGER
    )""")
    db.execute("DELETE FROM calculated_elo_history")
    db.execute("DELETE FROM calculated_ratings")
    db.executemany("INSERT INTO calculated_elo_history VALUES (?, ?, ?, ?, ?, ?, ?, ?)", history)
    ordered = sorted(leaderboard, key=lambda row: (-round(row[3], 8), row[0]))
    rank = 0
    previous = None
    for i, row in enumerate(ordered, 1):
        rating = round(row[3], 8)
        if rating != previous:
            rank = i
            previous = rating
        db.execute("INSERT INTO calculated_ratings VALUES (?, ?, ?, ?, ?, ?)", (*row, rank))
    return game_count, len(leaderboard)


def set_score(db, game_id, score):
    db.execute("BEGIN IMMEDIATE")
    records = db.execute(
        """SELECT DISTINCT "Date1", "Group", "Match ID", "Player ID2", "Opponent ID", "P1 P2"
           FROM games_extract WHERE "Game ID" = ?""",
        (game_id,),
    ).fetchall()
    if len(records) != 1:
        raise ValueError("Expected one game with that ID.")
    date, group, match_id, player, opponent, order = records[0]
    if player == opponent:
        raise ValueError("A self-pairing has no Elo impact.")
    counterparts = db.execute(
        """SELECT DISTINCT "Game ID" FROM games_extract
           WHERE "Match ID" = ? AND "Date1" = ? AND "Group" = ?
             AND "Player ID2" = ? AND "Opponent ID" = ? AND "P1 P2" = ?""",
        (match_id, date, group, opponent, player, 3 - order),
    ).fetchall()
    if len(counterparts) != 1:
        raise ValueError("Expected one reciprocal game record.")
    other = counterparts[0][0]
    db.executemany('UPDATE games_extract SET "Score" = ? WHERE "Game ID" = ?',
                   [(score, game_id), (1 - score, other)])
    return other


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("rebuild", help="Replay results and refresh calculated ratings.")
    edit = commands.add_parser("set-score", help="Set one game's score and its reciprocal score.")
    edit.add_argument("game_id")
    edit.add_argument("score", type=float, choices=SCORES)
    args = parser.parse_args()
    try:
        uri = args.database.resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db, db:
            if args.command == "rebuild":
                games, players = rebuild(db)
                message = f"Replayed {games:,} games for a leaderboard of {players:,} players."
            else:
                other = set_score(db, args.game_id, args.score)
                message = f"Updated {args.game_id} and {other}. Run rebuild to refresh ratings."
        print(message)
    except (sqlite3.Error, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Ratings error: {error}\n")
