from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from telemetry.models import Telemetry, TelemetryCreate, TelemetryPage


# SQL identifiers cannot be bound as values, so dashboard sorting uses these allowlists.
ORDER_COLUMNS = {"timestamp": "timestamp", "altitude": "altitude", "velocity": "velocity"}
ORDER_DIRECTIONS = {"ascending": "ASC", "descending": "DESC"}
INSERT_TELEMETRY = """
    INSERT INTO telemetry (satellite_id, timestamp, altitude, velocity, status)
    VALUES (?, ?, ?, ?, ?)
"""


def _reading_values(entry: TelemetryCreate) -> tuple[str, str, float, float, str]:
    return (entry.satelliteId, entry.timestamp.isoformat(), entry.altitude, entry.velocity, entry.status)


class TelemetryStore:
    def __init__(self, snapshot_path: str | None = None, sample_path: str | None = None) -> None:
        self.snapshot_path = Path(snapshot_path).expanduser().resolve() if snapshot_path else None
        # Request threads share this connection and use the lock to serialize access.
        self.connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.create_function("telemetry_lower", 1, str.lower, deterministic=True)
        self.lock = Lock()
        try:
            has_snapshot = self.snapshot_path is not None and self.snapshot_path.exists()
            if has_snapshot:
                uri = self.snapshot_path.as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as snapshot:
                    # Restore before schema setup so the in-memory database starts with the saved IDs.
                    snapshot.execute(
                        "SELECT id, satellite_id, timestamp, altitude, velocity, status FROM telemetry LIMIT 0"
                    )
                    page_size = snapshot.execute("PRAGMA page_size").fetchone()[0]
                    self.connection.execute(f"PRAGMA page_size = {page_size}")
                    snapshot.backup(self.connection)
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    satellite_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    altitude REAL NOT NULL CHECK (altitude > 0),
                    velocity REAL NOT NULL CHECK (velocity > 0),
                    status TEXT NOT NULL
                )
                """
            )
            with self.connection:
                self.connection.executescript(
                    """
                    CREATE INDEX IF NOT EXISTS telemetry_satellite_idx ON telemetry (satellite_id);
                    CREATE INDEX IF NOT EXISTS telemetry_status_idx ON telemetry (status);
                    CREATE INDEX IF NOT EXISTS telemetry_timestamp_idx ON telemetry (timestamp);
                    CREATE INDEX IF NOT EXISTS telemetry_altitude_idx ON telemetry (altitude);
                    CREATE INDEX IF NOT EXISTS telemetry_velocity_idx ON telemetry (velocity);
                    """
                )
            # Keep restored telemetry authoritative; use the sample only to populate an empty database.
            has_telemetry = self.connection.execute("SELECT EXISTS (SELECT 1 FROM telemetry)").fetchone()[0]
            if sample_path and not has_telemetry:
                self._load_sample(Path(sample_path))
        except (OSError, OverflowError, ValueError, sqlite3.Error):
            self.connection.close()
            raise

    def _load_sample(self, path: Path) -> None:
        with path.open("rb") as source:
            entries = [TelemetryCreate.model_validate_json(line) for line in source if line.strip()]
        if entries:
            # Shift the whole dataset so it stays visible in the dashboard's most recent window.
            latest = max(entry.timestamp for entry in entries)
            offset = datetime.now(UTC).replace(microsecond=0) - latest
            self.create_many(entry.model_copy(update={"timestamp": entry.timestamp + offset}) for entry in entries)

    def close(self) -> None:
        # Persist only on graceful shutdown; writes during runtime remain in memory.
        with self.lock:
            try:
                if self.snapshot_path is not None:
                    self._save_snapshot(self.snapshot_path)
            finally:
                self.connection.close()

    def _save_snapshot(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Replace the previous snapshot only after the new database has been written and closed.
        with TemporaryDirectory(dir=path.parent) as staging:
            draft = Path(staging) / path.name
            with closing(sqlite3.connect(draft)) as snapshot:
                self.connection.backup(snapshot)
            draft.replace(path)

    def create(self, entry: TelemetryCreate) -> Telemetry:
        # The transaction commits or rolls back before the lock is released.
        with self.lock, self.connection:
            result = self.connection.execute(INSERT_TELEMETRY, _reading_values(entry))
            return Telemetry(id=result.lastrowid, **entry.model_dump())

    def create_many(self, entries: Iterable[TelemetryCreate]) -> None:
        values = [_reading_values(entry) for entry in entries]
        with self.lock, self.connection:
            self.connection.executemany(INSERT_TELEMETRY, values)

    def list(
        self, satellite_id: str | None, status: str | None, limit: int | None, offset: int
    ) -> list[Telemetry]:
        conditions = []
        parameters: list[str | int] = []
        if satellite_id is not None:
            conditions.append("satellite_id = ?")
            parameters.append(satellite_id)
        if status is not None:
            conditions.append("status = ?")
            parameters.append(status)

        query = "SELECT id, satellite_id AS satelliteId, timestamp, altitude, velocity, status FROM telemetry"
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        # SQLite interprets a limit of -1 as unbounded, which also allows an offset alone.
        query += " ORDER BY id LIMIT ? OFFSET ?"
        parameters.extend([limit if limit is not None else -1, offset])
        with self.lock:
            rows = self.connection.execute(query, parameters).fetchall()
        return [Telemetry.model_validate(dict(row)) for row in rows]

    def dashboard_page(
        self, search: str, satellite_ids: list[str], statuses: list[str],
        sort: str, direction: str, limit: int, offset: int, as_of_id: int | None,
        start: str | None, end: str | None,
    ) -> TelemetryPage:
        column = ORDER_COLUMNS[sort]
        order = ORDER_DIRECTIONS[direction]
        with self.lock:
            connection = self.connection
            # The ID watermark hides later inserts from these pages; deletions still take effect.
            latest_id = connection.execute("SELECT coalesce(max(id), 0) FROM telemetry").fetchone()[0]
            snapshot = latest_id if as_of_id is None else min(as_of_id, latest_id)
            snapshot_where = "1" if snapshot == latest_id else "id <= ?"
            snapshot_params = [] if snapshot == latest_id else [snapshot]
            total = connection.execute(
                f"SELECT count(*) FROM telemetry WHERE {snapshot_where}", snapshot_params
            ).fetchone()[0]
            available_ids = [
                row[0] for row in connection.execute(
                    f"SELECT DISTINCT satellite_id FROM telemetry WHERE {snapshot_where} ORDER BY satellite_id",
                    snapshot_params,
                )
            ]
            raw_statuses = [
                row[0] for row in connection.execute(
                    f"SELECT DISTINCT status FROM telemetry WHERE {snapshot_where}", snapshot_params
                )
            ]

            conditions = [snapshot_where]
            parameters: list[str | int] = [*snapshot_params]
            if start is not None:
                conditions.append("timestamp >= ?")
                parameters.append(start)
            if end is not None:
                conditions.append("timestamp <= ?")
                parameters.append(end)
            if statuses:
                selected_statuses = {status.lower() for status in statuses}
                variants = [status for status in raw_statuses if status.lower() in selected_statuses]
                if variants:
                    placeholders = ", ".join("?" for _ in variants)
                    conditions.append(f"status IN ({placeholders})")
                    parameters.extend(variants)
                else:
                    conditions.append("0")

            if search:
                # Check each distinct satellite ID once instead of searching every reading.
                search_lower = search.lower()
                candidates = satellite_ids or available_ids
                matches = [satellite_id for satellite_id in candidates if search_lower in satellite_id.lower()]
                if not matches:
                    conditions.append("0")
                    satellite_ids = []
                elif len(matches) < len(candidates):
                    # Reserve bindings for the page's LIMIT and OFFSET.
                    available_bindings = connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - len(parameters) - 2
                    if len(matches) <= available_bindings:
                        satellite_ids = matches
                    else:
                        conditions.append("instr(telemetry_lower(satellite_id), ?) > 0")
                        parameters.append(search_lower)
            if satellite_ids:
                placeholders = ", ".join("?" for _ in satellite_ids)
                conditions.append(f"satellite_id IN ({placeholders})")
                parameters.extend(satellite_ids)

            where = " AND ".join(conditions)
            matched = total
            if len(conditions) > 1:
                matched = connection.execute(
                    f"SELECT count(*) FROM telemetry WHERE {where}", parameters
                ).fetchone()[0]
            last_offset = ((matched - 1) // limit) * limit if matched else 0
            offset = min(offset, last_offset)
            rows = connection.execute(
                f"""
                SELECT id, satellite_id AS satelliteId, timestamp, altitude, velocity, status
                FROM telemetry WHERE {where} ORDER BY {column} {order}, id {order} LIMIT ? OFFSET ?
                """,
                [*parameters, limit, offset],
            ).fetchall()

        return TelemetryPage(
            records=[Telemetry.model_validate(dict(row)) for row in rows],
            total=total,
            matched=matched,
            offset=offset,
            asOfId=snapshot,
            satelliteIds=available_ids,
            statuses=sorted({status.lower() for status in raw_statuses}),
        )

    def get(self, entry_id: int) -> Telemetry | None:
        with self.lock:
            row = self.connection.execute(
                """
                SELECT id, satellite_id AS satelliteId, timestamp, altitude, velocity, status
                FROM telemetry WHERE id = ?
                """,
                (entry_id,),
            ).fetchone()
        return Telemetry.model_validate(dict(row)) if row is not None else None

    def delete(self, entry_id: int) -> bool:
        with self.lock, self.connection:
            result = self.connection.execute("DELETE FROM telemetry WHERE id = ?", (entry_id,))
            return result.rowcount == 1

    def delete_many(self, satellite_id: str | None) -> int:
        with self.lock, self.connection:
            if satellite_id is None:
                return self.connection.execute("DELETE FROM telemetry").rowcount
            return self.connection.execute("DELETE FROM telemetry WHERE satellite_id = ?", (satellite_id,)).rowcount
