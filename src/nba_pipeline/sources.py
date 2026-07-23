from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup, Tag

from nba_pipeline.models import (
    FetchError,
    ParseError,
    RawSnapshot,
    SeasonPhase,
    SourceGame,
    canonical_team_id,
    league_date,
    parse_utc,
)

ESPN_PARSER_VERSION = "espn_scoreboard_v6"
BREF_PARSER_VERSION = "bref_daily_boxscores_v3"
USER_AGENT = "pinnacle-nba-bot/0.1 (+local personal research)"

_BREF_TEAM_RE = re.compile(r"^/teams/([^/]+)/")
_BREF_EVENT_RE = re.compile(r"^/boxscores/(\d{9}[A-Z]{3})\.html$")
_ESPN_RESCHEDULED_FROM_RE = re.compile(
    r"\brescheduled from ([A-Za-z]{3,9}) (\d{1,2})\b",
    re.IGNORECASE,
)
_MONTH_NUMBERS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_ESPN_SEASON_PHASES: dict[int, SeasonPhase] = {
    1: "preseason",
    2: "regular",
    3: "playoffs",
    5: "play_in",
}


@dataclass(frozen=True, slots=True)
class FetchResult:
    url: str
    status: int
    content_type: str
    body: bytes


def _retry_delay(headers: Any, attempt: int) -> float:
    value = headers.get("Retry-After") if headers is not None else None
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value).astimezone(UTC)
            except TypeError, ValueError:
                pass
            else:
                return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())
    return float(2**attempt)


def fetch_url(
    url: str,
    expected_content_types: tuple[str, ...],
    *,
    timeout_seconds: float = 30.0,
    attempts: int = 3,
    opener: Callable[..., Any] = urlopen,
    sleeper: Callable[[float], None] = time.sleep,
) -> FetchResult:
    request = Request(
        url,
        headers={
            "Accept": ", ".join(expected_content_types),
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": USER_AGENT,
        },
    )
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with opener(request, timeout=timeout_seconds) as response:
                status = int(response.status)
                content_type = response.headers.get_content_type().lower()
                body = response.read()
            if not body:
                raise FetchError(f"{url} returned an empty response")
            if not any(expected in content_type for expected in expected_content_types):
                raise FetchError(f"{url} returned unexpected content type {content_type!r}")
            return FetchResult(url=url, status=status, content_type=content_type, body=body)
        except HTTPError as error:
            last_error = error
            retryable = error.code == 429 or 500 <= error.code < 600
            if not retryable or attempt + 1 == attempts:
                raise FetchError(f"{url} returned HTTP {error.code}") from error
            sleeper(_retry_delay(error.headers, attempt))
        except TimeoutError as error:
            last_error = error
            if attempt + 1 == attempts:
                raise FetchError(f"{url} failed after {attempts} attempts: {error}") from error
            sleeper(float(2**attempt))
        except URLError as error:
            if not isinstance(error.reason, TimeoutError):
                raise FetchError(f"{url} failed: {error}") from error
            last_error = error
            if attempt + 1 == attempts:
                raise FetchError(f"{url} failed after {attempts} attempts: {error}") from error
            sleeper(float(2**attempt))
    raise FetchError(f"{url} failed: {last_error}")


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(content)
        handle.flush()
    temporary.replace(path)


