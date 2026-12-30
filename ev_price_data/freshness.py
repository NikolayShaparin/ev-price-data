"""Tells the weekly workflow which published places near chargers were already collected this week.

A run that failed in one part is repeated on the next day. The other part need not be collected again then.
"""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from . import dc_amenities
from .amenities import AmenitiesError, one_line, previous_counts


def fresh_superchargers(file: Path, now: datetime) -> bool:
    """Whether the file with places near Superchargers is usable and from this week."""
    if not previous_counts(file)[0]:
        raise AmenitiesError(f"{file} has no sites")
    return _is_of_this_week(file, now)


def fresh_other(directory: Path, now: datetime) -> bool:
    """Whether the files with places near other DC chargers are complete and from this week."""
    dc_amenities.check(directory)
    return _is_of_this_week(directory / "index.json", now)


def _is_of_this_week(file: Path, now: datetime) -> bool:
    """A week begins on Monday at midnight UTC, shortly before the weekly run, which so collects everything again.

    With a maximum age instead, files from a repeated run in midweek would be skipped by the next weekly run
    and get almost two weeks old.
    """
    try:
        created = datetime.fromisoformat(json.loads(file.read_bytes())["created"])
        if created.tzinfo is None:
            raise ValueError("time without time zone")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise AmenitiesError(f"{file} has no usable time: {type(error).__name__}: {error}") from error
    now = now.astimezone(UTC)
    monday = datetime.combine(now.date() - timedelta(days=now.weekday()), time(), UTC)
    return monday <= created <= now


def main(argv: Sequence[str] | None = None, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    """Prints a line for each part, as an output of a workflow step. Whatever cannot be used is not fresh."""
    parser = argparse.ArgumentParser(description="Tell which places near chargers are from this week.")
    parser.add_argument("--superchargers", type=Path, help="The published file, if there is one.")
    parser.add_argument("--other", type=Path, help="The published directory, if there is one.")
    args = parser.parse_args(argv)
    parts = (("superchargers", args.superchargers, fresh_superchargers), ("other", args.other, fresh_other))
    for name, path, is_fresh in parts:
        fresh = False
        if path is not None:
            try:
                fresh = is_fresh(path, clock())
            except AmenitiesError as error:
                print(one_line(error), file=sys.stderr)
        print(f"{name}={str(fresh).lower()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
