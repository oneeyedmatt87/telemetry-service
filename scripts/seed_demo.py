import json
from urllib.request import urlopen

from scripts.seed_telemetry import generated_readings
from scripts.telemetry_client import DEFAULT_BASE_URL, describe_result, post_batch


def main() -> int:
    url = f"{DEFAULT_BASE_URL}/telemetry"
    try:
        with urlopen(f"{url}?limit=1", timeout=5) as response:
            has_readings = bool(json.load(response))
    except (OSError, ValueError) as error:
        print(f"Could not read telemetry. Check that the Compose API is running. {error}")
        return 1

    if has_readings:
        print("The database already contains telemetry. Sample data skipped.")
        return 0

    readings = list(generated_readings(12))
    result = post_batch(url, readings)
    if result != 201:
        print(f"Could not load sample telemetry ({describe_result(result)}).")
        return 1

    print(f"Loaded {len(readings)} sample readings. Refresh the dashboard to see them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
