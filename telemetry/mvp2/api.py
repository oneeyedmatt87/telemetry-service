import logging
import os
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field

from . import BATCH_LIMIT, storage
from .auth import COOKIE, SESSION_SECONDS, LocalAuth
from .catalog import Identifier, Reading, load_catalog, milliseconds
from .queue import enqueue

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.catalog = load_catalog()
    app.state.auth = LocalAuth()
    yield


app = FastAPI(title="Orbit Telemetry MVP 2", lifespan=lifespan)


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, error: RequestValidationError):
    return JSONResponse(status_code=422, content={
        "detail": [{key: item[key] for key in ("loc", "msg", "type")} for item in error.errors()],
    })


def current_user(request: Request):
    token = request.cookies.get(COOKIE)
    user = request.app.state.auth.resolve(token) if token else None
    if not user:
        raise HTTPException(401, "Sign in to continue.")
    return user


User = Annotated[dict, Depends(current_user)]


def require_browser_header(request: Request):
    # Cross-origin HTML forms cannot supply this header and CORS is disabled.
    if request.headers.get("X-Telemetry-Request") != "1":
        raise HTTPException(403, "Missing X-Telemetry-Request header.")


WriteRequest = Annotated[None, Depends(require_browser_header)]


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/auth/login")
def login(credentials: Credentials, request: Request, response: Response, _: WriteRequest):
    auth = request.app.state.auth
    account = auth.authenticate(credentials.username, credentials.password)
    if account is None:
        raise HTTPException(401, "Invalid username or password.")
    response.set_cookie(
        COOKIE, auth.issue(credentials.username, account), max_age=SESSION_SECONDS,
        httponly=True, samesite="strict", secure=os.getenv("TELEMETRY_SECURE_COOKIE") == "1",
    )
    return {"username": credentials.username, "role": account.role}


@app.get("/auth/session")
def session(user: User):
    return user


@app.post("/auth/logout", status_code=204)
def logout(_: WriteRequest):
    response = Response(status_code=204)
    response.delete_cookie(COOKIE)
    return response


@app.get("/catalog")
def catalog(request: Request, _: User):
    return request.app.state.catalog


@app.post("/readings", status_code=202)
def ingest(
    readings: Annotated[list[Reading], Body(min_length=1, max_length=BATCH_LIMIT)],
    request: Request, user: User, _: WriteRequest,
):
    if user["role"] not in {"operator", "admin"}:
        raise HTTPException(403, "An operator account is required to ingest readings.")
    for index, reading in enumerate(readings):
        try:
            reading.validate_definition(request.app.state.catalog)
        except ValueError as error:
            raise HTTPException(422, f"Reading {index}: {error}") from error
    try:
        enqueue(readings)
    except Exception as error:
        logger.exception("Could not confirm telemetry batch")
        raise HTTPException(503, "Queue unavailable. Retry the same readings.") from error
    return {"accepted": len(readings)}


@app.get("/series")
def series(
    request: Request, _: User, start: AwareDatetime, end: AwareDatetime,
    selection: Annotated[list[str], Query(min_length=1, max_length=12)],
):
    try:
        lower, upper = milliseconds(start), milliseconds(end)
        if start >= end or lower >= upper:
            raise ValueError("Start must precede end by at least one millisecond.")
        selected = []
        for item in dict.fromkeys(selection):
            scid, separator, mnemonic = item.partition("/")
            if not separator:
                raise ValueError("Use SCID/MNEMONIC for each selection.")
            definition = request.app.state.catalog.definition(scid, mnemonic)
            selected.append((scid, mnemonic, definition))
    except (ValueError, OverflowError) as error:
        raise HTTPException(422, str(error)) from error

    try:
        with storage.connect() as database:
            return [
                {"scid": scid, "mnemonic": mnemonic, **definition.model_dump(),
                 **storage.query_series(database, scid, mnemonic, lower, upper, definition.kind == "numeric")}
                for scid, mnemonic, definition in selected
            ]
    except Exception as error:
        logger.exception("Could not query telemetry")
        raise HTTPException(503, "Telemetry storage unavailable. Try again shortly.") from error
