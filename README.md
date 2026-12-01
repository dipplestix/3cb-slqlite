# 3 Card Blind statistics database

This snapshot contains all rows and columns in the three extracts packaged with the public [3CardBlind Tableau workbook](https://public.tableau.com/workbooks/3CardBlind.twb). The same workbook powers Match History, Leaderboards, Player Profiles, Cards and Decks, and the Beta Helvault Ban List. Its original archive is included as `3CardBlind.twbx` for Tableau worksheet definitions, calculations, filters, and the original Hyper data.

| SQLite table | Rows | Columns |
| --- | ---: | ---: |
| `games_extract` | 1,400,573 | 46 |
| `match_writeups` | 1,616 | 6 |
| `ban_list` | 620 | 12 |

`source_tables` records Tableau source names, extract timestamps, and import row counts. Original column names and nulls are preserved. Dates and timestamps are stored as text. The full joined extract retains its repeated rows. The six views `games`, `decks`, `deck_cards`, `cards`, `players`, and `elo_transactions` show distinct records from the six original worksheet groups represented in the join. The public workbook does not contain the original, pre-join spreadsheets, so the views reflect only records present in the extract. Tableau dashboard calculations remain in the workbook.

## Query or edit with Python

Python 3.9+ includes SQLite support. Run these examples from the unzipped directory.

```python
import sqlite3
from contextlib import closing

with closing(sqlite3.connect("3cardblind.sqlite")) as db:
    print(db.execute(
        "SELECT match_id, username, opponent, score FROM games LIMIT 5"
    ).fetchall())

    # Replace these example values with the card and tier you intend to edit.
    with db:
        db.execute(
            'UPDATE ban_list SET "Tier" = ? WHERE rowid = ? AND "Card" = ?',
            ("Tier example", 1, "Card example"),
        )
```

Edit the base tables. The six views reflect those changes automatically. For edits in `games_extract`, use a source key that updates all copies of the intended row. For example, when correcting a score, filter by `"Game ID"` and confirm the matching records before committing.

## Generate CSS or CSV

```sh
python export_data.py 3cardblind.sqlite cards cards.css --key card_id --columns card_name banned
python export_data.py 3cardblind.sqlite games sample-games.csv --limit 100
python export_data.py 3cardblind.sqlite ban_list ban-list.csv
```

Omit `--limit` for every row. Use `--where COLUMN VALUE` to filter by exact value. Repeat the option to combine filters. Quote column names containing spaces when passing them to the shell. CSS keys must be unique in the export. Base tables default to SQLite `rowid` and CSS exports of views require an explicit `--key`.

CSS exports use one rule per row with custom properties for the selected columns. Add the corresponding attributes to your HTML and use the properties where needed.

```html
<link rel="stylesheet" href="cards.css">
<span data-3cb-table="cards" data-3cb-key="123" class="card"></span>
<style>
  .card::before { content: var(--3cb-card-name, ""); }
</style>
```

## Import a fresh snapshot

Only the importer needs the Tableau Hyper API package. Import to a new filename so the existing database and its edits are preserved.

```sh
python -m pip install tableauhyperapi
python import_tableau.py fresh.sqlite
python import_tableau.py from-archive.sqlite --workbook 3CardBlind.twbx
```

## Recalculate Elo after a score correction

Run these commands from the extracted folder. Replace the example game ID and score
with the correction you want. Scores are 0 for a loss, 0.5 for a draw, and 1 for a win.
The command updates both perspectives and all of their extract copies together.

```sh
python ratings.py 3cardblind.sqlite set-score '44774 | 1 | 3 | 1' 0.5
python ratings.py 3cardblind.sqlite rebuild
python export_data.py 3cardblind.sqlite calculated_ratings ratings.csv --key rank
python export_data.py 3cardblind.sqlite calculated_elo_history rating-history.csv --where username AurebeshX
```

To find a game ID, export `games` with `--where match_id 11` (replace 11 with
your match ID), and check the date, player and opponent for the record you want.
If you previously edited a single perspective in SQL, use `set-score` to correct
both before rebuilding.

The replay uses the standard 400-point Elo formula and a fixed starting rating
for each player in each monthly round. K was 10 across the historical divisions
through December 2024. Starting January 2025 it is 10 for Novice and Aspirant,
7.5 for Contender, and 5 for Exemplar. These dates were checked against
published per-game deltas. The replay combines the two perspectives into one game and excludes self-pairings.

The calculator carries forward historical non-game adjustments inferred from
the published snapshot, including adjustments between a player's final game
and the published leaderboard. This gives a projected leaderboard for score
corrections within that history. The projected ratings use those same adjustments, so changes to attendance
or penalty rules require a new set of adjustments. The
`calculated_ratings` and `calculated_elo_history` tables are rebuilt from scratch
on each run. The published Elo columns remain available for comparison.

## Add a new month from CSV

Run the monthly importer on a SQLite database made by the Tableau importer.
The example CSVs in `example/` are fictional. Use an existing copy of the
database to try them, or substitute your real CSVs to add a real month.

```sh
python import_month.py 3cardblind.sqlite example/submissions.csv example/results.csv
```

- **Submissions** uses `month,group,username,card_1,card_2,card_3`. Use the
  first of the month (for example `2026-12-01`), the exact group label (such as
  `Contender I`), and one submission per player. Keep repeated cards in their
  individual slots. Use canonical card names, `id:123` for a known SQLite card
  ID, or an already cataloged Scryfall printing UUID. New card names get IDs
  with blank metadata. The importer does not check card legality.
- **Results** uses `month,group,on_play,on_draw,on_play_score`. Use the same
  player references used in submissions, with one row for each play order
  against every other player in the group. Enter 1 for an on-play win, 0.5
  for a draw, and 0 for an on-play loss. A one-player group has no results.
- **Player references** are case-insensitive usernames or `id:123` for an
  existing player. Unrecognized usernames get new IDs and start at 1500. Use
  the established username or ID for someone who has changed their name.
- **Optional adjustments** uses `month,username,elo_adjustment`. Supply it with
  `--adjustments adjustments.csv`. Amounts are signed and applied before
  games. Enter forfeits as scores and record any separate Elo penalty here.

The importer writes the month and recalculates Elo in a single transaction.
To revise a month you imported, send the complete revised files with
`--replace`. That replaces the month's roster, results and manual adjustments,
including any earlier score corrections to the month. IDs are reused for
unchanged entities and games. For a single result correction, use
`ratings.py set-score` followed by `ratings.py rebuild`. The monthly importer
accepts months after the last published game in the snapshot.

New submissions appear through `games`, `players`, `decks`, `deck_cards`,
and `cards`. Use `calculated_ratings` for updated Elo and rankings and
`calculated_elo_history` for the replay. For added months, the replay applies
100 Elo of inactivity decay per missed month beyond one grace month, with no
grace month for Exemplar, floors displayed Elo at zero, and restores banked Elo
when a player returns. It seeds this calculation from Tableau's published
ratings, last participation dates and decay banks. Imported-month history
shows the rating used for play, including any manual adjustment. Published
Elo fields and transaction history continue to show the original snapshot.

```sh
python export_data.py 3cardblind.sqlite monthly_standings standings.css --key username --columns games score_rate --where month 2026-12-01
python export_data.py 3cardblind.sqlite monthly_deck_stats deck-stats.csv --where month 2026-12-01
python export_data.py 3cardblind.sqlite monthly_card_stats card-stats.csv --where month 2026-12-01
python export_data.py 3cardblind.sqlite calculated_ratings ratings.csv --key rank
```

Deck and card performance is calculated from player-perspective scores. A deck
containing two copies of a card contributes twice to that card's copy count
and once to its submission and performance totals.

## Download the database

Download `3cardblind-database.zip` from [the repository's ZIP download](https://github.com/dipplestix/3cb-slqlite/raw/refs/heads/master/3cardblind-database.zip). The archive includes the SQLite snapshot, original Tableau workbook, Python tools, and examples.

## Card ban flags

`cards.css` exports `cards.banned`. The default comes from the Tableau card
extract's `games_extract."Banned"` column. The separate `ban_list` table
contains the Beta Helvault ban history. Check the [published main banlist](https://www.3cardblind.com/format-info/banlist)
for current rules.

The bundled database includes a `card_ban_overrides` table. Its Daze override
sets the exported flag to 0 and keeps the Tableau value intact in
`games_extract`. The overrides are maintained manually. To install the
table and Daze correction after importing a fresh snapshot, run this from
the extracted folder with your database name:

```sh
python -c "import sqlite3; from pathlib import Path; db = sqlite3.connect('3cardblind.sqlite'); db.executescript(Path('card_ban_overrides.sql').read_text()); db.close()"
python export_data.py 3cardblind.sqlite cards cards.css --key card_id --columns card_name banned
```
