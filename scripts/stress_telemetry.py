import argparse
import heapq
import math
import time
from _thread import LockType
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from threading import Lock

from scripts.telemetry_client import (
    DEFAULT_BASE_URL,
    describe_result,
    mock_reading,
    positive_int,
    post_reading,
    telemetry_url,
)


@dataclass
class ScidLoad:
    interval: float
    scheduled: int
    next_send: float = 0
    lock: LockType = field(default_factory=Lock)
    outcomes: Counter[int | str] = field(default_factory=Counter)


def positive_seconds_or_rate(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def scid_rate(value: str) -> tuple[str, float]:
    satellite_id, separator, rate = value.rpartition("=")
    if not separator or not satellite_id.strip():
        raise argparse.ArgumentTypeError("expected SCID=READINGS_PER_SECOND")
    return satellite_id.strip(), positive_seconds_or_rate(rate)


def paced_post(url: str, satellite_id: str, stream: ScidLoad, deadline: float) -> int | str | None:
    reading = mock_reading(satellite_id=satellite_id)
    with stream.lock:
        now = time.monotonic()
        due = max(now, stream.next_send)
        if due >= deadline:
            return None
        if due > now:
            time.sleep(due - now)
        now = time.monotonic()
        if now >= deadline:
            return None
        stream.next_send = now + stream.interval
    return post_reading(url, reading)


def run_load(url: str, duration: float, streams: dict[str, ScidLoad], workers: int) -> int:
    pending = {}
    started = time.monotonic()
    deadline = started + duration
    next_report = started + 5
    due_streams = [(started, satellite_id) for satellite_id in streams]
    heapq.heapify(due_streams)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            completed, _ = wait(pending, timeout=0)
            for future in completed:
                stream = streams[pending.pop(future)]
                result = future.result()
                if result is not None:
                    stream.outcomes[result] += 1
            if now >= next_report:
                counts = ", ".join(f"{scid} {stream.outcomes[201]:,} created" for scid, stream in streams.items())
                print(f"{now - started:.1f}s elapsed. {counts}. In flight {len(pending)}.", flush=True)
                next_report = now + 5
            if len(pending) == workers:
                timeout = max(0, min(deadline, next_report) - time.monotonic())
                wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
                continue

            due, satellite_id = due_streams[0]
            if due > now:
                time.sleep(max(0, min(due, next_report, deadline) - time.monotonic()))
                continue
            stream = streams[satellite_id]
            # Schedule from the current time so a late SCID never sends a catch-up burst.
            heapq.heapreplace(due_streams, (now + stream.interval, satellite_id))
            pending[executor.submit(paced_post, url, satellite_id, stream, deadline)] = satellite_id
        for future, satellite_id in pending.items():
            result = future.result()
            if result is not None:
                streams[satellite_id].outcomes[result] += 1

    elapsed = time.monotonic() - started
    outcomes = Counter()
    scheduled = 0
    for satellite_id, stream in streams.items():
        outcomes.update(stream.outcomes)
        scheduled += stream.scheduled
        sent = stream.outcomes.total()
        print(f"{satellite_id} ({1 / stream.interval:g} Hz cap) scheduled {stream.scheduled:,}, "
              f"sent {sent:,}, created {stream.outcomes[201]:,}, skipped {stream.scheduled - sent:,}.")
    sent = outcomes.total()
    created = outcomes[201]
    skipped = scheduled - sent
    print(f"Scheduled {scheduled}, sent {sent}, created {created}, failed {sent - created}, skipped {skipped}.")
    print(f"Elapsed {elapsed:.2f}s including in-flight requests. Created {created / elapsed:.1f} readings/s.")
    for result, count in outcomes.items():
        print(f"  {describe_result(result)}: {count}")
    return int(created != scheduled)


def main() -> int:
    parser = argparse.ArgumentParser(description="Stress-test POST /telemetry on a running API.")
    parser.add_argument("--base-url", type=telemetry_url, default=DEFAULT_BASE_URL)
    parser.add_argument("--duration", required=True, type=positive_seconds_or_rate, help="sending window in seconds")
    rates = parser.add_mutually_exclusive_group(required=True)
    rates.add_argument("--scid-rate", action="append", type=scid_rate, metavar="SCID=HZ",
                       help="maximum POSTs per second for a SCID (repeat for multiple SCIDs)")
    rates.add_argument("--rate", type=positive_seconds_or_rate, help="maximum POSTs per second for SAT-01")
    parser.add_argument("--workers", type=positive_int, default=16, help="maximum in-flight requests (default: 16)")
    args = parser.parse_args()

    streams = {}
    for satellite_id, rate in args.scid_rate or [("SAT-01", args.rate)]:
        if satellite_id in streams:
            parser.error(f"duplicate rate for {satellite_id}")
        slots = args.duration * rate
        if not math.isfinite(slots) or slots == 0:
            parser.error("duration times each SCID rate must be finite and positive")
        streams[satellite_id] = ScidLoad(1 / rate, math.ceil(slots))
    return run_load(args.base_url, args.duration, streams, args.workers)


if __name__ == "__main__":
    raise SystemExit(main())
