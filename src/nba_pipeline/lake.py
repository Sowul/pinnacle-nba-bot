from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb

from nba_pipeline.models import (
    VALID_SEASON_PHASES,
    VALID_STATUSES,
    CanonicalGame,
    ParseError,
    PipelineError,
    QualityError,
    QualityIssue,
    SourceGame,
    SourceGameMap,
    canonical_game_id,
    season_id,
)
from nba_pipeline.sources import (
    BREF_PARSER_VERSION,
    ESPN_PARSER_VERSION,
    discover_snapshots,
    parse_snapshot,
)

PARQUET_COMPRESSION = "ZSTD"

_TABLE_FIELDS = {
    "source_games": [
        "source",
        "source_event_id",
        "source_snapshot_sha256",
        "source_record_locator",
        "parser_version",
        "retrieved_at_utc",
        "requested_date",
        "game_date",
        "rescheduled_from_date",
        "season_phase",
        "is_standings_game",
        "scheduled_start_utc",
        "time_precision",
        "source_status",
        "status",
        "home_source_team_id",
        "away_source_team_id",
        "home_source_team_name",
        "away_source_team_name",
        "home_franchise_id",
        "away_franchise_id",
        "home_score",
        "away_score",
    ],
    "games": [
        "game_id",
        "league",
        "season_id",
        "season_phase",
        "is_standings_game",
        "game_date",
        "scheduled_start_utc",
        "time_precision",
        "status",
        "home_franchise_id",
        "away_franchise_id",
        "home_score",
        "away_score",
        "primary_source_event_id",
    ],
    "source_game_map": [
        "source",
        "source_snapshot_sha256",
        "source_record_locator",
        "source_event_id",
        "game_id",
        "mapping_method",
    ],
    "quality_issues": [
        "severity",
        "issue_code",
        "game_id",
        "field_name",
        "left_source",
        "right_source",
        "left_value",
        "right_value",
        "left_snapshot_sha256",
        "right_snapshot_sha256",
        "message",
    ],
}

_TABLE_SCHEMAS = {
    "source_games": """
        source VARCHAR NOT NULL,
        source_event_id VARCHAR NOT NULL,
        source_snapshot_sha256 VARCHAR NOT NULL,
        source_record_locator VARCHAR NOT NULL,
        parser_version VARCHAR NOT NULL,
        retrieved_at_utc TIMESTAMPTZ NOT NULL,
        requested_date DATE NOT NULL,
        game_date DATE NOT NULL,
        rescheduled_from_date DATE,
        season_phase VARCHAR,
        is_standings_game BOOLEAN,
        scheduled_start_utc TIMESTAMPTZ,
        time_precision VARCHAR NOT NULL,
        source_status VARCHAR NOT NULL,
        status VARCHAR NOT NULL,
        home_source_team_id VARCHAR NOT NULL,
        away_source_team_id VARCHAR NOT NULL,
        home_source_team_name VARCHAR NOT NULL,
        away_source_team_name VARCHAR NOT NULL,
        home_franchise_id VARCHAR NOT NULL,
        away_franchise_id VARCHAR NOT NULL,
        home_score INTEGER,
        away_score INTEGER
    """,
    "games": """
        game_id VARCHAR NOT NULL,
        league VARCHAR NOT NULL,
        season_id VARCHAR NOT NULL,
        season_phase VARCHAR NOT NULL,
        is_standings_game BOOLEAN NOT NULL,
        game_date DATE NOT NULL,
        scheduled_start_utc TIMESTAMPTZ,
        time_precision VARCHAR NOT NULL,
        status VARCHAR NOT NULL,
        home_franchise_id VARCHAR NOT NULL,
        away_franchise_id VARCHAR NOT NULL,
        home_score INTEGER,
        away_score INTEGER,
        primary_source_event_id VARCHAR NOT NULL
    """,
    "source_game_map": """
        source VARCHAR NOT NULL,
        source_snapshot_sha256 VARCHAR NOT NULL,
        source_record_locator VARCHAR NOT NULL,
        source_event_id VARCHAR NOT NULL,
        game_id VARCHAR NOT NULL,
        mapping_method VARCHAR NOT NULL
    """,
    "quality_issues": """
        severity VARCHAR NOT NULL,
        issue_code VARCHAR NOT NULL,
        game_id VARCHAR,
        field_name VARCHAR,
        left_source VARCHAR,
        right_source VARCHAR,
        left_value VARCHAR,
        right_value VARCHAR,
        left_snapshot_sha256 VARCHAR,
        right_snapshot_sha256 VARCHAR,
        message VARCHAR NOT NULL
    """,
}

