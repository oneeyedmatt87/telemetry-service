import re
from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

NonEmptyText = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)]
PositiveNumber = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]

# Require an offset so each timestamp identifies an instant, then normalize it to UTC.
# The pattern limits supported syntax; fromisoformat checks the calendar date and time.
TIMESTAMP_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.,][0-9]{1,6})?)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)"
)


class TelemetryFields(BaseModel):
    satelliteId: NonEmptyText
    altitude: PositiveNumber
    velocity: PositiveNumber
    # Keep status open-ended so new health states do not require an API change.
    status: NonEmptyText


class TelemetryCreate(TelemetryFields):
    timestamp: AwareDatetime = Field(
        description="ISO 8601 date and time with Z or an explicit UTC offset",
        examples=["2026-12-12T10:30:00-07:00"],
    )

    @field_validator("timestamp", mode="before")
    @classmethod
    def normalize_timestamp(cls, value: object) -> datetime:
        if not isinstance(value, str) or not TIMESTAMP_PATTERN.fullmatch(value):
            raise ValueError("use an ISO 8601 datetime with Z or an explicit UTC offset")

        try:
            return datetime.fromisoformat(value.upper()).astimezone(UTC)
        except (ValueError, OverflowError) as error:
            raise ValueError("timestamp must be a valid datetime representable in UTC") from error


class Telemetry(TelemetryFields):
    id: int
    timestamp: AwareDatetime


class BulkIngestResult(BaseModel):
    created: int


class BulkDeleteQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    satelliteId: NonEmptyText | None = None
    all: Literal["true"] | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if (self.satelliteId is None) == (self.all is None):
            raise ValueError("Provide exactly one of satelliteId or all=true.")
        return self


class BulkDeleteResult(BaseModel):
    deleted: int


class TelemetryPage(BaseModel):
    records: list[Telemetry]
    total: int
    matched: int
    offset: int
    asOfId: int
    satelliteIds: list[str]
    statuses: list[str]
