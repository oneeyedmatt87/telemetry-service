"""Generate demo readings from a running MVP 2 catalog."""

import argparse
import gzip
import json
import random
from datetime import UTC, datetime, timedelta
from getpass import getpass
from http.cookiejar import CookieJar
from itertools import islice
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from . import BATCH_LIMIT

DEFAULT_RANGE = (0, 100)


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("Expected a positive integer.")
    return value


def readings(series, start, samples, interval):
    for index in range(samples):
        timestamp = (start + index * interval).isoformat(timespec="seconds")
        for scid, mnemonic, definition in series:
            if definition["kind"] == "enum":
                value = random.choice(definition["values"])
            else:
                low, high = definition.get("sample_range") or DEFAULT_RANGE
                fraction = random.random()
                value = (1 - fraction) * low + fraction * high
            yield {"scid": scid, "mnemonic": mnemonic, "timestamp": timestamp, "value": value}


def write_jsonl(path, series, start, samples, interval):
    """Write generated readings as JSONL without holding the dataset in memory."""
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "wt", encoding="utf-8") as output:
        count = 0
        for reading in readings(series, start, samples, interval):
            output.write(json.dumps(reading, allow_nan=False, separators=(",", ":")) + "\n")
            count += 1
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username", nargs="?", help="MVP 2 operator or admin account (API submission only)")
    parser.add_argument("--url", default="http://127.0.0.1:8080/api", help="MVP 2 API base URL")
    parser.add_argument("--samples", type=positive_int, default=60, help="readings per series (default: 60)")
    parser.add_argument("--interval", type=positive_int, default=30, help="seconds between readings (default: 30)")
    parser.add_argument("--output", type=Path, help="write JSONL locally instead of submitting to the API; use .gz to compress")
    args = parser.parse_args()

    end = datetime.now(UTC).replace(microsecond=0)
    try:
        interval = timedelta(seconds=args.interval)
        start = end - (args.samples - 1) * interval
    except OverflowError:
        parser.error("Samples and interval produce a time range outside the supported dates.")

    if args.output:
        try:
            from .catalog import load_catalog

            catalog = load_catalog().model_dump(mode="json")
            series = [
                (scid, mnemonic, catalog["mnemonics"][mnemonic])
                for scid, mnemonics in catalog["spacecraft"].items()
                for mnemonic in mnemonics
            ]
            count = write_jsonl(args.output, series, start, args.samples, interval)
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.exit(1, f"Could not write sample data: {error}\n")
        print(f"Wrote {count:,} readings across {len(series)} series to {args.output}.")
        print(f"UTC range: {start.isoformat()} to {end.isoformat()}")
        return

    if not args.username:
        parser.error("username is required when submitting readings to the API.")

    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    base = args.url.rstrip("/")

    def request(path, payload=None):
        data = None if payload is None else json.dumps(payload, allow_nan=False).encode()
        headers = {} if data is None else {
            "Content-Type": "application/json", "X-Telemetry-Request": "1",
        }
        try:
            with opener.open(Request(base + path, data=data, headers=headers), timeout=30) as response:
                return json.load(response)
        except HTTPError as error:
            with error:
                try:
                    detail = json.load(error).get("detail", error.reason)
                except (ValueError, AttributeError):
                    detail = error.reason
            raise ValueError(f"{path} returned HTTP {error.code}: {detail}") from error

    accepted = 0
    try:
        account = request("/auth/login", {"username": args.username, "password": getpass("Password: ")})
        if account["role"] not in {"operator", "admin"}:
            raise ValueError("Use an operator or admin account to submit readings.")
        catalog = request("/catalog")
        series = [
            (scid, mnemonic, catalog["mnemonics"][mnemonic])
            for scid, mnemonics in catalog["spacecraft"].items()
            for mnemonic in mnemonics
        ]
        if not series:
            raise ValueError("The catalog has no spacecraft and mnemonic pairs.")
        pending = readings(series, start, args.samples, interval)
        while batch := list(islice(pending, BATCH_LIMIT)):
            count = request("/readings", batch)["accepted"]
            if count != len(batch):
                raise ValueError(f"The API reported {count} accepted readings for a batch of {len(batch)}.")
            accepted += count
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Generation stopped after {accepted:,} confirmed readings. {error}\n")

    print(f"Queued {accepted:,} readings across {len(series)} series.")
    print(f"UTC range: {start.isoformat()} to {end.isoformat()}")


if __name__ == "__main__":
    main()
