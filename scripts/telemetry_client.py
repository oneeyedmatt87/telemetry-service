import argparse
import json
import random
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
MOCK_SATELLITE_IDS = tuple(f"SAT-{number:02d}" for number in range(1, 9))


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def telemetry_url(base_url: str) -> str:
    try:
        parts = urlsplit(base_url)
        # Accessing port validates any explicit port in the URL.
        if parts.port == 0 or parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError
        if parts.query or parts.fragment or parts.username is not None:
            raise ValueError
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected an HTTP(S) base URL") from error
    return parts._replace(path=parts.path.rstrip("/") + "/telemetry").geturl()


def mock_reading(
    timestamp: datetime | None = None, *, satellite_id: str | None = None
) -> dict[str, object]:
    if timestamp is None:
        timestamp = datetime.now(UTC)
    return {
        "satelliteId": satellite_id or random.choice(MOCK_SATELLITE_IDS),
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "altitude": round(random.uniform(400, 800), 2),
        "velocity": round(random.uniform(7, 8), 3),
        "status": random.choice(("healthy", "warning", "critical")),
    }


def post_reading(url: str, reading: dict[str, object] | None = None) -> int | str:
    return _post_json(url, reading if reading is not None else mock_reading(), timeout=5)


def post_batch(url: str, readings: list[dict[str, object]]) -> int | str:
    return _post_json(f"{url}/bulk", readings, timeout=30)


def _post_json(url: str, payload: dict[str, object] | list[dict[str, object]], timeout: float) -> int | str:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            response.read()
            return response.status
    except HTTPError as error:
        error.close()
        return error.code
    except (OSError, HTTPException) as error:
        return f"Request error: {error}"


def describe_result(result: int | str) -> str:
    return f"HTTP {result}" if isinstance(result, int) else result
