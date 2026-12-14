import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta

from scripts import seed_telemetry
from scripts.telemetry_client import MOCK_SATELLITE_IDS


def test_generated_readings_allow_shared_timestamps_with_one_hz_per_satellite():
    # Each second can contain several SCIDs, and no SCID appears twice in one second.
    satellite_count = len(MOCK_SATELLITE_IDS)
    count = 2 * satellite_count + 3
    readings = list(seed_telemetry.generated_readings(count))
    by_timestamp = defaultdict(list)
    by_satellite = defaultdict(list)
    for reading in readings:
        timestamp = datetime.fromisoformat(reading["timestamp"])
        satellite_id = reading["satelliteId"]
        by_timestamp[timestamp].append(satellite_id)
        by_satellite[satellite_id].append(timestamp)

    assert len(readings) == count
    assert [len(satellites) for satellites in by_timestamp.values()] == [satellite_count, satellite_count, 3]
    assert all(len(set(satellites)) == len(satellites) for satellites in by_timestamp.values())
    assert all(
        later - earlier >= timedelta(seconds=1)
        for times in by_satellite.values()
        for earlier, later in zip(times, times[1:])
    )


def test_import_uses_bulk_posts_with_a_short_final_batch(monkeypatch, tmp_path):
    # File uploads send full batches and preserve the final partial batch.
    readings = [{"satelliteId": f"SAT-{index:02d}"} for index in range(5)]
    source = tmp_path / "seed.jsonl"
    source.write_text("".join(json.dumps(reading) + "\n" for reading in readings), encoding="utf-8")
    batches = []

    def post_batch(url, batch):
        batches.append(batch)
        return 201

    monkeypatch.setattr(seed_telemetry, "post_batch", post_batch)
    monkeypatch.setattr(sys, "argv", ["seed_telemetry", "--input", str(source), "--batch-size", "2"])
    assert seed_telemetry.main() == 0
    assert batches == [readings[:2], readings[2:4], readings[4:]]