_TABLE_ORDER = {
    "source_games": (
        "source, source_event_id, retrieved_at_utc, source_snapshot_sha256, source_record_locator"
    ),
    "games": "game_date, game_id",
    "source_game_map": ("source, source_event_id, source_snapshot_sha256, source_record_locator"),
    "quality_issues": "severity, issue_code, game_id, message",
}

_TIMESTAMP_FIELDS = {
    "source_games": {"retrieved_at_utc", "scheduled_start_utc"},
    "games": {"scheduled_start_utc"},
}

_STATUS_PRIORITY = {
    "cancelled": 0,
    "postponed": 1,
    "scheduled": 2,
    "in_progress": 3,
    "final": 4,
}


def _issue(
    severity: str,
    issue_code: str,
    message: str,
    *,
    game_id: str | None = None,
    field_name: str | None = None,
    left: SourceGame | None = None,
    right: SourceGame | None = None,
    left_value: object | None = None,
    right_value: object | None = None,
) -> QualityIssue:
    return QualityIssue(
        severity=severity,
        issue_code=issue_code,
        game_id=game_id,
        field_name=field_name,
        left_source=left.source if left else None,
        right_source=right.source if right else None,
        left_value=None if left_value is None else str(left_value),
        right_value=None if right_value is None else str(right_value),
        left_snapshot_sha256=left.source_snapshot_sha256 if left else None,
        right_snapshot_sha256=right.source_snapshot_sha256 if right else None,
        message=message,
    )


def _latest(observations: Iterable[SourceGame]) -> SourceGame:
    return max(
        observations,
        key=lambda item: (
            item.retrieved_at_utc,
            item.source_snapshot_sha256,
            item.source_record_locator,
        ),
    )


