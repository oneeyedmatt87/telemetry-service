import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from telemetry.models import TIMESTAMP_PATTERN

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Numeric = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Epoch = datetime(1970, 1, 1, tzinfo=UTC)


def milliseconds(value: datetime) -> int:
    delta = value.astimezone(UTC) - Epoch
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


class NumericDefinition(BaseModel):
    kind: Literal["numeric"]
    unit: str = Field(min_length=1)
    sample_range: tuple[Numeric, Numeric] | None = None

    @model_validator(mode="after")
    def validate_sample_range(self):
        if self.sample_range and self.sample_range[0] >= self.sample_range[1]:
            raise ValueError("Sample range must list the minimum before the maximum.")
        return self


class EnumDefinition(BaseModel):
    kind: Literal["enum"]
    values: list[Annotated[str, StringConstraints(min_length=1, max_length=128)]] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_values(self):
        if len(set(self.values)) != len(self.values):
            raise ValueError("Enum labels must be unique.")
        return self


Definition = Annotated[NumericDefinition | EnumDefinition, Field(discriminator="kind")]


class Catalog(BaseModel):
    mnemonics: dict[Identifier, Definition]
    spacecraft: dict[Identifier, list[Identifier]]

    @model_validator(mode="after")
    def validate_spacecraft(self):
        for scid, names in self.spacecraft.items():
            if not names or len(set(names)) != len(names) or set(names) - self.mnemonics.keys():
                raise ValueError(f"{scid} must list unique, defined mnemonics.")
        return self

    def definition(self, scid: str, mnemonic: str) -> Definition:
        if mnemonic not in self.spacecraft.get(scid, []):
            raise ValueError(f"Unknown series: {scid}/{mnemonic}")
        return self.mnemonics[mnemonic]


def load_catalog() -> Catalog:
    path = Path(os.getenv("TELEMETRY_CATALOG", str(Path(__file__).with_name("mnemonics.json"))))
    return Catalog.model_validate(json.loads(path.read_text(encoding="utf-8")))


class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scid: Identifier
    mnemonic: Identifier
    timestamp: AwareDatetime
    value: Numeric | str

    @field_validator("timestamp", mode="before")
    @classmethod
    def require_timestamp_text(cls, value: object):
        if not isinstance(value, str) or not TIMESTAMP_PATTERN.fullmatch(value):
            raise ValueError("Use an ISO 8601 datetime with Z or an explicit UTC offset.")
        return datetime.fromisoformat(value.upper())

    @model_validator(mode="after")
    def validate_timestamp(self):
        if self.timestamp.microsecond % 1000:
            raise ValueError("Use millisecond precision or coarser.")
        try:
            valid = abs(milliseconds(self.timestamp)) <= 10**13
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("Timestamp is outside the IoTDB millisecond range.")
        return self

    def validate_definition(self, catalog: Catalog) -> None:
        definition = catalog.definition(self.scid, self.mnemonic)
        if isinstance(definition, NumericDefinition):
            if not isinstance(self.value, float):
                raise ValueError(f"{self.mnemonic} requires a numeric value.")
        elif not isinstance(self.value, str) or self.value not in definition.values:
            raise ValueError(f"{self.mnemonic} requires a configured enum label.")
