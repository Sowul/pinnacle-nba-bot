from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from nba_pipeline.lake import check_lake, rebuild_lake
from nba_pipeline.models import PipelineError
from nba_pipeline.operations import (
    DEFAULT_DELAY_SECONDS,
    backfill_lake,
    daily_lake,
    season_bounds,
    write_coverage,
)
from nba_pipeline.sources import collect_raw_date


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD") from error


def _season(value: str) -> str:
    try:
        season_bounds(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error
    return value


def _nonnegative_float(value: str) -> float:
    parsed = float(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must not be negative")
    return parsed


def _nonnegative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must not be negative")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nba-pipeline")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
        help="lake root (default: ./data)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect", help="collect both sources for one league date")
    collect.add_argument("--date", required=True, type=_date, dest="requested_date")
    backfill = commands.add_parser(
        "backfill",
        help="sequentially collect and resume an inclusive date range",
    )
    backfill.add_argument("--start", required=True, type=_date)
    backfill.add_argument("--end", required=True, type=_date)
    backfill.add_argument(
        "--delay-seconds",
        type=_nonnegative_float,
        default=DEFAULT_DELAY_SECONDS,
        help=f"delay between network dates (default: {DEFAULT_DELAY_SECONDS})",
    )
    backfill.add_argument(
        "--refresh",
        action="store_true",
        help="refetch dates that already have both sources",
    )
    coverage = commands.add_parser(
        "coverage",
        help="write a compressed Parquet coverage report",
    )
    coverage.add_argument("--season", required=True, type=_season)
    daily = commands.add_parser(
        "daily",
        help="refresh the correction window and unresolved games",
    )
    daily.add_argument(
        "--correction-days",
        type=_nonnegative_int,
        default=3,
        help="Eastern-calendar lookback, including today (default: 3)",
    )
    daily.add_argument(
        "--delay-seconds",
        type=_nonnegative_float,
        default=DEFAULT_DELAY_SECONDS,
        help=f"delay between network dates (default: {DEFAULT_DELAY_SECONDS})",
    )
    commands.add_parser("rebuild", help="rebuild canonical Parquet from preserved raw files")
    commands.add_parser("check", help="validate the current canonical build")
    return parser


def _print_summary(command: str, summary: dict[str, Any]) -> None:
    print(json.dumps({"command": command, **summary}, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    data_dir = arguments.data_dir.resolve()
    try:
        if arguments.command == "collect":
            snapshots = collect_raw_date(data_dir, arguments.requested_date)
            rebuild_summary = rebuild_lake(data_dir)
            check_summary = check_lake(data_dir)
            _print_summary(
                "collect",
                {
                    "requested_date": arguments.requested_date.isoformat(),
                    "raw_snapshots": [snapshot.sha256 for snapshot in snapshots],
                    **check_summary,
                    "build_id": rebuild_summary["build_id"],
                },
            )
        elif arguments.command == "backfill":
            _print_summary(
                "backfill",
                backfill_lake(
                    data_dir,
                    arguments.start,
                    arguments.end,
                    refresh=arguments.refresh,
                    delay_seconds=arguments.delay_seconds,
                    progress=lambda message: print(message, file=sys.stderr),
                ),
            )
        elif arguments.command == "coverage":
            _print_summary("coverage", write_coverage(data_dir, arguments.season))
        elif arguments.command == "daily":
            _print_summary(
                "daily",
                daily_lake(
                    data_dir,
                    correction_days=arguments.correction_days,
                    delay_seconds=arguments.delay_seconds,
                    progress=lambda message: print(message, file=sys.stderr),
                ),
            )
        elif arguments.command == "rebuild":
            _print_summary("rebuild", rebuild_lake(data_dir))
        else:
            _print_summary("check", check_lake(data_dir))
    except PipelineError as error:
        print(f"nba-pipeline: {error}", file=sys.stderr)
        return 1
    return 0
