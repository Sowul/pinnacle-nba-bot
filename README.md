# pinnacle-nba-bot

## Phase 1 data lake

The maintained code is a local, dual-source NBA schedule/results pipeline. It uses ESPN
as the canonical source and Basketball Reference as an independent identity/final-score
check. Raw responses are preserved under `data/raw`; validated, sorted Parquet relations
are published under `data/canonical`. DuckDB writes every derived Parquet with explicit
Zstandard compression and validates the codec from the file metadata.

Canonical games carry an ESPN-authoritative `season_phase`: `preseason`, `regular`,
`play_in`, or `playoffs`. Raw and canonical history retain every phase, but future
features, model training, signals, and bet execution must explicitly require
`season_phase = 'regular' AND is_standings_game`. The NBA Cup championship remains a
regular-season event in the lake but is correctly marked as not counting in standings.
ESPN replacement IDs are merged through its explicit `Rescheduled from` notes. All-Star
events and inactive non-NBA preseason opponents remain preserved raw but are not
canonicalized as NBA franchise games.

The historical and roster-aware rating direction is documented in
[the NBA Elo rebuild plan](docs/elo-rebuild-plan.md).

The project is pinned to standard CPython 3.14.6 and is managed only with
[uv](https://docs.astral.sh/uv/):

```powershell
uv python install 3.14.6
uv sync --locked
uv run python -m nba_pipeline collect --date 2025-10-21
uv run python -m nba_pipeline backfill --start 2024-10-01 --end 2025-06-30
uv run python -m nba_pipeline coverage --season 2024-25
uv run python -m nba_pipeline daily
uv run python -m nba_pipeline rebuild
uv run python -m nba_pipeline check
```

`backfill` is sequential and resumable: it skips source/date pairs already preserved
unless `--refresh` is supplied. Its 3.1-second default delay keeps Basketball Reference
below its published 20-request-per-minute limit. `daily` refreshes today, yesterday, the
Eastern-calendar correction window, and every unresolved canonical game date. Coverage
is written to `data/reports/coverage/<season>.parquet`.

Run the acceptance suite with:

```powershell
uv run ruff format --check .
uv run ruff check .
uv run pyrefly check
uv run pytest
```

The same locked checks run on Windows and Ubuntu in GitHub Actions.

The 2017 scripts and `requirements.txt` below remain as legacy evidence and are not part
of the uv environment.

Quick and dirty template for Pinnacle NBA bot using Google Spreadsheet as a database and running on Heroku Free.<br>
Since our beloved polish government banned so called gambling and I can't use Pinnacle anymore ;) (but rigged lotto lottery is perfectly legal even though your odds of winning it are almost non-existent) I've decided to dump the code. It worked pretty well in 2016-17 NBA season. Enjoy.<br>
 __Warning:__ I invested about 3 man-hours into this ugly-looking code. As you can see, it's full of comments and commented out blocks of code. I was "testing" it on the fly. And somehow it worked, even though it's awfully slow. Don't use it.<br>
 __Good advice:__ If you own a server, just rewrite these scripts - cron, at and sql database are so much easier to work with than Heroku.<br>
 __Disclaimer:__ I accepts no responsibility or liability for any losses which may be incurred by any person or persons using the whole or part of the contents of this software, i.e. don't blame me for lost money.<br>

## EDIT
I don't think it works anymore, because the code relies heavily on scraping basketball-reference.com for data and the site changed its layout quite significantly since I had been using this. Hopefully, the code could serve as a starting point for building a tool for executing your bets.

## Prerequisites
```
$ pip install -r requirements.txt
```
If you want to tweet your bets, you have to authorize tweepy, check this [link](https://tweepy.readthedocs.io/en/v3.5.0/auth_tutorial.html).
To access Google Sheets, first [obtain OAuth2 credentials from Google Developers Console](https://gspread.readthedocs.io/en/latest/oauth2.html).
To place bets, you need Pinnacle Sports account with available funds.