def _reconcile(
    source_games: list[SourceGame],
) -> tuple[list[CanonicalGame], list[SourceGameMap], list[QualityIssue]]:
    issues: list[QualityIssue] = []
    mappings: list[SourceGameMap] = []
    games: list[CanonicalGame] = []
    espn_groups: dict[str, list[SourceGame]] = defaultdict(list)
    bref_groups: dict[str, list[SourceGame]] = defaultdict(list)
    for observation in source_games:
        (espn_groups if observation.source == "espn" else bref_groups)[
            observation.source_event_id
        ].append(observation)

    game_ids_by_match_key: dict[tuple[object, str, str], set[str]] = defaultdict(set)
    espn_events_by_game: dict[str, list[tuple[str, SourceGame]]] = defaultdict(list)
    for event_id, observations in sorted(espn_groups.items()):
        ordered = sorted(
            observations,
            key=lambda item: (
                item.retrieved_at_utc,
                item.source_snapshot_sha256,
                item.source_record_locator,
            ),
        )
        initial = ordered[0]
        latest = ordered[-1]
        teams = {(item.home_franchise_id, item.away_franchise_id) for item in ordered}
        if len(teams) != 1:
            issues.append(
                _issue(
                    "ERROR",
                    "espn_event_teams_changed",
                    f"ESPN event {event_id} changed home or away team",
                    left=initial,
                    right=latest,
                    left_value=f"{initial.away_franchise_id}@{initial.home_franchise_id}",
                    right_value=f"{latest.away_franchise_id}@{latest.home_franchise_id}",
                )
            )
        phases = {item.season_phase for item in ordered}
        if len(phases) != 1:
            issues.append(
                _issue(
                    "ERROR",
                    "espn_event_phase_changed",
                    f"ESPN event {event_id} changed season phase",
                    left=initial,
                    right=latest,
                    left_value=initial.season_phase,
                    right_value=latest.season_phase,
                )
            )
        if latest.season_phase is None:
            raise ParseError(f"ESPN event {event_id} lacks a season phase")
        standings_values = {item.is_standings_game for item in ordered}
        if len(standings_values) != 1:
            issues.append(
                _issue(
                    "ERROR",
                    "espn_event_standings_flag_changed",
                    f"ESPN event {event_id} changed standings classification",
                    left=initial,
                    right=latest,
                    left_value=initial.is_standings_game,
                    right_value=latest.is_standings_game,
                )
            )
        if latest.is_standings_game is None:
            raise ParseError(f"ESPN event {event_id} lacks a standings classification")
        rescheduled_dates = {
            item.rescheduled_from_date for item in ordered if item.rescheduled_from_date is not None
        }
        if len(rescheduled_dates) > 1:
            issues.append(
                _issue(
                    "ERROR",
                    "espn_event_reschedule_origin_changed",
                    f"ESPN event {event_id} changed its reschedule origin",
                    left=initial,
                    right=latest,
                    left_value=",".join(sorted(item.isoformat() for item in rescheduled_dates)),
                )
            )
        rescheduled_from = next(iter(rescheduled_dates), None)
        game_id = canonical_game_id(
            rescheduled_from or initial.game_date,
            initial.away_franchise_id,
            initial.home_franchise_id,
        )
        espn_events_by_game[game_id].append((event_id, latest))
        for observation in ordered:
            game_ids_by_match_key[observation.match_key].add(game_id)
            mappings.append(
                SourceGameMap(
                    source="espn",
                    source_snapshot_sha256=observation.source_snapshot_sha256,
                    source_record_locator=observation.source_record_locator,
                    source_event_id=event_id,
                    game_id=game_id,
                    mapping_method=(
                        "rescheduled_from" if rescheduled_from is not None else "source_id"
                    ),
                )
            )

    latest_espn_by_game: dict[str, SourceGame] = {}
    for game_id, candidates in sorted(espn_events_by_game.items()):
        event_id, latest = max(
            candidates,
            key=lambda item: (
                _STATUS_PRIORITY[item[1].status],
                item[1].retrieved_at_utc,
                item[0],
            ),
        )
        if latest.season_phase is None or latest.is_standings_game is None:
            raise ParseError(f"ESPN event {event_id} lacks canonical classification")
        latest_espn_by_game[game_id] = latest
        if len(candidates) > 1:
            event_ids = ",".join(sorted(candidate[0] for candidate in candidates))
            issues.append(
                _issue(
                    "WARN",
                    "espn_rescheduled_event_merged",
                    f"Canonical game {game_id} merges ESPN events {event_ids}",
                    game_id=game_id,
                    left=candidates[0][1],
                    right=latest,
                    left_value=event_ids,
                    right_value=event_id,
                )
            )
        games.append(
            CanonicalGame(
                game_id=game_id,
                league="NBA",
                season_id=season_id(latest.game_date),
                season_phase=latest.season_phase,
                is_standings_game=latest.is_standings_game,
                game_date=latest.game_date,
                scheduled_start_utc=latest.scheduled_start_utc,
                time_precision=latest.time_precision,
                status=latest.status,
                home_franchise_id=latest.home_franchise_id,
                away_franchise_id=latest.away_franchise_id,
                home_score=latest.home_score,
                away_score=latest.away_score,
                primary_source_event_id=event_id,
            )
        )

    bref_game_ids: dict[str, set[str]] = defaultdict(set)
    for event_id, observations in sorted(bref_groups.items()):
        for observation in observations:
            candidates = game_ids_by_match_key.get(observation.match_key, set())
            if not candidates:
                reversed_key = (
                    observation.game_date,
                    observation.away_franchise_id,
                    observation.home_franchise_id,
                )
                reversed_candidates = game_ids_by_match_key.get(reversed_key, set())
                if reversed_candidates:
                    issues.append(
                        _issue(
                            "ERROR",
                            "reversed_bref_teams",
                            f"Basketball Reference event {event_id} reverses home and away",
                            left=observation,
                            left_value=(
                                f"{observation.away_franchise_id}@{observation.home_franchise_id}"
                            ),
                            right_value=",".join(sorted(reversed_candidates)),
                        )
                    )
                    continue
                severity = "ERROR" if observation.status == "final" else "WARN"
                issues.append(
                    _issue(
                        severity,
                        "unmatched_bref_game",
                        f"Basketball Reference event {event_id} has no exact ESPN match",
                        left=observation,
                        left_value=(
                            f"{observation.game_date}:"
                            f"{observation.away_franchise_id}@{observation.home_franchise_id}"
                        ),
                    )
                )
                continue
            if len(candidates) > 1:
                issues.append(
                    _issue(
                        "ERROR",
                        "ambiguous_bref_game",
                        f"Basketball Reference event {event_id} matches multiple ESPN games",
                        left=observation,
                        left_value=",".join(sorted(candidates)),
                    )
                )
                continue
            game_id = next(iter(candidates))
            bref_game_ids[event_id].add(game_id)
            mappings.append(
                SourceGameMap(
                    source="bref",
                    source_snapshot_sha256=observation.source_snapshot_sha256,
                    source_record_locator=observation.source_record_locator,
                    source_event_id=event_id,
                    game_id=game_id,
                    mapping_method="deterministic",
                )
            )
        if len(bref_game_ids[event_id]) > 1:
            issues.append(
                _issue(
                    "ERROR",
                    "bref_event_remapped",
                    f"Basketball Reference event {event_id} maps to multiple canonical games",
                    left_value=",".join(sorted(bref_game_ids[event_id])),
                )
            )

    latest_bref_by_game: dict[str, SourceGame] = {}
    bref_events_by_game: dict[str, set[str]] = defaultdict(set)
    for event_id, game_ids in bref_game_ids.items():
        if len(game_ids) != 1:
            continue
        game_id = next(iter(game_ids))
        bref_events_by_game[game_id].add(event_id)
        candidate = _latest(bref_groups[event_id])
        previous = latest_bref_by_game.get(game_id)
        if previous is None or candidate.retrieved_at_utc > previous.retrieved_at_utc:
            latest_bref_by_game[game_id] = candidate
    for game_id, event_ids in bref_events_by_game.items():
        if len(event_ids) > 1:
            issues.append(
                _issue(
                    "ERROR",
                    "multiple_bref_events",
                    f"Canonical game {game_id} maps to multiple Basketball Reference events",
                    game_id=game_id,
                    left_value=",".join(sorted(event_ids)),
                )
            )

    for game_id, espn in latest_espn_by_game.items():
        bref = latest_bref_by_game.get(game_id)
        if bref is None:
            if espn.status == "final":
                issues.append(
                    _issue(
                        "WARN" if espn.season_phase == "preseason" else "ERROR",
                        "missing_bref_final",
                        f"Final ESPN game {game_id} has no Basketball Reference match",
                        game_id=game_id,
                        left=espn,
                    )
                )
            continue
        if espn.status != bref.status:
            issues.append(
                _issue(
                    "ERROR" if "final" in {espn.status, bref.status} else "WARN",
                    "status_disagreement",
                    f"Sources disagree on status for {game_id}",
                    game_id=game_id,
                    field_name="status",
                    left=espn,
                    right=bref,
                    left_value=espn.status,
                    right_value=bref.status,
                )
            )
        if espn.status == "final" and bref.status == "final":
            for field_name in ("home_score", "away_score"):
                espn_value = getattr(espn, field_name)
                bref_value = getattr(bref, field_name)
                if espn_value != bref_value:
                    issues.append(
                        _issue(
                            "ERROR",
                            "score_disagreement",
                            f"Sources disagree on {field_name} for {game_id}",
                            game_id=game_id,
                            field_name=field_name,
                            left=espn,
                            right=bref,
                            left_value=espn_value,
                            right_value=bref_value,
                        )
                    )
    return games, mappings, issues


