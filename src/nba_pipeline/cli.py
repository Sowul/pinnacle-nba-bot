from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from nba_pipeline.lake import check_lake, rebuild_lake
from nba_pipeline.models import PipelineError
from nba_pipeline.sources import collect_raw_date


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD") from error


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
        elif arguments.command == "rebuild":
            _print_summary("rebuild", rebuild_lake(data_dir))
        else:
            _print_summary("check", check_lake(data_dir))
    except PipelineError as error:
        print(f"nba-pipeline: {error}", file=sys.stderr)
        return 1
    return 0
