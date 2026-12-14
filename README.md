# Satellite Telemetry API

FastAPI validates incoming readings and stores them in an in-memory SQLite database. Use Docker Compose to run the API with the [Satellite Telemetry Dashboard](https://github.com/oneeyedmatt87/telemetry-ui). The API can also restore a snapshot or load an optional sample at startup.

## Run with Docker Compose

Docker Compose is the recommended way to run the dashboard and API together. Install Docker with the Compose plugin, then place the `telemetry-ui` and `telemetry-service` checkouts next to each other:

```text
projects/
  telemetry-ui/
  telemetry-service/
```

From this repository, start the stack:

```sh
cd ../telemetry-ui
docker compose up --build
```

Open the [dashboard](http://127.0.0.1:8080) or [API docs](http://127.0.0.1:8080/api/docs). Press Ctrl+C to stop the foreground stack cleanly, or run `docker compose stop` from `telemetry-ui`. The API uses an in-memory SQLite database with one worker while running and saves a snapshot to the Compose data volume on graceful shutdown. A new volume starts empty; an existing snapshot is restored on startup. Compose uses the sibling `telemetry-service` checkout by default. If yours is elsewhere, set `TELEMETRY_SERVICE_DIR` in `telemetry-ui/.env`. Set `DASHBOARD_PORT` there to change the dashboard port.

On Linux, if Docker reports permission denied for `/var/run/docker.sock`, configure Docker access for your user using the [Docker Engine post-installation guidance](https://docs.docker.com/engine/install/linux-postinstall/). The sample helper also needs the current user to run Docker commands.

### Generate and load a Compose sample

The sample helper requires `python3` on the host to update `.env`. From `telemetry-ui`, run:

```sh
./scripts/generate-sample.sh
docker compose up --build
```

The helper creates or reuses a JSONL file with 80,000 readings from eight satellites over 91 days in the Compose data volume. It creates or updates `.env` with `TELEMETRY_SAMPLE_PATH`. At startup, the API loads that sample if the restored snapshot contains no telemetry; a snapshot with records takes precedence. The sample timestamps are shifted so the latest reading lands at startup. Stop the stack cleanly to save the loaded records in the snapshot.

If the stack is already running, run `docker compose up -d --build` from `telemetry-ui` after generating the sample. Compose recreates the API container when its environment changes so it receives the updated `.env` value. The sample loads only when the saved snapshot is empty.

## Run the API locally without Docker

With Python 3.12 or newer installed, run this from the project root:

```sh
python3 scripts/run_local.py
```

On Windows, use `py -3` in place of `python3`. The launcher creates or reuses `.venv`, installs the backend dependencies when needed, and starts a single Uvicorn worker. Open [Swagger UI](http://127.0.0.1:8000/docs) once the server starts. Press Ctrl+C to stop it. If port 8000 is in use, pass `--port 8001` to choose another port.

### Try it with sample data

With the server running on port 8000, open a second terminal in the project root.

```sh
python3 -m scripts.seed_telemetry --count 25 --batch-size 25
curl 'http://127.0.0.1:8000/telemetry?limit=5'
```

The seed command adds 25 readings. You can also run `GET /telemetry` from Swagger UI.

### Manual setup

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn telemetry.main:app --workers 1
```

### Save and restore an optional snapshot

Set `TELEMETRY_SNAPSHOT_PATH` to restore a SQLite snapshot at startup and save a new one after a graceful shutdown. Relative paths are resolved from the directory where you start the app. Without a snapshot or configured sample, startup begins with an empty database.

```sh
TELEMETRY_SNAPSHOT_PATH=data/mission-a.snapshot.db python3 scripts/run_local.py
```

Requests use the in-memory database throughout the session. Press Ctrl+C or send SIGTERM, then wait for shutdown to complete. The app writes a new snapshot before replacing the previous file. A forced exit can lose readings added since the last successful snapshot. Keep a separate path for each independently running instance.

If you used the former `TELEMETRY_DB_PATH` setting, shut down the old server cleanly and copy its database to a new path before starting with `TELEMETRY_SNAPSHOT_PATH`.

## API

| Method and path | Behavior |
| --- | --- |
| `GET /telemetry` | Returns a JSON array ordered by ID, ascending. Optional `satelliteId` and `status` filters are exact and case-sensitive. Both must match when supplied together. |
| `GET /telemetry/dashboard` | Returns a sorted, filtered page with overall and matching counts, distinct filter values, and a record ID to reuse across page requests. |
| `POST /telemetry` | Creates a reading and returns `201`, the reading with its generated integer ID, and a `Location` header for the new resource. |
| `POST /telemetry/bulk` | Creates 1 to 5,000 readings in one transaction and returns `201` with the count created. |
| `DELETE /telemetry/bulk` | Deletes readings for one satellite or the entire collection and returns `200` with the count deleted. |
| `GET /telemetry/{id}` | Returns the reading or `404` if the ID is missing. |
| `DELETE /telemetry/{id}` | Returns `204` with an empty body, or `404` if the ID is missing. |

All five POST fields are required. `satelliteId` and `status` are trimmed and must contain text. `status` accepts any nonempty string. `altitude` and `velocity` must be finite, positive JSON numbers. Send altitude in kilometers and velocity in kilometers per second for display in the dashboard. The API stores the supplied numbers without unit conversion.

Timestamps use a calendar date and a `T`-separated time with minutes, optional seconds, and up to six fractional digits. An explicit offset such as `-07:00` or `Z` makes the instant unambiguous. The API stores and returns timestamps in UTC with `Z` so clients get a consistent representation. Invalid requests return `422` with error details identifying the affected fields.

```sh
curl -i http://127.0.0.1:8000/telemetry \
  -H 'Content-Type: application/json' \
  -d '{"satelliteId":"SAT-01","timestamp":"2026-12-12T10:30:00-07:00","altitude":550,"velocity":7.6,"status":"healthy"}'
```

The single-reading response body contains the normalized timestamp.

```json
{
  "id": 1,
  "satelliteId": "SAT-01",
  "timestamp": "2026-12-12T17:30:00Z",
  "altitude": 550.0,
  "velocity": 7.6,
  "status": "healthy"
}
```

### Bulk ingest

Send a JSON array of 1 to 5,000 readings. Each reading follows the same rules as `POST /telemetry`. SQLite assigns IDs in array order within the batch, and the response reports the number of readings committed.

```sh
curl -i http://127.0.0.1:8000/telemetry/bulk \
  -H 'Content-Type: application/json' \
  -d '[
    {"satelliteId":"SAT-01","timestamp":"2026-12-12T17:30:00Z","altitude":550,"velocity":7.6,"status":"healthy"},
    {"satelliteId":"SAT-02","timestamp":"2026-12-12T17:30:01Z","altitude":560,"velocity":7.7,"status":"warning"}
  ]'
```

```json
{"created": 2}
```

A validation error returns `422` and saves no rows from that request. Row-level errors include the zero-based position in the array, such as `["body", 1, "altitude"]`. A database write failure rolls back the entire request. Earlier successful batches remain committed. Retrying a batch that already committed can create duplicates.

### Bulk delete

Provide exactly one of `satelliteId` for an exact, case-sensitive SCID match or `all=true` to clear the collection.

```sh
curl -X DELETE 'http://127.0.0.1:8000/telemetry/bulk?satelliteId=SAT-01'
curl -X DELETE 'http://127.0.0.1:8000/telemetry/bulk?all=true'
```

The response is `200` with a count such as `{"deleted": 2}`. A valid request with no matching readings returns `{"deleted": 0}`. Missing, conflicting, or unrecognized query parameters return `422` before any rows are removed.

### Query readings

For pagination, set `limit` to an integer from 1 through 1000 and `offset` to a nonnegative integer. The API filters first, then applies the offset and limit. The offset defaults to zero. Omitting the limit returns every matching reading after the offset.

```sh
curl 'http://127.0.0.1:8000/telemetry?satelliteId=SAT-01&status=healthy&limit=20&offset=0'
```

The dashboard endpoint accepts repeatable `satelliteId` and `status` parameters and an optional case-insensitive satellite ID substring in `satellite`. Pass `start` and `end` as ISO 8601 timestamps with a UTC offset to set inclusive time bounds. Sort by `timestamp`, `altitude`, or `velocity` with `direction=ascending` or `descending`. The default is the newest 50 records. Send the response's `asOfId` with later requests in the same browsing session so that new readings do not shift page boundaries.

## Run tests

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

## Run the API by itself with Docker

```sh
docker build -t satellite-telemetry .
docker run --rm --name telemetry-api -p 127.0.0.1:8000:8000 satellite-telemetry
```

This standalone command starts without a snapshot, so data is lost when the container is removed. Use the Compose setup above for the persistent named-volume snapshot. For a snapshot with a standalone container, set `TELEMETRY_SNAPSHOT_PATH` and mount a volume at the same path.

To add 12 recent readings to the running standalone container, open a second terminal and run `docker exec telemetry-api python -m scripts.seed_demo`.

To save a snapshot across container replacements, set its path on a named volume and reuse the volume on startup.

```sh
docker run --rm -p 127.0.0.1:8000:8000 \
  -e TELEMETRY_SNAPSHOT_PATH=/data/telemetry.snapshot.db \
  --mount type=volume,source=satellite-telemetry-data,target=/data satellite-telemetry
```

## Generate mock telemetry

Run these commands from the project root. Mock readings use `healthy`, `warning`, or `critical` status.

Generate a JSON Lines file offline, then start the API and import the file.

```sh
python -m scripts.seed_telemetry --output telemetry.jsonl --count 1000000
python -m scripts.seed_telemetry --input telemetry.jsonl --batch-size 5000
```

The file contains one JSON reading per line. Readings for the same SCID have UTC timestamps at least one second apart. Different SCIDs can share a timestamp. With `--batch-size`, the importer uses `POST /telemetry/bulk` and defaults to one request in flight. Omit the option to send one POST per reading with up to 100 requests in flight. Use `--workers` to tune concurrency. If a request fails, the importer reports the affected line or line range, stops submitting requests, and lets requests already in flight finish.

Use `--interval-seconds 5` for one timestamp every five seconds. By default, each complete tick emits one reading for each of eight mock spacecraft. Use `--satellites` to change the spacecraft count or `--one-per-tick` to emit one reading across the fleet per timestamp. `--count` is the total number of output rows.

### Emulate one month of telemetry

For a 30-day dataset at 0.1 Hz per satellite, use eight satellites with one reading each every ten seconds. The command writes 2,073,600 readings, about 255 MB.

```sh
python3 -m scripts.seed_telemetry --output telemetry-30d-8scids.jsonl --count 2073600 --satellites 8 --interval-seconds 10
python3 -m scripts.seed_telemetry --input telemetry-30d-8scids.jsonl --base-url http://127.0.0.1:8080/api --batch-size 5000
```

The first command generates the file offline. Run the second when the Compose stack is running to append the readings to its API. For a standalone API at port 8000, omit `--base-url`.

With the API running, you can generate and upload readings directly using the same per-SCID timestamp spacing.

```sh
python -m scripts.seed_telemetry --count 10000 --batch-size 5000
```

### Rate-limited stress testing

```sh
python -m scripts.stress_telemetry --duration 30 --scid-rate SAT-01=60 --scid-rate SAT-02=40
```

Each `--scid-rate SCID=HZ` caps that spacecraft's request rate. `--rate 50` is shorthand for `--scid-rate SAT-01=50`. Use `--workers` to set the shared maximum number of in-flight requests (default 16). The script reports progress every five seconds and gives per-SCID results at the end. It exits with a nonzero status if any scheduled reading was skipped or failed. Both scripts accept `--base-url` to select the API address.