def _connect_with_tables(
    source_rows: list[dict[str, Any]],
    game_rows: list[dict[str, Any]],
    mapping_rows: list[dict[str, Any]],
) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(":memory:")
    connection.execute("SET TimeZone = 'UTC'")
    for name, schema in _TABLE_SCHEMAS.items():
        connection.execute(f"CREATE TABLE {name} ({schema})")
    for name, rows in (
        ("source_games", source_rows),
        ("games", game_rows),
        ("source_game_map", mapping_rows),
    ):
        if rows:
            fields = _TABLE_FIELDS[name]
            placeholders = ", ".join("?" for _ in fields)
            connection.executemany(
                f"INSERT INTO {name} VALUES ({placeholders})",
                [[row[field] for field in fields] for row in rows],
            )
    return connection


def _sql_validation_issues(connection: duckdb.DuckDBPyConnection) -> list[QualityIssue]:
    issues = []
    checks = [
        (
            "duplicate_game_id",
            "SELECT game_id FROM games GROUP BY game_id HAVING count(*) > 1",
            "Duplicate canonical game ID",
        ),
        (
            "same_home_away",
            "SELECT game_id FROM games WHERE home_franchise_id = away_franchise_id",
            "Home and away franchise are identical",
        ),
        (
            "invalid_final_score",
            """
            SELECT game_id FROM games
            WHERE status = 'final'
              AND (
                home_score IS NULL OR away_score IS NULL
                OR home_score < 0 OR away_score < 0
              )
            """,
            "Final game has a missing or negative score",
        ),
        (
            "invalid_season_phase",
            (
                "SELECT game_id FROM games WHERE season_phase IS NULL OR season_phase NOT IN ("
                + ", ".join(f"'{phase}'" for phase in sorted(VALID_SEASON_PHASES))
                + ")"
            ),
            "Canonical game has an invalid season phase",
        ),
        (
            "invalid_espn_season_phase",
            (
                "SELECT source_event_id FROM source_games "
                "WHERE source = 'espn' AND (season_phase IS NULL OR season_phase NOT IN ("
                + ", ".join(f"'{phase}'" for phase in sorted(VALID_SEASON_PHASES))
                + "))"
            ),
            "ESPN source game has an invalid season phase",
        ),
        (
            "invalid_standings_phase",
            """
            SELECT game_id FROM games
            WHERE is_standings_game AND season_phase != 'regular'
            """,
            "Only regular-season games may count in the standings",
        ),
        (
            "missing_espn_standings_flag",
            """
            SELECT source_event_id FROM source_games
            WHERE source = 'espn' AND is_standings_game IS NULL
            """,
            "ESPN source game lacks a standings classification",
        ),
        (
            "invalid_status",
            (
                "SELECT game_id FROM games WHERE status NOT IN ("
                + ", ".join(f"'{status}'" for status in sorted(VALID_STATUSES))
                + ")"
            ),
            "Canonical game has an invalid status",
        ),
        (
            "duplicate_source_record",
            """
            SELECT min(source_event_id)
            FROM source_games
            GROUP BY source, source_snapshot_sha256, source_record_locator
            HAVING count(*) > 1
            """,
            "Source record locator is duplicated within a snapshot",
        ),
        (
            "duplicate_source_event",
            """
            SELECT min(source_event_id)
            FROM source_games
            GROUP BY source, source_snapshot_sha256, source_event_id
            HAVING count(*) > 1
            """,
            "Source event ID is duplicated within a snapshot",
        ),
        (
            "duplicate_source_mapping",
            """
            SELECT min(game_id)
            FROM source_game_map
            GROUP BY source, source_snapshot_sha256, source_record_locator
            HAVING count(*) > 1
            """,
            "Source mapping is duplicated within a snapshot",
        ),
        (
            "orphan_source_mapping",
            """
            SELECT min(m.game_id)
            FROM source_game_map m
            LEFT JOIN games g ON g.game_id = m.game_id
            WHERE g.game_id IS NULL
            GROUP BY m.source, m.source_snapshot_sha256, m.source_record_locator
            """,
            "Source mapping points to a missing canonical game",
        ),
    ]
    for issue_code, sql, message in checks:
        for (game_id,) in connection.execute(sql).fetchall():
            issues.append(
                _issue(
                    "ERROR",
                    issue_code,
                    message,
                    game_id=None if game_id is None else str(game_id),
                )
            )
    return issues


