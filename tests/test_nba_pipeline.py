from __future__ import annotations

import json
from datetime import UTC, date, datetime
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import duckdb
import pytest

from nba_pipeline.lake import check_lake, rebuild_lake
from nba_pipeline.models import (
    FetchError,
    ParseError,
    QualityError,
    canonical_team_id,
    league_date,
)
from nba_pipeline.sources import (
    FetchResult,
    collect_raw_date,
    fetch_url,
    parse_espn,
    store_raw_snapshot,
)


def _espn(
    *,
    event_id: str = "401809243",
    start: str = "2025-10-21T23:30Z",
    status_name: str = "STATUS_FINAL",
    state: str = "post",
    completed: bool = True,
    season_type: int = 2,
    home_score: int | None = 125,
    away_score: int | None = 124,
) -> bytes:
    payload = {
        "events": [
            {
                "id": event_id,
                "date": start,
                "season": {"year": 2026, "type": season_type},
                "status": {
                    "type": {
                        "name": status_name,
                        "state": state,
                        "completed": completed,
                    }
                },
                "competitions": [
                    {
                        "competitors": [
                            {
                                "homeAway": "home",
                                "score": "" if home_score is None else str(home_score),
                                "team": {
                                    "abbreviation": "OKC",
                                    "displayName": "Oklahoma City Thunder",
                                },
                            },
                            {
                                "homeAway": "away",
                                "score": "" if away_score is None else str(away_score),
                                "team": {
                                    "abbreviation": "HOU",
                                    "displayName": "Houston Rockets",
                                },
                            },
                        ]
                    }
                ],
            }
        ]
    }
    return json.dumps(payload).encode()


def _bref(
    *,
    event_id: str = "202510210OKC",
    home_score: int | None = 125,
    away_score: int | None = 124,
) -> bytes:
    def score(value: int | None) -> str:
        return "" if value is None else str(value)

    return f"""
    <html><body>
      <div class="game_summary expanded nohover">
        <table class="teams"><tbody>
          <tr class="loser">
            <td><a href="/teams/HOU/2026.html">Houston</a></td>
            <td class="right">{score(away_score)}</td>
            <td class="right gamelink">
              <a href="/boxscores/{event_id}.html">Final</a>
            </td>
          </tr>
          <tr class="winner">
            <td><a href="/teams/OKC/2026.html">Oklahoma City</a></td>
            <td class="right">{score(home_score)}</td>
            <td class="right"></td>
          </tr>
        </tbody></table>
      </div>
    </body></html>
    """.encode()


def _store(
    data_dir: Path,
    source: str,
    requested_date: date,
    body: bytes,
    retrieved_at: datetime,
) -> None:
    content_type = "application/json" if source == "espn" else "text/html"
    store_raw_snapshot(
        data_dir,
        source,
        requested_date,
        FetchResult(
            url=f"https://example.test/{source}",
            status=200,
            content_type=content_type,
            body=body,
        ),
        retrieved_at_utc=retrieved_at,
    )


def _valid_lake(data_dir: Path) -> dict[str, Any]:
    requested_date = date(2025, 10, 21)
    retrieved_at = datetime(2025, 10, 22, tzinfo=UTC)
    _store(data_dir, "espn", requested_date, _espn(), retrieved_at)
    _store(data_dir, "bref", requested_date, _bref(), retrieved_at)
    return rebuild_lake(data_dir)


def _current_game(data_dir: Path) -> tuple[Any, ...]:
    pointer = json.loads((data_dir / "canonical" / "current.json").read_text())
    games = data_dir / "canonical" / pointer["build_path"] / "games.parquet"
    connection = duckdb.connect(":memory:")
    try:
        result = connection.execute(
            """
            SELECT game_id, game_date, season_phase, status, home_score, away_score
            FROM read_parquet(?)
            """,
            [str(games)],
        ).fetchone()
        assert result is not None
        return result
    finally:
        connection.close()


def test_build_is_reconciled_idempotent_and_checkable(tmp_path: Path) -> None:
    first = _valid_lake(tmp_path)
    checked = check_lake(tmp_path)
    second = rebuild_lake(tmp_path)

    assert first["build_id"] == second["build_id"] == checked["build_id"]
    assert checked["row_counts"] == {
        "games": 1,
        "quality_issues": 0,
        "source_game_map": 2,
        "source_games": 2,
    }
    assert _current_game(tmp_path) == (
        "nba:20251021:HOU@OKC",
        date(2025, 10, 21),
        "regular",
        "final",
        125,
        124,
    )


