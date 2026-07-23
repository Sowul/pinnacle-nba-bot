from __future__ import annotations

import re
import tempfile
import time
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from nba_pipeline.lake import (
    PARQUET_COMPRESSION,
    _load_current,
    _quote_path,
    check_lake,
    parquet_compressions,
    rebuild_lake,
)
from nba_pipeline.models import PipelineError, league_date
from nba_pipeline.sources import FetchResult, collect_raw_date, discover_snapshots, fetch_url

DEFAULT_DELAY_SECONDS = 3.1
_SOURCES = ("espn", "bref")
_UNRESOLVED_STATUSES = ("scheduled", "in_progress", "postponed")


def season_bounds(value: str) -> tuple[date, date]:
    match = re.fullmatch(r"(\d{4})-(\d{2})", value)
    if match is None:
        raise ValueError("season must use YYYY-YY")
    start_year = int(match.group(1))
    if int(match.group(2)) != (start_year + 1) % 100:
        raise ValueError(f"season {value!r} is not consecutive")
    return date(start_year, 10, 1), date(start_year + 1, 6, 30)


def date_range(start: date, end: date) -> list[date]:
    if end < start:
        raise ValueError("end date must not precede start date")
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def collect_dates(
    data_dir: Path,
    requested_dates: Iterable[date],
    *,
    refresh: bool,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
    fetcher: Callable[..., FetchResult] = fetch_url,
    sleeper: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    if delay_seconds < 0:
        raise ValueError("delay seconds must not be negative")
    existing = {
        (snapshot.source, snapshot.requested_date) for snapshot in discover_snapshots(data_dir)
    }
    collected_snapshots = 0
    fetched_dates = []
    skipped_dates = []
    network_batches = 0
    for requested_date in sorted(set(requested_dates)):
        sources = (
            _SOURCES
            if refresh
            else tuple(source for source in _SOURCES if (source, requested_date) not in existing)
        )
        if not sources:
            skipped_dates.append(requested_date.isoformat())
            if progress is not None:
                progress(f"{requested_date}: already complete")
            continue
        if network_batches:
            sleeper(delay_seconds)
        if progress is not None:
            progress(f"{requested_date}: collecting {', '.join(sources)}")
        snapshots = collect_raw_date(
            data_dir,
            requested_date,
            sources=sources,
            fetcher=fetcher,
        )
        network_batches += 1
        fetched_dates.append(requested_date.isoformat())
        for snapshot in snapshots:
            existing.add((snapshot.source, requested_date))
            collected_snapshots += 1
    return {
        "collected_snapshots": collected_snapshots,
        "fetched_dates": fetched_dates,
        "skipped_dates": skipped_dates,
    }


def backfill_lake(
    data_dir: Path,
    start: date,
    end: date,
    *,
    refresh: bool = False,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
    fetcher: Callable[..., FetchResult] = fetch_url,
    sleeper: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    collection = collect_dates(
        data_dir,
        date_range(start, end),
        refresh=refresh,
        delay_seconds=delay_seconds,
        fetcher=fetcher,
        sleeper=sleeper,
        progress=progress,
    )
    rebuilt = rebuild_lake(data_dir)
    checked = check_lake(data_dir)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "refresh": refresh,
        **collection,
        **checked,
        "build_id": rebuilt["build_id"],
    }


def _atomic_coverage_parquet(
    connection: duckdb.DuckDBPyConnection,
    query: str,
    output: Path,
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".coverage-", dir=output.parent) as directory:
        temporary = Path(directory) / output.name
        connection.execute(
            f"""
            COPY ({query}) TO '{_quote_path(temporary)}'
            (FORMAT PARQUET, COMPRESSION {PARQUET_COMPRESSION})
            """
        )
        temporary.replace(output)


def write_coverage(data_dir: Path, season: str) -> dict[str, Any]:
    start, end = season_bounds(season)
    check_lake(data_dir)
    _, build_dir = _load_current(data_dir)
    snapshots = [
        snapshot
        for snapshot in discover_snapshots(data_dir)
        if start <= snapshot.requested_date <= end
    ]
    connection = duckdb.connect(":memory:")
    connection.execute("SET TimeZone = 'UTC'")
    try:
        connection.execute(
            """
            CREATE TABLE raw_snapshots (
                source VARCHAR NOT NULL,
                requested_date DATE NOT NULL,
                sha256 VARCHAR NOT NULL
            )
            """
        )
        if snapshots:
            connection.executemany(
                "INSERT INTO raw_snapshots VALUES (?, ?, ?)",
                [
                    (snapshot.source, snapshot.requested_date, snapshot.sha256)
                    for snapshot in snapshots
                ],
            )
        for table in ("games", "source_games", "quality_issues"):
            path = build_dir / f"{table}.parquet"
            connection.execute(
                f"CREATE VIEW {table} AS SELECT * FROM read_parquet('{_quote_path(path)}')"
            )
        query = f"""
            WITH dates AS (
                SELECT CAST(value AS DATE) AS game_date
                FROM generate_series(
                    DATE '{start.isoformat()}',
                    DATE '{end.isoformat()}',
                    INTERVAL 1 DAY
                ) AS series(value)
            ),
            raw AS (
                SELECT
                    requested_date AS game_date,
                    count(*) FILTER (WHERE source = 'espn') AS espn_snapshots,
                    count(*) FILTER (WHERE source = 'bref') AS bref_snapshots
                FROM raw_snapshots
                GROUP BY requested_date
            ),
            canonical AS (
                SELECT
                    game_date,
                    count(*) AS canonical_games,
                    count(*) FILTER (WHERE season_phase = 'preseason') AS preseason_games,
                    count(*) FILTER (WHERE season_phase = 'regular') AS regular_games,
                    count(*) FILTER (WHERE season_phase = 'play_in') AS play_in_games,
                    count(*) FILTER (WHERE season_phase = 'playoffs') AS playoff_games,
                    count(*) FILTER (WHERE is_standings_game) AS standings_games,
                    count(*) FILTER (
                        WHERE season_phase = 'regular' AND NOT is_standings_game
                    ) AS non_standings_regular_games,
                    count(*) FILTER (
                        WHERE status IN ('scheduled', 'in_progress', 'postponed')
                    ) AS unresolved_games
                FROM games
                WHERE season_id = '{season}'
                GROUP BY game_date
            ),
            observations AS (
                SELECT
                    game_date,
                    count(DISTINCT source_event_id) FILTER (
                        WHERE source = 'espn'
                    ) AS espn_events,
                    count(DISTINCT source_event_id) FILTER (
                        WHERE source = 'bref'
                    ) AS bref_events
                FROM source_games
                WHERE game_date BETWEEN DATE '{start.isoformat()}' AND DATE '{end.isoformat()}'
                GROUP BY game_date
            ),
            issues AS (
                SELECT
                    games.game_date,
                    count(*) FILTER (WHERE quality_issues.severity = 'ERROR') AS quality_errors,
                    count(*) FILTER (WHERE quality_issues.severity = 'WARN') AS quality_warnings
                FROM quality_issues
                JOIN games USING (game_id)
                WHERE games.season_id = '{season}'
                GROUP BY games.game_date
            )
            SELECT
                dates.game_date,
                coalesce(raw.espn_snapshots, 0)::INTEGER AS espn_snapshots,
                coalesce(raw.bref_snapshots, 0)::INTEGER AS bref_snapshots,
                (
                    coalesce(raw.espn_snapshots, 0) > 0
                    AND coalesce(raw.bref_snapshots, 0) > 0
                ) AS sources_complete,
                coalesce(observations.espn_events, 0)::INTEGER AS espn_events,
                coalesce(observations.bref_events, 0)::INTEGER AS bref_events,
                coalesce(canonical.canonical_games, 0)::INTEGER AS canonical_games,
                coalesce(canonical.preseason_games, 0)::INTEGER AS preseason_games,
                coalesce(canonical.regular_games, 0)::INTEGER AS regular_games,
                coalesce(canonical.play_in_games, 0)::INTEGER AS play_in_games,
                coalesce(canonical.playoff_games, 0)::INTEGER AS playoff_games,
                coalesce(canonical.standings_games, 0)::INTEGER AS standings_games,
                coalesce(
                    canonical.non_standings_regular_games, 0
                )::INTEGER AS non_standings_regular_games,
                coalesce(canonical.unresolved_games, 0)::INTEGER AS unresolved_games,
                coalesce(issues.quality_errors, 0)::INTEGER AS quality_errors,
                coalesce(issues.quality_warnings, 0)::INTEGER AS quality_warnings
            FROM dates
            LEFT JOIN raw USING (game_date)
            LEFT JOIN observations USING (game_date)
            LEFT JOIN canonical USING (game_date)
            LEFT JOIN issues USING (game_date)
            ORDER BY dates.game_date
        """
        output = data_dir / "reports" / "coverage" / f"{season}.parquet"
        _atomic_coverage_parquet(connection, query, output)
        compressions = parquet_compressions(connection, output)
        if compressions != {PARQUET_COMPRESSION}:
            raise PipelineError(f"Coverage report uses Parquet compression {sorted(compressions)}")
        totals = connection.execute(
            """
            SELECT
                count(*) AS calendar_dates,
                count(*) FILTER (WHERE NOT sources_complete) AS incomplete_source_dates,
                sum(canonical_games) AS canonical_games,
                sum(preseason_games) AS preseason_games,
                sum(regular_games) AS regular_games,
                sum(play_in_games) AS play_in_games,
                sum(playoff_games) AS playoff_games,
                sum(standings_games) AS standings_games,
                sum(non_standings_regular_games) AS non_standings_regular_games,
                sum(unresolved_games) AS unresolved_games,
                sum(quality_errors) AS dated_quality_errors,
                sum(quality_warnings) AS dated_quality_warnings
            FROM read_parquet(?)
            """,
            [str(output)],
        ).fetchone()
        if totals is None:
            raise PipelineError(f"Coverage report is empty: {output}")
        columns = [str(item[0]) for item in connection.description]
        summary = dict(zip(columns, totals, strict=True))
        missing_dates = [
            row[0].isoformat()
            for row in connection.execute(
                """
                SELECT game_date FROM read_parquet(?)
                WHERE NOT sources_complete
                ORDER BY game_date
                """,
                [str(output)],
            ).fetchall()
        ]
        issue_counts = {
            str(code): int(count)
            for code, count in connection.execute(
                """
                SELECT quality_issues.issue_code, count(*)
                FROM quality_issues
                JOIN games USING (game_id)
                WHERE games.season_id = ?
                GROUP BY issue_code
                ORDER BY issue_code
                """,
                [season],
            ).fetchall()
        }
    finally:
        connection.close()
    return {
        "season": season,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "parquet_path": str(output.resolve()),
        "parquet_compression": PARQUET_COMPRESSION,
        "missing_source_dates": missing_dates,
        "quality_issue_counts": issue_counts,
        **{key: int(value or 0) for key, value in summary.items()},
    }


def daily_collection_dates(
    data_dir: Path,
    *,
    now_utc: datetime | None = None,
    correction_days: int = 3,
) -> list[date]:
    if correction_days < 0:
        raise ValueError("correction days must not be negative")
    current = (now_utc or datetime.now(UTC)).astimezone(UTC)
    today = league_date(current)
    dates = {today - timedelta(days=offset) for offset in range(correction_days + 1)}
    dates.add(today - timedelta(days=1))
    try:
        _, build_dir = _load_current(data_dir)
    except PipelineError:
        return sorted(dates)
    connection = duckdb.connect(":memory:")
    try:
        unresolved = connection.execute(
            """
            SELECT DISTINCT game_date
            FROM read_parquet(?)
            WHERE status IN (?, ?, ?)
            """,
            [
                str(build_dir / "games.parquet"),
                *_UNRESOLVED_STATUSES,
            ],
        ).fetchall()
    finally:
        connection.close()
    dates.update(row[0] for row in unresolved)
    return sorted(dates)


def daily_lake(
    data_dir: Path,
    *,
    correction_days: int = 3,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
    fetcher: Callable[..., FetchResult] = fetch_url,
    sleeper: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    requested_dates = daily_collection_dates(
        data_dir,
        correction_days=correction_days,
    )
    collection = collect_dates(
        data_dir,
        requested_dates,
        refresh=True,
        delay_seconds=delay_seconds,
        fetcher=fetcher,
        sleeper=sleeper,
        progress=progress,
    )
    rebuilt = rebuild_lake(data_dir)
    checked = check_lake(data_dir)
    return {
        "requested_dates": [item.isoformat() for item in requested_dates],
        "correction_days": correction_days,
        **collection,
        **checked,
        "build_id": rebuilt["build_id"],
    }