def _row_hash(rows: list[dict[str, Any]]) -> str:
    def hash_json_value(value: object) -> object:
        if isinstance(value, datetime):
            normalized = (
                value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
            )
            return normalized.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if isinstance(value, date):
            return value.isoformat()
        return value

    serialized = sorted(
        json.dumps(
            row,
            default=hash_json_value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        for row in rows
    )
    encoded = "\n".join(serialized).encode()
    return hashlib.sha256(encoded).hexdigest()


def _quote_path(path: Path) -> str:
    return str(path.resolve()).replace("'", "''")


def parquet_compressions(
    connection: duckdb.DuckDBPyConnection,
    path: Path,
) -> set[str]:
    return {
        str(row[0]).upper()
        for row in connection.execute(
            "SELECT DISTINCT compression FROM parquet_metadata(?)",
            [str(path.resolve())],
        ).fetchall()
    }


def _write_tables(
    connection: duckdb.DuckDBPyConnection,
    destination: Path,
    rows_by_table: dict[str, list[dict[str, Any]]],
) -> dict[str, str]:
    destination.mkdir(parents=True, exist_ok=True)
    hashes = {}
    for name, rows in rows_by_table.items():
        output = destination / f"{name}.parquet"
        connection.execute(
            f"""
            COPY (
                SELECT * FROM {name}
                ORDER BY {_TABLE_ORDER[name]}
            ) TO '{_quote_path(output)}'
            (FORMAT PARQUET, COMPRESSION {PARQUET_COMPRESSION})
            """
        )
        hashes[name] = _row_hash(rows)
    return hashes


def _build_id(snapshot_fingerprints: list[str]) -> str:
    content = json.dumps(sorted(snapshot_fingerprints), separators=(",", ":")).encode()
    return hashlib.sha256(content).hexdigest()[:24]


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(content)
        handle.flush()
    temporary.replace(path)


def rebuild_lake(data_dir: Path) -> dict[str, Any]:
    snapshots = discover_snapshots(data_dir)
    if not snapshots:
        raise PipelineError(f"No raw snapshots found under {data_dir / 'raw'}")
    source_games = [game for snapshot in snapshots for game in parse_snapshot(snapshot)]
    games, mappings, issues = _reconcile(source_games)
    source_rows = [game.as_row() for game in source_games]
    game_rows = [game.as_row() for game in games]
    mapping_rows = [mapping.as_row() for mapping in mappings]
    connection = _connect_with_tables(source_rows, game_rows, mapping_rows)
    try:
        issues.extend(_sql_validation_issues(connection))
        issue_rows = [issue.as_row() for issue in issues]
        if issue_rows:
            fields = _TABLE_FIELDS["quality_issues"]
            connection.executemany(
                f"INSERT INTO quality_issues VALUES ({', '.join('?' for _ in fields)})",
                [[row[field] for field in fields] for row in issue_rows],
            )

        parser_versions = {
            "bref": BREF_PARSER_VERSION,
            "espn": ESPN_PARSER_VERSION,
        }
        fingerprints = [
            (
                f"{snapshot.source}:{snapshot.requested_date}:"
                f"{snapshot.sha256}:{parser_versions[snapshot.source]}"
            )
            for snapshot in snapshots
        ]
        build_id = _build_id(fingerprints)
        canonical_dir = data_dir / "canonical"
        canonical_dir.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=canonical_dir))
        rows_by_table = {
            "source_games": sorted(
                source_rows,
                key=lambda row: (
                    row["source"],
                    row["source_event_id"],
                    row["retrieved_at_utc"],
                    row["source_snapshot_sha256"],
                    row["source_record_locator"],
                ),
            ),
            "games": sorted(game_rows, key=lambda row: (row["game_date"], row["game_id"])),
            "source_game_map": sorted(
                mapping_rows,
                key=lambda row: (
                    row["source"],
                    row["source_event_id"],
                    row["source_snapshot_sha256"],
                    row["source_record_locator"],
                ),
            ),
            "quality_issues": sorted(
                issue_rows,
                key=lambda row: (
                    row["severity"],
                    row["issue_code"],
                    row["game_id"] or "",
                    row["message"],
                ),
            ),
        }
        relation_hashes = _write_tables(connection, staging, rows_by_table)
    finally:
        connection.close()

    error_issues = [issue for issue in issues if issue.severity == "ERROR"]
    if error_issues:
        failed_dir = (
            data_dir
            / "failed"
            / f"{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}_{build_id}_{uuid.uuid4().hex[:8]}"
        )
        failed_dir.parent.mkdir(parents=True, exist_ok=True)
        staging.replace(failed_dir)
        raise QualityError(error_issues)

    final_build = canonical_dir / "builds" / build_id
    final_build.parent.mkdir(parents=True, exist_ok=True)
    if final_build.exists():
        shutil.rmtree(staging)
    else:
        staging.replace(final_build)
    pointer = {
        "build_id": build_id,
        "build_path": f"builds/{build_id}",
        "input_snapshots": sorted(fingerprints),
        "relation_hashes": relation_hashes,
        "row_counts": {name: len(rows) for name, rows in rows_by_table.items()},
    }
    _atomic_json(canonical_dir / "current.json", pointer)
    return pointer


