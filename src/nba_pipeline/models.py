from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

LEAGUE_TZ = ZoneInfo("America/New_York")
VALID_STATUSES = frozenset({"scheduled", "in_progress", "final", "postponed", "cancelled"})
VALID_SEASON_PHASES = frozenset({"preseason", "regular", "play_in", "playoffs"})

type SeasonPhase = Literal["preseason", "regular", "play_in", "playoffs"]

_ESPN_ALIASES = {
    "ATL": "ATL",
    "BKN": "BKN",
    "BOS": "BOS",
    "CHA": "CHA",
    "CHI": "CHI",
    "CLE": "CLE",
    "DAL": "DAL",
    "DEN": "DEN",
    "DET": "DET",
    "GS": "GSW",
    "HOU": "HOU",
    "IND": "IND",
    "LAC": "LAC",
    "LAL": "LAL",
    "MEM": "MEM",
    "MIA": "MIA",
    "MIL": "MIL",
    "MIN": "MIN",
    "NO": "NOP",
    "NY": "NYK",
    "OKC": "OKC",
    "ORL": "ORL",
    "PHI": "PHI",
    "PHX": "PHX",
    "POR": "POR",
    "SA": "SAS",
    "SAC": "SAC",
    "TOR": "TOR",
    "UTAH": "UTA",
    "WSH": "WAS",
}

_BREF_ALIASES = {
    "ATL": "ATL",
    "BOS": "BOS",
    "BRK": "BKN",
    "CHO": "CHA",
    "CHI": "CHI",
    "CLE": "CLE",
    "DAL": "DAL",
    "DEN": "DEN",
    "DET": "DET",
    "GSW": "GSW",
    "HOU": "HOU",
    "IND": "IND",
    "LAC": "LAC",
    "LAL": "LAL",
    "MEM": "MEM",
    "MIA": "MIA",
    "MIL": "MIL",
    "MIN": "MIN",
    "NOP": "NOP",
    "NYK": "NYK",
    "OKC": "OKC",
    "ORL": "ORL",
    "PHI": "PHI",
    "PHO": "PHX",
    "POR": "POR",
    "SAS": "SAS",
    "SAC": "SAC",
    "TOR": "TOR",
    "UTA": "UTA",
    "WAS": "WAS",
}


class PipelineError(RuntimeError):
    """Base error for expected pipeline failures."""


class FetchError(PipelineError):
    """A source response could not be retrieved or validated."""


class ParseError(PipelineError):
    """A preserved source response no longer matches its parser contract."""


class QualityError(PipelineError):
    """Canonical output failed one or more error-severity quality checks."""

    def __init__(self, issues: list[QualityIssue]) -> None:
        self.issues = issues
        summary = "; ".join(f"{issue.issue_code}: {issue.message}" for issue in issues[:5])
        if len(issues) > 5:
            summary += f"; and {len(issues) - 5} more"
        super().__init__(summary)


@dataclass(frozen=True, slots=True)
class RawSnapshot:
    source: str
    requested_date: date
    retrieved_at_utc: datetime
    url: str
    http_status: int
    content_type: str
    sha256: str
    payload_path: str
    parser_version: str


@dataclass(frozen=True, slots=True)
class SourceGame:
    source: str
    source_event_id: str
    source_snapshot_sha256: str
    source_record_locator: str
    parser_version: str
    retrieved_at_utc: datetime
    requested_date: date
    game_date: date
    rescheduled_from_date: date | None
    season_phase: SeasonPhase | None
    is_standings_game: bool | None
    scheduled_start_utc: datetime | None
    time_precision: str
    source_status: str
    status: str
    home_source_team_id: str
    away_source_team_id: str
    home_source_team_name: str
    away_source_team_name: str
    home_franchise_id: str
    away_franchise_id: str
    home_score: int | None
    away_score: int | None

    @property
    def match_key(self) -> tuple[date, str, str]:
        return self.game_date, self.home_franchise_id, self.away_franchise_id

    def as_row(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CanonicalGame:
    game_id: str
    league: str
    season_id: str
    season_phase: SeasonPhase
    is_standings_game: bool
    game_date: date
    scheduled_start_utc: datetime | None
    time_precision: str
    status: str
    home_franchise_id: str
    away_franchise_id: str
    home_score: int | None
    away_score: int | None
    primary_source_event_id: str

    def as_row(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SourceGameMap:
    source: str
    source_snapshot_sha256: str
    source_record_locator: str
    source_event_id: str
    game_id: str
    mapping_method: str

    def as_row(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class QualityIssue:
    severity: str
    issue_code: str
    game_id: str | None
    field_name: str | None
    left_source: str | None
    right_source: str | None
    left_value: str | None
    right_value: str | None
    left_snapshot_sha256: str | None
    right_snapshot_sha256: str | None
    message: str

    def as_row(self) -> dict[str, Any]:
        return asdict(self)


def canonical_team_id(source: str, source_team_id: str) -> str:
    aliases = _ESPN_ALIASES if source == "espn" else _BREF_ALIASES if source == "bref" else None
    if aliases is None:
        raise ParseError(f"Unknown source {source!r}")
    try:
        return aliases[source_team_id.upper()]
    except KeyError as error:
        raise ParseError(f"Unknown {source} team alias {source_team_id!r}") from error


def parse_utc(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ParseError(f"Invalid timestamp {value!r}") from error
    if parsed.tzinfo is None:
        raise ParseError(f"Timestamp lacks a timezone: {value!r}")
    return parsed.astimezone(UTC)


def league_date(scheduled_start_utc: datetime) -> date:
    return scheduled_start_utc.astimezone(LEAGUE_TZ).date()


def season_id(game_date: date) -> str:
    start_year = game_date.year if game_date.month >= 7 else game_date.year - 1
    return f"{start_year}-{str(start_year + 1)[-2:]}"


def canonical_game_id(initial_date: date, away_franchise_id: str, home_franchise_id: str) -> str:
    return f"nba:{initial_date:%Y%m%d}:{away_franchise_id.upper()}@{home_franchise_id.upper()}"


def json_value(value: object) -> object:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value
