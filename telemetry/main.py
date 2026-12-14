from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC
from os import getenv
from typing import Annotated, Literal

from fastapi import Body, Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime

from telemetry import MAX_BULK_READINGS
from telemetry.models import (
    BulkDeleteQuery,
    BulkDeleteResult,
    BulkIngestResult,
    NonEmptyText,
    Telemetry,
    TelemetryCreate,
    TelemetryPage,
)
from telemetry.store import TelemetryStore

# IDs and offsets must fit in SQLite's signed 64-bit integer parameters.
SQLITE_MAX_INTEGER = 2**63 - 1
NOT_FOUND = {404: {"description": "Telemetry entry not found"}}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Each process gets its own in-memory store, so deployments must use one Uvicorn worker.
    store = TelemetryStore(getenv("TELEMETRY_SNAPSHOT_PATH"), getenv("TELEMETRY_SAMPLE_PATH"))
    app.state.telemetry_store = store
    try:
        yield
    finally:
        store.close()


app = FastAPI(title="Satellite Telemetry API", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Echoing rejected inputs such as non-finite numbers can break JSON serialization.
    detail = [{key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": detail})


def get_store(request: Request) -> TelemetryStore:
    return request.app.state.telemetry_store


Store = Annotated[TelemetryStore, Depends(get_store)]
EntryId = Annotated[int, Path(ge=1, le=SQLITE_MAX_INTEGER)]


@app.get("/telemetry")
def list_telemetry(
    store: Store,
    satellite_id: Annotated[NonEmptyText | None, Query(alias="satelliteId")] = None,
    status: Annotated[NonEmptyText | None, Query()] = None,
    limit: Annotated[int | None, Query(ge=1, le=1000)] = None,
    offset: Annotated[int, Query(ge=0, le=SQLITE_MAX_INTEGER)] = 0,
) -> list[Telemetry]:
    return store.list(satellite_id, status, limit, offset)


@app.post("/telemetry", status_code=201)
def create_telemetry(entry: TelemetryCreate, store: Store, response: Response) -> Telemetry:
    created = store.create(entry)
    response.headers["Location"] = f"/telemetry/{created.id}"
    return created


@app.post("/telemetry/bulk", status_code=201)
def bulk_ingest(
    entries: Annotated[list[TelemetryCreate], Body(min_length=1, max_length=MAX_BULK_READINGS)],
    store: Store,
) -> BulkIngestResult:
    """Validate and insert a batch in one transaction."""
    store.create_many(entries)
    return BulkIngestResult(created=len(entries))


@app.delete("/telemetry/bulk")
def bulk_delete(selection: Annotated[BulkDeleteQuery, Query()], store: Store) -> BulkDeleteResult:
    """Delete readings for an exact satellite ID or delete all readings."""
    return BulkDeleteResult(deleted=store.delete_many(selection.satelliteId))


@app.get("/telemetry/dashboard")
def dashboard_page(
    store: Store,
    satellite: Annotated[str, Query()] = "",
    satellite_ids: Annotated[list[NonEmptyText] | None, Query(alias="satelliteId")] = None,
    statuses: Annotated[list[NonEmptyText] | None, Query(alias="status")] = None,
    sort: Literal["timestamp", "altitude", "velocity"] = "timestamp",
    direction: Literal["ascending", "descending"] = "descending",
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    offset: Annotated[int, Query(ge=0, le=SQLITE_MAX_INTEGER)] = 0,
    as_of_id: Annotated[int | None, Query(alias="asOfId", ge=0, le=SQLITE_MAX_INTEGER)] = None,
    start: AwareDatetime | None = None,
    end: AwareDatetime | None = None,
) -> TelemetryPage:
    if start is not None and end is not None and start > end:
        raise HTTPException(status_code=422, detail="Start time must be on or before end time.")
    try:
        start_utc = start.astimezone(UTC).isoformat() if start is not None else None
        end_utc = end.astimezone(UTC).isoformat() if end is not None else None
    except (OverflowError, ValueError) as error:
        raise HTTPException(status_code=422, detail="Time bounds must be representable in UTC.") from error
    return store.dashboard_page(
        satellite.strip(), satellite_ids or [], statuses or [], sort, direction, limit, offset, as_of_id,
        start_utc, end_utc,
    )


@app.get("/telemetry/{id}", responses=NOT_FOUND)
def get_telemetry(id: EntryId, store: Store) -> Telemetry:
    entry = store.get(id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Telemetry entry not found")
    return entry


@app.delete("/telemetry/{id}", status_code=204, responses=NOT_FOUND)
def delete_telemetry(id: EntryId, store: Store) -> Response:
    if not store.delete(id):
        raise HTTPException(status_code=404, detail="Telemetry entry not found")
    return Response(status_code=204)