def _load_current(data_dir: Path) -> tuple[dict[str, Any], Path]:
    pointer_path = data_dir / "canonical" / "current.json"
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        build_dir = (pointer_path.parent / pointer["build_path"]).resolve()
    except (FileNotFoundError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise PipelineError(f"Invalid or missing canonical pointer {pointer_path}") from error
    canonical_dir = pointer_path.parent.resolve()
    if not build_dir.is_relative_to(canonical_dir) or not build_dir.is_dir():
        raise PipelineError(f"Canonical build path is invalid: {build_dir}")
    return pointer, build_dir


def _parquet_rows(
    connection: duckdb.DuckDBPyConnection,
    table_name: str,
    build_dir: Path,
) -> list[dict[str, Any]]:
    path = build_dir / f"{table_name}.parquet"
    if not path.is_file():
        raise PipelineError(f"Canonical table is missing: {path}")
    timestamp_fields = _TIMESTAMP_FIELDS.get(table_name, set())
    projection = ", ".join(
        (
            f"""CASE WHEN "{field}" IS NULL THEN NULL
                ELSE strftime("{field}" AT TIME ZONE 'UTC', '%Y-%m-%dT%H:%M:%S.%fZ')
                END AS "{field}" """
            if field in timestamp_fields
            else f'"{field}"'
        )
        for field in _TABLE_FIELDS[table_name]
    )
    cursor = connection.execute(
        f"""
        SELECT {projection} FROM read_parquet('{_quote_path(path)}')
        ORDER BY {_TABLE_ORDER[table_name]}
        """
    )
    columns = [str(item[0]) for item in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def check_lake(data_dir: Path) -> dict[str, Any]:
    pointer, build_dir = _load_current(data_dir)
    connection = duckdb.connect(":memory:")
    connection.execute("SET TimeZone = 'UTC'")
    try:
        rows_by_table = {name: _parquet_rows(connection, name, build_dir) for name in _TABLE_FIELDS}
        for name, rows in rows_by_table.items():
            if rows:
                path = build_dir / f"{name}.parquet"
                compressions = parquet_compressions(connection, path)
                if compressions != {PARQUET_COMPRESSION}:
                    raise ParseError(
                        f"Canonical table {name} uses Parquet compression {sorted(compressions)}"
                    )
        for name in ("source_games", "games", "source_game_map"):
            path = build_dir / f"{name}.parquet"
            connection.execute(
                f"CREATE VIEW {name} AS SELECT * FROM read_parquet('{_quote_path(path)}')"
            )
        validation_issues = _sql_validation_issues(connection)
    finally:
        connection.close()

    error_rows = [row for row in rows_by_table["quality_issues"] if row["severity"] == "ERROR"]
    if validation_issues or error_rows:
        raise QualityError(validation_issues + [QualityIssue(**row) for row in error_rows])
    expected_hashes = pointer.get("relation_hashes", {})
    for name, rows in rows_by_table.items():
        actual_hash = _row_hash(rows)
        if actual_hash != expected_hashes.get(name):
            raise ParseError(f"Canonical relation hash mismatch for {name}")
    expected_counts = pointer.get("row_counts", {})
    actual_counts = {name: len(rows) for name, rows in rows_by_table.items()}
    if actual_counts != expected_counts:
        raise ParseError(
            f"Canonical row counts changed: expected {expected_counts}, got {actual_counts}"
        )
    return {
        "build_id": pointer["build_id"],
        "relation_hashes": expected_hashes,
        "row_counts": actual_counts,
    }