def _snapshot_from_metadata(metadata_path: Path) -> RawSnapshot:
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        payload_path = metadata_path.parent / metadata["payload_file"]
        snapshot = RawSnapshot(
            source=str(metadata["source"]),
            requested_date=date.fromisoformat(metadata["requested_date"]),
            retrieved_at_utc=parse_utc(metadata["retrieved_at_utc"]),
            url=str(metadata["url"]),
            http_status=int(metadata["http_status"]),
            content_type=str(metadata["content_type"]),
            sha256=str(metadata["sha256"]),
            payload_path=str(payload_path.resolve()),
            parser_version=str(metadata["parser_version"]),
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ParseError(f"Invalid raw metadata {metadata_path}") from error
    if not payload_path.is_file():
        raise ParseError(f"Raw payload is missing: {payload_path}")
    digest = hashlib.sha256(payload_path.read_bytes()).hexdigest()
    if digest != snapshot.sha256:
        raise ParseError(f"Raw payload hash mismatch: {payload_path}")
    return snapshot


def store_raw_snapshot(
    data_dir: Path,
    source: str,
    requested_date: date,
    result: FetchResult,
    *,
    retrieved_at_utc: datetime | None = None,
) -> RawSnapshot:
    if source not in {"espn", "bref"}:
        raise ValueError(f"Unsupported source {source!r}")
    parser_version = ESPN_PARSER_VERSION if source == "espn" else BREF_PARSER_VERSION
    extension = "json" if source == "espn" else "html"
    digest = hashlib.sha256(result.body).hexdigest()
    raw_dir = data_dir / "raw" / source / requested_date.isoformat()
    for metadata_path in raw_dir.glob(f"*_{digest}.{extension}.meta.json"):
        return _snapshot_from_metadata(metadata_path)

    retrieved = (retrieved_at_utc or datetime.now(UTC)).astimezone(UTC)
    timestamp = retrieved.strftime("%Y%m%dT%H%M%S.%fZ")
    payload_path = raw_dir / f"{timestamp}_{digest}.{extension}"
    metadata_path = payload_path.with_suffix(f".{extension}.meta.json")
    metadata = {
        "source": source,
        "requested_date": requested_date.isoformat(),
        "retrieved_at_utc": retrieved.isoformat().replace("+00:00", "Z"),
        "url": result.url,
        "http_status": result.status,
        "content_type": result.content_type,
        "sha256": digest,
        "payload_file": payload_path.name,
        "parser_version": parser_version,
    }
    _atomic_write(payload_path, result.body)
    _atomic_write(
        metadata_path,
        (json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode(),
    )
    return _snapshot_from_metadata(metadata_path)


def discover_snapshots(data_dir: Path) -> list[RawSnapshot]:
    metadata_paths = sorted((data_dir / "raw").glob("*/*/*.meta.json"))
    return [_snapshot_from_metadata(path) for path in metadata_paths]


def collect_raw_date(
    data_dir: Path,
    requested_date: date,
    *,
    sources: tuple[str, ...] = ("espn", "bref"),
    fetcher: Callable[..., FetchResult] = fetch_url,
) -> list[RawSnapshot]:
    unsupported = set(sources) - {"espn", "bref"}
    if unsupported:
        raise ValueError(f"Unsupported sources: {', '.join(sorted(unsupported))}")
    espn_url = (
        "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
        f"?dates={requested_date:%Y%m%d}"
    )
    bref_url = (
        "https://www.basketball-reference.com/boxscores/"
        f"?month={requested_date.month}&day={requested_date.day}&year={requested_date.year}"
    )
    snapshots = []
    if "espn" in sources:
        espn = fetcher(espn_url, ("application/json",))
        snapshots.append(store_raw_snapshot(data_dir, "espn", requested_date, espn))
    if "bref" in sources:
        bref = fetcher(bref_url, ("text/html",))
        snapshots.append(store_raw_snapshot(data_dir, "bref", requested_date, bref))
    return snapshots


def _score(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value))
    except ValueError as error:
        raise ParseError(f"Invalid score {value!r}") from error


def _espn_status(status: dict[str, Any]) -> tuple[str, str]:
    source_status = str(status.get("name") or status.get("description") or "")
    lowered = source_status.lower()
    state = str(status.get("state") or "").lower()
    if "postpon" in lowered:
        return source_status, "postponed"
    if "cancel" in lowered:
        return source_status, "cancelled"
    if bool(status.get("completed")) or "final" in lowered:
        return source_status, "final"
    if state == "in" or "progress" in lowered:
        return source_status, "in_progress"
    return source_status, "scheduled"


def _espn_season_phase(value: object) -> SeasonPhase | None:
    try:
        season_type = int(str(value))
    except ValueError as error:
        raise ParseError(f"Invalid ESPN season type {value!r}") from error
    if season_type == 4:
        return None
    try:
        return _ESPN_SEASON_PHASES[season_type]
    except KeyError as error:
        raise ParseError(f"Unknown ESPN season type {season_type}") from error


def _rescheduled_from_date(competition: dict[str, Any], game_date: date) -> date | None:
    headlines = " ".join(
        str(note.get("headline", ""))
        for note in competition.get("notes", [])
        if isinstance(note, dict)
    )
    match = _ESPN_RESCHEDULED_FROM_RE.search(headlines)
    if match is None:
        return None
    try:
        month = _MONTH_NUMBERS[match.group(1)[:3].lower()]
        candidate = date(game_date.year, month, int(match.group(2)))
    except (KeyError, ValueError) as error:
        raise ParseError(f"Invalid ESPN reschedule note {match.group(0)!r}") from error
    if candidate > game_date:
        candidate = candidate.replace(year=candidate.year - 1)
    return candidate


def parse_espn(snapshot: RawSnapshot) -> list[SourceGame]:
    try:
        payload = json.loads(Path(snapshot.payload_path).read_bytes())
        events = payload["events"]
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise ParseError(f"Malformed ESPN snapshot {snapshot.payload_path}") from error
    if not isinstance(events, list):
        raise ParseError(f"ESPN events is not a list in {snapshot.payload_path}")

    parsed = []
    for index, event in enumerate(events):
        try:
            season_phase = _espn_season_phase(event["season"]["type"])
            if season_phase is None:
                continue
            competition = event["competitions"][0]
            competitors = competition["competitors"]
            competition_type = str(competition.get("type", {}).get("abbreviation", "")).upper()
            if competition_type == "ALLSTAR":
                continue
            if season_phase == "preseason" and any(
                competitor.get("team", {}).get("isActive") is False for competitor in competitors
            ):
                continue
            home = next(item for item in competitors if item["homeAway"] == "home")
            away = next(item for item in competitors if item["homeAway"] == "away")
            scheduled = parse_utc(event["date"])
            source_status, status = _espn_status(event["status"]["type"])
            home_source_id = str(home["team"]["abbreviation"]).upper()
            away_source_id = str(away["team"]["abbreviation"]).upper()
            home_score = _score(home.get("score"))
            away_score = _score(away.get("score"))
            source_event_id = str(event["id"])
            is_standings_game = season_phase == "regular" and competition_type != "CC"
        except (KeyError, IndexError, StopIteration, TypeError, ValueError) as error:
            raise ParseError(f"Malformed ESPN event at events[{index}]") from error
        if status == "final" and (home_score is None or away_score is None):
            raise ParseError(f"Final ESPN event {source_event_id} lacks scores")
        parsed.append(
            SourceGame(
                source="espn",
                source_event_id=source_event_id,
                source_snapshot_sha256=snapshot.sha256,
                source_record_locator=f"events[{index}]",
                parser_version=ESPN_PARSER_VERSION,
                retrieved_at_utc=snapshot.retrieved_at_utc,
                requested_date=snapshot.requested_date,
                game_date=league_date(scheduled),
                rescheduled_from_date=_rescheduled_from_date(
                    competition,
                    league_date(scheduled),
                ),
                season_phase=season_phase,
                is_standings_game=is_standings_game,
                scheduled_start_utc=scheduled,
                time_precision="minute",
                source_status=source_status,
                status=status,
                home_source_team_id=home_source_id,
                away_source_team_id=away_source_id,
                home_source_team_name=str(home["team"]["displayName"]),
                away_source_team_name=str(away["team"]["displayName"]),
                home_franchise_id=canonical_team_id("espn", home_source_id),
                away_franchise_id=canonical_team_id("espn", away_source_id),
                home_score=home_score,
                away_score=away_score,
            )
        )
    return parsed


def _bref_team(row: Tag) -> tuple[str, str, int | None]:
    link = row.find("a", href=_BREF_TEAM_RE)
    if not isinstance(link, Tag):
        raise ParseError("Basketball Reference team row lacks a team link")
    match = _BREF_TEAM_RE.match(str(link.get("href", "")))
    if match is None:
        raise ParseError("Basketball Reference team link has an invalid URL")
    score_cell = row.find("td", class_="right")
    score_text = score_cell.get_text(strip=True) if isinstance(score_cell, Tag) else ""
    score = _score(score_text) if score_text.isdigit() else None
    return match.group(1), link.get_text(" ", strip=True), score


def parse_bref(snapshot: RawSnapshot) -> list[SourceGame]:
    try:
        html = Path(snapshot.payload_path).read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise ParseError(f"Basketball Reference is not UTF-8: {snapshot.payload_path}") from error
    soup = BeautifulSoup(html, "html.parser")
    parsed = []
    for index, summary in enumerate(soup.select("div.game_summary")):
        team_table = summary.select_one("table.teams")
        if not isinstance(team_table, Tag):
            continue
        rows = team_table.select("tbody > tr")
        if len(rows) != 2:
            raise ParseError(f"Basketball Reference game_summary[{index}] has {len(rows)} teams")
        teams = [_bref_team(row) for row in rows]
        event_link = summary.find("a", href=_BREF_EVENT_RE)
        if not isinstance(event_link, Tag):
            raise ParseError(f"Basketball Reference game_summary[{index}] lacks a box-score ID")
        match = _BREF_EVENT_RE.match(str(event_link.get("href", "")))
        if match is None:
            raise ParseError(
                f"Basketball Reference game_summary[{index}] has an invalid box-score ID"
            )
        source_event_id = match.group(1)
        home_source_id = source_event_id[-3:]
        home_matches = [team for team in teams if team[0] == home_source_id]
        if len(home_matches) != 1:
            raise ParseError(
                f"Basketball Reference event {source_event_id} cannot identify its home team"
            )
        home = home_matches[0]
        away = next(team for team in teams if team != home)
        text = summary.get_text(" ", strip=True).lower()
        if "postpon" in text:
            source_status, status = "postponed", "postponed"
        elif "cancel" in text:
            source_status, status = "cancelled", "cancelled"
        elif home[2] is not None and away[2] is not None:
            source_status, status = "final", "final"
        else:
            source_status, status = "scheduled", "scheduled"
        try:
            event_date = date.fromisoformat(
                f"{source_event_id[:4]}-{source_event_id[4:6]}-{source_event_id[6:8]}"
            )
        except ValueError as error:
            raise ParseError(
                f"Basketball Reference event {source_event_id} has an invalid date"
            ) from error
        parsed.append(
            SourceGame(
                source="bref",
                source_event_id=source_event_id,
                source_snapshot_sha256=snapshot.sha256,
                source_record_locator=f"div.game_summary[{index}]",
                parser_version=BREF_PARSER_VERSION,
                retrieved_at_utc=snapshot.retrieved_at_utc,
                requested_date=snapshot.requested_date,
                game_date=event_date,
                rescheduled_from_date=None,
                season_phase=None,
                is_standings_game=None,
                scheduled_start_utc=None,
                time_precision="date",
                source_status=source_status,
                status=status,
                home_source_team_id=home[0],
                away_source_team_id=away[0],
                home_source_team_name=home[1],
                away_source_team_name=away[1],
                home_franchise_id=canonical_team_id("bref", home[0]),
                away_franchise_id=canonical_team_id("bref", away[0]),
                home_score=home[2],
                away_score=away[2],
            )
        )
    return parsed


def parse_snapshot(snapshot: RawSnapshot) -> list[SourceGame]:
    if snapshot.source == "espn":
        return parse_espn(snapshot)
    if snapshot.source == "bref":
        return parse_bref(snapshot)
    raise ParseError(f"Unsupported snapshot source {snapshot.source!r}")