def test_reschedule_keeps_initial_canonical_identity(tmp_path: Path) -> None:
    _store(
        tmp_path,
        "espn",
        date(2025, 10, 21),
        _espn(
            start="2025-10-21T23:30Z",
            status_name="STATUS_SCHEDULED",
            state="pre",
            completed=False,
            home_score=None,
            away_score=None,
        ),
        datetime(2025, 10, 1, tzinfo=UTC),
    )
    _store(
        tmp_path,
        "espn",
        date(2025, 10, 22),
        _espn(start="2025-10-22T23:30Z"),
        datetime(2025, 10, 23, tzinfo=UTC),
    )
    _store(
        tmp_path,
        "bref",
        date(2025, 10, 22),
        _bref(event_id="202510220OKC"),
        datetime(2025, 10, 23, tzinfo=UTC),
    )

    rebuild_lake(tmp_path)

    assert _current_game(tmp_path)[:4] == (
        "nba:20251021:HOU@OKC",
        date(2025, 10, 22),
        "regular",
        "final",
    )


def test_espn_status_normalization_and_duplicate_raw_snapshot(tmp_path: Path) -> None:
    requested_date = date(2025, 10, 21)
    first = store_raw_snapshot(
        tmp_path,
        "espn",
        requested_date,
        FetchResult("https://example.test", 200, "application/json", _espn()),
        retrieved_at_utc=datetime(2025, 10, 1, tzinfo=UTC),
    )
    duplicate = store_raw_snapshot(
        tmp_path,
        "espn",
        requested_date,
        FetchResult("https://example.test", 200, "application/json", _espn()),
        retrieved_at_utc=datetime(2025, 10, 2, tzinfo=UTC),
    )
    postponed = store_raw_snapshot(
        tmp_path,
        "espn",
        date(2025, 10, 22),
        FetchResult(
            "https://example.test",
            200,
            "application/json",
            _espn(
                event_id="postponed",
                status_name="STATUS_POSTPONED",
                state="pre",
                completed=False,
                home_score=None,
                away_score=None,
            ),
        ),
        retrieved_at_utc=datetime(2025, 10, 3, tzinfo=UTC),
    )
    cancelled = store_raw_snapshot(
        tmp_path,
        "espn",
        date(2025, 10, 23),
        FetchResult(
            "https://example.test",
            200,
            "application/json",
            _espn(
                event_id="cancelled",
                status_name="STATUS_CANCELED",
                state="pre",
                completed=False,
                home_score=None,
                away_score=None,
            ),
        ),
        retrieved_at_utc=datetime(2025, 10, 4, tzinfo=UTC),
    )

    assert first.payload_path == duplicate.payload_path
    assert parse_espn(postponed)[0].status == "postponed"
    assert parse_espn(cancelled)[0].status == "cancelled"


@pytest.mark.parametrize(
    ("season_type", "expected_phase"),
    [(1, "preseason"), (2, "regular"), (3, "playoffs"), (5, "play_in")],
)
def test_espn_season_phase(
    tmp_path: Path,
    season_type: int,
    expected_phase: str,
) -> None:
    snapshot = store_raw_snapshot(
        tmp_path,
        "espn",
        date(2025, 10, 21),
        FetchResult(
            "https://example.test",
            200,
            "application/json",
            _espn(season_type=season_type),
        ),
    )

    assert parse_espn(snapshot)[0].season_phase == expected_phase


def test_all_current_team_aliases_and_eastern_date_boundary() -> None:
    espn_aliases = [
        "ATL",
        "BKN",
        "BOS",
        "CHA",
        "CHI",
        "CLE",
        "DAL",
        "DEN",
        "DET",
        "GS",
        "HOU",
        "IND",
        "LAC",
        "LAL",
        "MEM",
        "MIA",
        "MIL",
        "MIN",
        "NO",
        "NY",
        "OKC",
        "ORL",
        "PHI",
        "PHX",
        "POR",
        "SA",
        "SAC",
        "TOR",
        "UTAH",
        "WSH",
    ]
    bref_aliases = [
        "ATL",
        "BOS",
        "BRK",
        "CHO",
        "CHI",
        "CLE",
        "DAL",
        "DEN",
        "DET",
        "GSW",
        "HOU",
        "IND",
        "LAC",
        "LAL",
        "MEM",
        "MIA",
        "MIL",
        "MIN",
        "NOP",
        "NYK",
        "OKC",
        "ORL",
        "PHI",
        "PHO",
        "POR",
        "SAS",
        "SAC",
        "TOR",
        "UTA",
        "WAS",
    ]
    canonical_ids = {
        "ATL",
        "BKN",
        "BOS",
        "CHA",
        "CHI",
        "CLE",
        "DAL",
        "DEN",
        "DET",
        "GSW",
        "HOU",
        "IND",
        "LAC",
        "LAL",
        "MEM",
        "MIA",
        "MIL",
        "MIN",
        "NOP",
        "NYK",
        "OKC",
        "ORL",
        "PHI",
        "PHX",
        "POR",
        "SAS",
        "SAC",
        "TOR",
        "UTA",
        "WAS",
    }

    assert {canonical_team_id("espn", alias) for alias in espn_aliases} == canonical_ids
    assert {canonical_team_id("bref", alias) for alias in bref_aliases} == canonical_ids
    assert league_date(datetime(2025, 10, 22, 3, 30, tzinfo=UTC)) == date(2025, 10, 21)
    assert league_date(datetime(2025, 10, 22, 4, 30, tzinfo=UTC)) == date(2025, 10, 22)


