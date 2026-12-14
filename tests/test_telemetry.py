import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from telemetry import MAX_BULK_READINGS
from telemetry.main import app

READING = {
    "satelliteId": "SAT-01",
    "timestamp": "2026-12-12T10:30:00Z",
    "altitude": 550,
    "velocity": 7.6,
    "status": "healthy",
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("TELEMETRY_SNAPSHOT_PATH", raising=False)
    monkeypatch.delenv("TELEMETRY_SAMPLE_PATH", raising=False)
    with TestClient(app) as test_client:
        yield test_client


def test_create_read_and_delete(client):
    # The Location header points to the new reading, and deletion leaves its ID unused.
    assert client.get("/telemetry").json() == []

    response = client.post("/telemetry", json=READING)
    assert response.status_code == 201
    entry = response.json()
    assert entry == {**READING, "id": 1}
    location = response.headers["Location"]
    assert location == "/telemetry/1"

    response = client.get(location)
    assert response.status_code == 200
    assert response.json() == entry
    assert client.get("/telemetry").json() == [entry]

    response = client.delete(location)
    assert response.status_code == 204
    assert response.content == b""
    assert client.get(location).status_code == 404
    assert client.delete(location).status_code == 404
    assert client.get("/telemetry").json() == []
    assert client.post("/telemetry", json=READING).json()["id"] > entry["id"]


def test_bulk_ingest_creates_readings_in_order_and_normalizes_timestamps(client):
    # Bulk rows get the same validation, IDs, and UTC timestamps as single rows.
    batch = [READING, {**READING, "satelliteId": " SAT-02 ", "timestamp": "2026-12-12T04:31:00-06:00"}]
    response = client.post("/telemetry/bulk", json=batch)
    assert response.status_code == 201
    assert response.json() == {"created": 2}
    assert client.get("/telemetry").json() == [
        {**READING, "id": 1},
        {**READING, "id": 2, "satelliteId": "SAT-02", "timestamp": "2026-12-12T10:31:00Z"},
    ]
    assert client.get("/telemetry/2").status_code == 200


def test_bulk_ingest_accepts_the_maximum_batch(client):
    # The maximum batch is accepted and every reading becomes queryable.
    response = client.post("/telemetry/bulk", json=[READING] * MAX_BULK_READINGS)
    assert response.status_code == 201
    assert response.json() == {"created": MAX_BULK_READINGS}
    assert client.get("/telemetry/dashboard?limit=1").json()["total"] == MAX_BULK_READINGS


@pytest.mark.parametrize(
    ("batch", "location"),
    [
        ([], ["body"]),
        (READING, ["body"]),
        ([READING] * (MAX_BULK_READINGS + 1), ["body"]),
        ([READING, {**READING, "altitude": -1}], ["body", 1, "altitude"]),
    ],
    ids=["empty", "object", "over-limit", "invalid-reading"],
)
def test_bulk_ingest_rejects_invalid_batches_without_saving_rows(client, batch, location):
    # Validation reports the batch or reading index and leaves the database empty.
    response = client.post("/telemetry/bulk", json=batch)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == location
    assert client.get("/telemetry").json() == []


def test_bulk_ingest_rolls_back_on_insert_failure(client):
    # A storage error after the first insert rolls back every row in that request.
    assert client.post("/telemetry", json=READING).status_code == 201
    app.state.telemetry_store.connection.execute(
        """
        CREATE TEMP TRIGGER reject_bulk_test
        BEFORE INSERT ON telemetry WHEN NEW.satellite_id = 'REJECT-TEST'
        BEGIN
            SELECT RAISE(ABORT, 'test bulk rejection');
        END
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="test bulk rejection"):
        client.post("/telemetry/bulk", json=[READING, {**READING, "satelliteId": "REJECT-TEST"}])
    assert client.get("/telemetry").json() == [{**READING, "id": 1}]
    assert client.post("/telemetry/bulk", json=[READING]).json() == {"created": 1}


def test_bulk_delete_filters_by_exact_satellite_id(client):
    # The same SCID can match several readings, with other SCIDs and case variants preserved.
    batch = [{**READING, "satelliteId": scid} for scid in ("SAT-01", "SAT-02", "SAT-01", "sat-01")]
    assert client.post("/telemetry/bulk", json=batch).status_code == 201

    response = client.delete("/telemetry/bulk", params={"satelliteId": "SAT-01"})
    assert response.status_code == 200
    assert response.json() == {"deleted": 2}
    assert [entry["id"] for entry in client.get("/telemetry").json()] == [2, 4]
    assert client.delete("/telemetry/bulk", params={"satelliteId": "SAT-01"}).json() == {"deleted": 0}


def test_bulk_delete_all_preserves_the_id_sequence(client):
    # Deleting the full collection returns the affected count and keeps IDs increasing.
    assert client.post("/telemetry/bulk", json=[READING, READING]).status_code == 201
    response = client.delete("/telemetry/bulk", params={"all": "true"})
    assert response.status_code == 200
    assert response.json() == {"deleted": 2}
    assert client.get("/telemetry").json() == []
    assert client.delete("/telemetry/bulk", params={"all": "true"}).json() == {"deleted": 0}
    assert client.post("/telemetry", json=READING).json()["id"] > 2


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"satelliteId": " "},
        {"all": "false"},
        {"all": "true", "satelliteId": "SAT-01"},
        {"all": "true", "scid": "SAT-01"},
    ],
    ids=["no-scope", "blank-id", "all-false", "both-scopes", "unknown-filter"],
)
def test_bulk_delete_rejects_invalid_scope_without_removing_rows(client, params):
    # A missing, conflicting, or invalid scope leaves the collection intact.
    assert client.post("/telemetry", json=READING).status_code == 201
    assert client.delete("/telemetry/bulk", params=params).status_code == 422
    assert client.get("/telemetry").json() == [{**READING, "id": 1}]


def test_filters_and_pagination(client):
    # Exact, case-sensitive filters apply before offset and limit in ascending ID order.
    for satellite_id, status in [
        ("SAT-01", "healthy"),
        ("SAT-02", "critical"),
        ("SAT-01", "critical"),
        ("SAT-01", "critical"),
    ]:
        assert client.post(
            "/telemetry", json={**READING, "satelliteId": satellite_id, "status": status}
        ).status_code == 201

    for params, expected_ids in [
        ({}, [1, 2, 3, 4]),
        ({"satelliteId": "SAT-01"}, [1, 3, 4]),
        ({"status": "critical"}, [2, 3, 4]),
        ({"status": "Critical"}, []),
        ({"satelliteId": "' OR 1=1 --"}, []),
        ({"satelliteId": "SAT-01", "status": "critical", "limit": 1}, [3]),
        ({"satelliteId": "SAT-01", "status": "critical", "limit": 1, "offset": 1}, [4]),
        ({"offset": 2}, [3, 4]),
        ({"limit": 1, "offset": 10}, []),
    ]:
        response = client.get("/telemetry", params=params)
        assert response.status_code == 200
        assert [entry["id"] for entry in response.json()] == expected_ids


def test_dashboard_page_filters_before_sorting_and_keeps_all_filter_options(client):
    for satellite, status, altitude in [
        ("SAT-01", "healthy", 500), ("SAT-02", "Critical", 700),
        ("SAT-01", "critical", 600), ("NOVA-03", "warning", 800),
    ]:
        client.post("/telemetry", json={**READING, "satelliteId": satellite, "status": status, "altitude": altitude})

    params = {
        "satellite": "sat-", "satelliteId": ["SAT-01", "SAT-02"],
        "status": ["critical", "warning"], "sort": "altitude", "direction": "descending", "limit": 1,
    }
    page = client.get("/telemetry/dashboard", params=params).json()
    assert page["total"] == 4
    assert page["matched"] == 2
    assert page["satelliteIds"] == ["NOVA-03", "SAT-01", "SAT-02"]
    assert page["statuses"] == ["critical", "healthy", "warning"]
    assert [entry["id"] for entry in page["records"]] == [2]
    assert client.get("/telemetry/dashboard", params={**params, "offset": 1}).json()["records"][0]["id"] == 3


def test_dashboard_filters_inclusive_time_range_before_paging(client):
    for timestamp in [
        "2026-12-12T10:29:59.999999Z", "2026-12-12T10:30:00Z",
        "2026-12-12T10:31:00.999999Z", "2026-12-12T10:31:01Z",
    ]:
        assert client.post("/telemetry", json={**READING, "timestamp": timestamp}).status_code == 201

    params = {"start": "2026-12-12T03:30:00-07:00", "end": "2026-12-12T10:31:00.999999Z", "limit": 1}
    page = client.get("/telemetry/dashboard", params=params).json()
    assert page["total"] == 4
    assert page["matched"] == 2
    assert [record["id"] for record in page["records"]] == [3]
    next_page = client.get("/telemetry/dashboard", params={**params, "offset": 1, "asOfId": page["asOfId"]}).json()
    assert [record["id"] for record in next_page["records"]] == [2]
    assert client.get("/telemetry/dashboard", params={**params, "start": "2026-12-13T00:00:00Z"}).status_code == 422


def test_dashboard_snapshot_excludes_new_records_until_refresh_and_clamps_deleted_pages(client):
    for _ in range(2):
        client.post("/telemetry", json=READING)
    original = client.get("/telemetry/dashboard", params={"limit": 1}).json()
    assert [entry["id"] for entry in original["records"]] == [2]

    client.post("/telemetry", json=READING)
    params = {"limit": 1, "offset": 1, "asOfId": original["asOfId"]}
    page = client.get("/telemetry/dashboard", params=params).json()
    assert page["total"] == 2
    assert page["records"][0]["id"] == 1
    assert client.get("/telemetry/dashboard", params={"limit": 1}).json()["records"][0]["id"] == 3

    client.delete("/telemetry/1")
    page = client.get("/telemetry/dashboard", params=params).json()
    assert page["offset"] == 0
    assert page["matched"] == 1
    assert page["records"][0]["id"] == 2


def test_dashboard_search_respects_snapshot_and_exact_satellite_filters(client):
    # Substring search is case-insensitive and combines with exact IDs inside the selected snapshot.
    for satellite_id in ("SAT-Å1", "sat-å2", "NOVA-03", "NOVA-Å4"):
        assert client.post("/telemetry", json={**READING, "satelliteId": satellite_id}).status_code == 201

    for filters, expected_ids in [
        ({"satellite": "å"}, [2, 1]),
        ({"satellite": "Å", "satelliteId": ["sat-å2", "NOVA-03"]}, [2]),
        ({"satellite": "Å", "satelliteId": "SAT-Å2"}, []),
        ({"satellite": "a"}, [3, 2, 1]),
        ({"satellite": "missing"}, []),
    ]:
        response = client.get("/telemetry/dashboard", params={"asOfId": 3, **filters})
        assert response.status_code == 200
        page = response.json()
        assert page["total"] == 3
        assert page["matched"] == len(expected_ids)
        assert [entry["id"] for entry in page["records"]] == expected_ids


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        ("2026-12-12T23:45:00-07:00", "2026-12-13T06:45:00Z"),
        ("2026-12-12T00:15:00.123456+05:30", "2026-12-11T18:45:00.123456Z"),
        ("2026-12-12T00:15+0530", "2026-12-11T18:45:00Z"),
        ("2026-12-12T00:15+05", "2026-12-11T19:15:00Z"),
    ],
)
def test_timestamp_normalization(client, timestamp, expected):
    # POST, detail GET, and list GET all return the same UTC timestamp with a Z suffix.
    response = client.post("/telemetry", json={**READING, "timestamp": timestamp})
    assert response.status_code == 201
    assert response.json()["timestamp"] == expected
    assert client.get(response.headers["Location"]).json()["timestamp"] == expected
    assert client.get("/telemetry").json()[0]["timestamp"] == expected


@pytest.mark.parametrize("field", READING)
def test_fields_are_required(client, field):
    # Omitting any required field produces a 422 that identifies the missing field.
    reading = {key: value for key, value in READING.items() if key != field}
    response = client.post("/telemetry", json=reading)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("satelliteId", ""),
        ("satelliteId", 1),
        ("status", " \t"),
        ("status", None),
        ("timestamp", ""),
        ("timestamp", "2026-12-12"),
        ("timestamp", "2026-12-12T10:30:00"),
        ("timestamp", "2026-02-30T10:30:00Z"),
        ("timestamp", "2026-12-12T10:30:00+01:60"),
        ("timestamp", "0001-01-01T00:00:00+01:00"),
        ("timestamp", 1797071400),
        ("altitude", 0),
        ("altitude", "550"),
        ("altitude", True),
        ("velocity", -1),
        ("velocity", ""),
    ],
)
def test_invalid_fields(client, field, value):
    # Invalid field values produce a field-specific 422 and leave the database empty.
    response = client.post("/telemetry", json={**READING, field: value})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    assert client.get("/telemetry").json() == []


def test_overflowing_json_number(client):
    # A JSON number that parses as infinity still gets a serializable 422 response.
    response = client.post(
        "/telemetry",
        content='{"satelliteId":"SAT-01","timestamp":"2026-12-12T10:30:00Z",'
        '"altitude":1e999,"velocity":7.6,"status":"healthy"}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "altitude"]


@pytest.mark.parametrize(
    "path",
    [
        "?limit=0",
        "?limit=1001",
        "?offset=-1",
        "?offset=9223372036854775808",
        "?status=",
        "/0",
        "/abc",
        "/9223372036854775808",
    ],
)
def test_invalid_query_and_path_parameters(client, path):
    # Invalid pagination, status filters, and reading IDs produce a 422.
    assert client.get(f"/telemetry{path}").status_code == 422


def test_sample_loads_when_snapshot_is_missing_or_empty(monkeypatch, tmp_path):
    sample_path = tmp_path / "sample.jsonl"
    latest = datetime(2020, 4, 1, tzinfo=UTC)
    span = timedelta(days=91)
    sample_path.write_text(
        "".join(
            json.dumps({**READING, "timestamp": timestamp.isoformat()}) + "\n"
            for timestamp in (latest - span, latest)
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TELEMETRY_SAMPLE_PATH", str(sample_path))
    monkeypatch.setenv("TELEMETRY_SNAPSHOT_PATH", str(tmp_path / "stored.db"))

    with TestClient(app) as client:
        records = client.get("/telemetry").json()
        assert len(records) == 2
        first, last = (datetime.fromisoformat(record["timestamp"]) for record in records)
        assert last - first == span
        assert timedelta(0) <= datetime.now(UTC) - last < timedelta(seconds=10)

    with TestClient(app) as client:
        assert client.get("/telemetry").json() == records
        assert client.delete("/telemetry/bulk?all=true").json() == {"deleted": 2}

    with TestClient(app) as client:
        # An empty snapshot is repopulated from the configured sample.
        assert len(client.get("/telemetry").json()) == 2


def test_snapshot_saves_on_shutdown_and_restores_on_startup(monkeypatch, tmp_path):
    # The snapshot preserves saved rows, deletions, and the ID sequence across restarts.
    snapshot_path = tmp_path / "data" / "telemetry.snapshot.db"
    monkeypatch.setenv("TELEMETRY_SNAPSHOT_PATH", str(snapshot_path))

    with TestClient(app) as client:
        saved = client.post("/telemetry", json=READING)
        assert saved.status_code == 201
        deleted = client.post("/telemetry", json=READING)
        assert deleted.status_code == 201
        assert client.delete(deleted.headers["Location"]).status_code == 204
        assert not snapshot_path.exists()

    original_snapshot = snapshot_path.read_bytes()
    with TestClient(app) as client:
        assert client.get(saved.headers["Location"]).json() == saved.json()
        assert client.get("/telemetry").json() == [saved.json()]
        new_reading = client.post("/telemetry", json=READING)
        assert new_reading.status_code == 201
        assert new_reading.json()["id"] > deleted.json()["id"]
        assert snapshot_path.read_bytes() == original_snapshot

    with TestClient(app) as client:
        assert client.get("/telemetry").json() == [saved.json(), new_reading.json()]


def test_snapshot_save_failure_keeps_the_previous_snapshot(monkeypatch, tmp_path):
    # A failed replacement leaves the last successful snapshot intact.
    snapshot_path = tmp_path / "telemetry.snapshot.db"
    monkeypatch.setenv("TELEMETRY_SNAPSHOT_PATH", str(snapshot_path))

    with TestClient(app) as client:
        assert client.post("/telemetry", json=READING).status_code == 201
    original_snapshot = snapshot_path.read_bytes()

    def fail_replace(path, target):
        raise OSError("snapshot replacement failed")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        with pytest.raises(OSError, match="snapshot replacement failed"):
            with TestClient(app) as client:
                assert client.post("/telemetry", json=READING).status_code == 201
    assert snapshot_path.read_bytes() == original_snapshot
    assert list(tmp_path.iterdir()) == [snapshot_path]


def test_corrupt_snapshot_fails_startup_without_overwriting_it(monkeypatch, tmp_path):
    # An invalid existing snapshot stops startup and stays available for recovery.
    snapshot_path = tmp_path / "telemetry.snapshot.db"
    corrupt = b"this is not a SQLite database"
    snapshot_path.write_bytes(corrupt)
    monkeypatch.setenv("TELEMETRY_SNAPSHOT_PATH", str(snapshot_path))

    with pytest.raises(sqlite3.DatabaseError, match="not a database"):
        with TestClient(app):
            pass

    assert snapshot_path.read_bytes() == corrupt


def test_in_memory_database_is_reset_on_restart(monkeypatch, tmp_path):
    # The default database shares readings across requests and starts empty on restart.
    monkeypatch.delenv("TELEMETRY_SNAPSHOT_PATH", raising=False)
    former_database_path = tmp_path / "telemetry.db"
    monkeypatch.setenv("TELEMETRY_DB_PATH", str(former_database_path))
    with TestClient(app) as client:
        response = client.post("/telemetry", json=READING)
        assert response.status_code == 201
        assert client.get(response.headers["Location"]).json() == response.json()

    with TestClient(app) as client:
        assert client.get("/telemetry").json() == []
    assert not former_database_path.exists()
