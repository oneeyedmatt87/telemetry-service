# Orbit Telemetry API

MVP 2 accepts typed spacecraft telemetry through FastAPI, buffers it in RabbitMQ, and stores it in Apache IoTDB. The Vue dashboard uses local accounts and queries a shared UTC time range for selected spacecraft and mnemonics.

## Run with Docker Compose

Install Docker with the Compose plugin. Place the `telemetry-service` and `telemetry-ui` checkouts next to each other with both on `mvp_2`. Run the setup commands from `telemetry-ui`:

```sh
cd ../telemetry-ui
test -f .env || cp .env.example .env
```

Set `RABBITMQ_PASSWORD` in `.env` to a strong random value. For example, generate one with `openssl rand -hex 32`. Build the API image, create a local account, and start the stack:

```sh
docker compose build api
docker compose run --rm --no-deps api python -m telemetry.mvp2.auth flight --role operator
docker compose up --build -d
```

Open the [dashboard](http://127.0.0.1:8080) or the [API docs](http://127.0.0.1:8080/api/docs). A fresh deployment starts without telemetry. Use `docker compose stop` to stop it. Named volumes persist local accounts and the session signing key, broker messages, and database contents.

## Local accounts

Create accounts with `python -m telemetry.mvp2.auth` through the API container as shown above. The command prompts for a password and stores its Argon2 hash. Running it again for an existing username sets a new password and role. Existing sessions for that account expire once its password hash changes.

| Role | Permissions |
| --- | --- |
| `viewer` | Read the mnemonic catalog and query series. |
| `operator` | Read telemetry and submit batches. |
| `admin` | The same API permissions as an operator in MVP 2. Account provisioning uses the container command. |

Sign-in uses an HTTP-only session cookie. Send `X-Telemetry-Request: 1` on login, logout, and ingest requests. For remote use, serve the dashboard and its proxied API together over HTTPS and enable `TELEMETRY_SECURE_COOKIE=1` in the UI repository’s `.env`.

## Configure mnemonics

The default catalog is [mnemonics.json](telemetry/mvp2/mnemonics.json). It maps spacecraft IDs to their available mnemonics and defines each mnemonic as numeric with a unit, or enumerated with an ordered list of labels. To use a deployment-specific catalog, point `TELEMETRY_CATALOG_FILE` in `telemetry-ui/.env` at your JSON file and recreate the API. Existing values keep their original meaning, so use a new mnemonic when changing the type or units of an existing one.

Each reading provides a `scid`, `mnemonic`, `timestamp`, and `value`. Send a timezone-aware ISO 8601 time at millisecond precision or coarser. Numeric values use JSON numbers, and enum values use a configured label with matching case. The API validates the entire batch before publishing it.

## Generate sample readings

Start the Compose stack, then run the generator from the `telemetry-service` checkout with Python 3.11 or newer. Use the name of an operator or admin account. The generator prompts for its password.

```sh
python3 -m telemetry.mvp2.generate flight --url http://127.0.0.1:8080/api
```

Use port 8081 in `--url` if that is your dashboard port. The generator uses the active API catalog and submits 60 readings per spacecraft and mnemonic pair, spaced 30 seconds apart and ending at the current UTC time. Set `--samples` and `--interval` to change the count per series and the spacing in seconds.

Enum readings use the configured labels. Numeric readings use the mnemonic's optional `sample_range`, such as `[400, 800]`, or 0–100 when no range is configured. The range is for sample generation. In **Plots**, select the generated series, choose **Last hour**, then select **Apply view**. For a longer run, use the UTC bounds printed by the generator. The readings appear as the worker writes them to IoTDB.

To create an offline JSONL dataset from the checkout's catalog without contacting the API, pass `--output`. Use a `.gz` suffix to write compressed JSONL. For example, this creates fourteen days of hourly samples (337 observations per series, including both endpoints) for every configured spacecraft/mnemonic pair:

```sh
python3 -m telemetry.mvp2.generate --samples 337 --interval 3600 --output data/mvp2-telemetry-2weeks.jsonl.gz
```

The output is streamed to disk, so the full dataset is not held in memory. The catalog currently defines 1,000 mnemonics for each of SAT-01 and SAT-02, producing 674,000 readings. Offline output is not submitted to IoTDB; omit `--output` to generate and queue readings through the running API instead.

## Send and query example readings

The following Bash example prompts for the password of the `flight` account. The temporary cookie file is removed when the command block exits.

```bash
(
  set -e
  api=http://127.0.0.1:8080/api
  cookies=$(mktemp)
  trap 'rm -f "$cookies"' EXIT

  python3 -c 'import getpass, json; print(json.dumps({"username": "flight", "password": getpass.getpass()}))' |
    curl -fsS --cookie-jar "$cookies" \
      -H 'Content-Type: application/json' -H 'X-Telemetry-Request: 1' \
      --data-binary @- "$api/auth/login"

  curl -fsS --cookie "$cookies" \
    -H 'Content-Type: application/json' -H 'X-Telemetry-Request: 1' \
    --data '[
      {"scid":"SAT-01","mnemonic":"ALTITUDE","timestamp":"2026-12-14T12:00:00Z","value":520.4},
      {"scid":"SAT-02","mnemonic":"MODE","timestamp":"2026-12-14T12:00:00Z","value":"NOMINAL"}
    ]' "$api/readings"
  printf '\n'

  curl -fsS --cookie "$cookies" --get "$api/series" \
    --data-urlencode 'start=2026-12-14T11:59:00Z' \
    --data-urlencode 'end=2026-12-14T12:01:00Z' \
    --data-urlencode 'selection=SAT-01/ALTITUDE' \
    --data-urlencode 'selection=SAT-02/MODE'
  printf '\n'
)
```

`POST /readings` accepts 1–1,000 readings and returns `202 Accepted` after RabbitMQ confirms the batch. The query can return empty results until the worker saves it. Query the same range again once the worker has processed the batch. Use that UTC range in the dashboard to plot the example.

| Endpoint through Compose | Behavior |
| --- | --- |
| `POST /api/auth/login` | Validates a local username and password and sets a session cookie. |
| `GET /api/auth/session` | Returns the signed-in username and role. |
| `POST /api/auth/logout` | Clears the session cookie. |
| `GET /api/catalog` | Lists spacecraft and mnemonic definitions. |
| `POST /api/readings` | Queues a validated batch for an operator or admin. |
| `GET /api/series` | Returns ordered points for up to 12 selections over the requested UTC range. If a series exceeds 10,000 points, narrow the range. |

## Ingest and storage behavior

The worker acknowledges a batch after writing it to IoTDB. A failed write leaves the message unacknowledged so RabbitMQ can redeliver it. The worker reconnects and retries. Messages that cannot be decoded as valid reading batches go to the `telemetry.invalid` queue.

IoTDB stores one value per spacecraft, mnemonic, and timestamp in milliseconds. Replaying the same reading updates the same point. Avoid concurrent writes with different values for that key unless either write could be the intended value. Both IoTDB and RabbitMQ run as a single instance in Compose. The worker runs separately from the API, so it can be scaled separately as ingest load grows.

The previous SQLite endpoints and scripts remain in the repository for reference. MVP 2 Compose uses `telemetry.mvp2.api:app`, its own named volumes, and the new batch endpoint.