def test_duplicate_source_event_and_reversed_teams_are_errors(tmp_path: Path) -> None:
    duplicate_payload = json.loads(_espn())
    duplicate_payload["events"].append(duplicate_payload["events"][0])
    retrieved_at = datetime(2025, 10, 22, tzinfo=UTC)
    _store(
        tmp_path,
        "espn",
        date(2025, 10, 21),
        json.dumps(duplicate_payload).encode(),
        retrieved_at,
    )
    _store(tmp_path, "bref", date(2025, 10, 21), _bref(), retrieved_at)

    with pytest.raises(QualityError) as duplicate_error:
        rebuild_lake(tmp_path)

    assert "duplicate_source_event" in {issue.issue_code for issue in duplicate_error.value.issues}

    reversed_lake = tmp_path / "reversed"
    _store(reversed_lake, "espn", date(2025, 10, 21), _espn(), retrieved_at)
    _store(
        reversed_lake,
        "bref",
        date(2025, 10, 21),
        _bref(event_id="202510210HOU"),
        retrieved_at,
    )

    with pytest.raises(QualityError) as reversed_error:
        rebuild_lake(reversed_lake)

    assert {issue.issue_code for issue in reversed_error.value.issues} == {
        "missing_bref_final",
        "reversed_bref_teams",
    }


def test_parse_failure_preserves_current_build(tmp_path: Path) -> None:
    current = _valid_lake(tmp_path)["build_id"]
    _store(
        tmp_path,
        "espn",
        date(2025, 10, 22),
        b'{"events": "not-a-list"}',
        datetime(2025, 10, 23, tzinfo=UTC),
    )

    with pytest.raises(ParseError):
        rebuild_lake(tmp_path)

    assert json.loads((tmp_path / "canonical" / "current.json").read_text())["build_id"] == current


def test_score_disagreement_preserves_current_build(tmp_path: Path) -> None:
    current = _valid_lake(tmp_path)["build_id"]
    _store(
        tmp_path,
        "bref",
        date(2025, 10, 21),
        _bref(home_score=126),
        datetime(2025, 10, 23, tzinfo=UTC),
    )

    with pytest.raises(QualityError) as error:
        rebuild_lake(tmp_path)

    assert {issue.issue_code for issue in error.value.issues} == {"score_disagreement"}
    assert json.loads((tmp_path / "canonical" / "current.json").read_text())["build_id"] == current


def test_one_unavailable_source_preserves_partial_raw_only(tmp_path: Path) -> None:
    def fetcher(url: str, _content_types: tuple[str, ...]) -> FetchResult:
        if "basketball-reference" in url:
            raise FetchError("unavailable")
        return FetchResult(url, 200, "application/json", _espn())

    with pytest.raises(FetchError):
        collect_raw_date(tmp_path, date(2025, 10, 21), fetcher=fetcher)

    payloads = [
        path
        for path in (tmp_path / "raw" / "espn").glob("*/*.json")
        if not path.name.endswith(".meta.json")
    ]
    assert len(payloads) == 1
    assert not (tmp_path / "canonical" / "current.json").exists()


def test_fetch_retries_5xx_and_rejects_empty_response() -> None:
    attempts = 0
    headers = Message()

    class Response:
        status = 200

        def __init__(self, body: bytes) -> None:
            self.body = body
            self.headers = Message()
            self.headers["Content-Type"] = "application/json"

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return self.body

    def flaky(*_args: object, **_kwargs: object) -> Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise HTTPError("https://example.test", 503, "unavailable", headers, None)
        return Response(b"{}")

    result = fetch_url(
        "https://example.test",
        ("application/json",),
        opener=flaky,
        sleeper=lambda _seconds: None,
    )

    assert attempts == 2
    assert result.body == b"{}"
    with pytest.raises(FetchError, match="empty"):
        fetch_url(
            "https://example.test",
            ("application/json",),
            opener=lambda *_args, **_kwargs: Response(b""),
        )
