import argparse
import json
import random
import sys
import time
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

from scripts.telemetry_client import (
    DEFAULT_BASE_URL,
    MOCK_SATELLITE_IDS,
    describe_result,
    mock_reading,
    positive_int,
    post_batch,
    post_reading,
    telemetry_url,
)
from telemetry import MAX_BULK_READINGS

DEFAULT_WORKERS = 100


def generated_readings(
    count: int, *, interval_seconds: int = 1, satellite_ids: tuple[str, ...] = MOCK_SATELLITE_IDS,
    one_per_tick: bool = False, span_days: int | None = None,
) -> Iterator[dict[str, object]]:
    interval = timedelta(seconds=interval_seconds)
    readings_per_tick = 1 if one_per_tick else len(satellite_ids)
    elapsed_ticks = (count - 1) // readings_per_tick
    if span_days is not None and elapsed_ticks < 1:
        raise ValueError("--span-days requires at least two generated timestamps")
    span = interval * elapsed_ticks if span_days is None else timedelta(days=span_days)
    start = datetime.now(UTC).replace(microsecond=0) - span

    # Emit at most one reading per SCID per tick; different SCIDs may share the timestamp.
    for tick, offset in enumerate(range(0, count, readings_per_tick)):
        elapsed = interval * tick if span_days is None else span * tick / elapsed_ticks
        timestamp = start + elapsed
        batch_size = min(readings_per_tick, count - offset)
        for satellite_id in random.sample(satellite_ids, batch_size):
            yield mock_reading(timestamp, satellite_id=satellite_id)


def generate_file(path: Path, count: int, readings: Iterator[dict[str, object]]) -> None:
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"{path} already exists")

    # Publish the completed file in one step without overwriting an existing file.
    with TemporaryDirectory(dir=path.parent) as staging:
        draft = Path(staging) / path.name
        with draft.open("w", encoding="utf-8") as output:
            for reading in readings:
                output.write(json.dumps(reading) + "\n")
        path.hardlink_to(draft)
    print(f"Wrote {count:,} readings to {path}.")


def read_file(source: TextIO) -> Iterator[tuple[int, dict[str, object]]]:
    for line_number, line in enumerate(source, start=1):
        if not line.strip():
            continue
        try:
            reading = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValueError(f"line {line_number} contains invalid JSON ({error.msg})") from error
        if not isinstance(reading, dict):
            raise ValueError(f"line {line_number} must contain a JSON object")
        yield line_number, reading


def upload_readings(
    url: str, readings: Iterator[tuple[int, dict[str, object]]], workers: int,
    item: str, batch_size: int | None = None,
) -> int:
    started = time.monotonic()
    created = 0
    failures = 0
    input_error = None
    exhausted = False
    pending = {}
    next_report = started + 5
    chunk_size = batch_size or 1
    with ThreadPoolExecutor(max_workers=workers) as executor:
        while True:
            while not exhausted and not failures and len(pending) < workers:
                try:
                    batch = list(islice(readings, chunk_size))
                except (OSError, ValueError, OverflowError) as error:
                    input_error = error
                    exhausted = True
                    break
                if not batch:
                    exhausted = True
                    break

                first, last = batch[0][0], batch[-1][0]
                label = f"{item} {first}" if first == last else f"{item}s {first}-{last}"
                if batch_size is None:
                    request = executor.submit(post_reading, url, batch[0][1])
                else:
                    request = executor.submit(post_batch, url, [reading for _, reading in batch])
                pending[request] = (label, len(batch))
            if not pending:
                break

            completed, _ = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            for request in completed:
                label, reading_count = pending.pop(request)
                result = request.result()
                if result == 201:
                    created += reading_count
                else:
                    failures += reading_count
                    print(f"{label} failed ({describe_result(result)}).", file=sys.stderr)
            now = time.monotonic()
            if now >= next_report:
                print(f"Created {created:,} at {created / (now - started):.1f}/s. "
                      f"Failed {failures:,}. Requests in flight {len(pending)}.", flush=True)
                next_report = now + 5

    if input_error is not None:
        print(f"Input error ({input_error}).", file=sys.stderr)
    elapsed = time.monotonic() - started
    print(f"Created {created:,} readings in {elapsed:.2f}s ({created / elapsed:.1f}/s). Failed {failures:,}.")
    return int(bool(failures or input_error))


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate or send mock telemetry readings.")
    files = parser.add_mutually_exclusive_group()
    files.add_argument("--output", type=Path, help="write mock readings to a new JSONL file")
    files.add_argument("--input", type=Path, help="import a JSONL file using concurrent POSTs")
    parser.add_argument("--base-url", type=telemetry_url, default=DEFAULT_BASE_URL)
    parser.add_argument("--count", type=positive_int, help="readings to generate (default: 100)")
    cadence = parser.add_mutually_exclusive_group()
    cadence.add_argument("--interval-seconds", type=positive_int, help="seconds between generated timestamps (default: 1)")
    cadence.add_argument("--span-days", type=positive_int, help="spread generated timestamps evenly across this many days")
    parser.add_argument("--satellites", type=positive_int, help="number of mock spacecraft IDs (default: 8)")
    parser.add_argument("--one-per-tick", action="store_true", help="emit one reading per timestamp across all spacecraft IDs")
    parser.add_argument("--batch-size", type=positive_int,
                        help=f"use bulk POSTs with up to {MAX_BULK_READINGS:,} readings per request")
    parser.add_argument("--workers", type=positive_int,
                        help="maximum concurrent POSTs (default: 1 for bulk, 100 otherwise)")
    args = parser.parse_args()
    if args.batch_size is not None:
        if args.output is not None:
            parser.error("--batch-size applies when uploading readings")
        if args.batch_size > MAX_BULK_READINGS:
            parser.error(f"--batch-size must be at most {MAX_BULK_READINGS}")
    workers = args.workers or (1 if args.batch_size is not None else DEFAULT_WORKERS)

    if args.input is not None:
        if args.count is not None:
            parser.error("--count applies when generating readings")
        if args.interval_seconds is not None or args.span_days is not None or args.satellites is not None or args.one_per_tick:
            parser.error("cadence and satellite options apply when generating readings")
        try:
            with args.input.open(encoding="utf-8") as source:
                return upload_readings(args.base_url, read_file(source), workers, "Line", args.batch_size)
        except OSError as error:
            parser.exit(1, f"Could not read {args.input}. {error}\n")

    count = args.count if args.count is not None else 100
    satellite_ids = (MOCK_SATELLITE_IDS if args.satellites is None
                     else tuple(f"SAT-{number:02d}" for number in range(1, args.satellites + 1)))
    readings = generated_readings(
        count, interval_seconds=args.interval_seconds or 1, satellite_ids=satellite_ids,
        one_per_tick=args.one_per_tick, span_days=args.span_days,
    )
    if args.output is not None:
        try:
            generate_file(args.output, count, readings)
        except (OSError, OverflowError, ValueError) as error:
            parser.exit(1, f"Could not write {args.output}. {error}\n")
        return 0
    return upload_readings(
        args.base_url, enumerate(readings, 1), workers, "Reading", args.batch_size
    )


if __name__ == "__main__":
    raise SystemExit(main())
