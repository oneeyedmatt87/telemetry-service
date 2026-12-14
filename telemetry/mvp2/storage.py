import os
from collections import defaultdict
from contextlib import closing, contextmanager

from iotdb.table_session import TableSession, TableSessionConfig
from iotdb.utils.IoTDBConstants import TSDataType
from iotdb.utils.Tablet import ColumnType, Tablet

from pydantic import TypeAdapter

from .catalog import Identifier, Reading, milliseconds

DATABASE = "telemetry_mvp2"
POINT_LIMIT = 10_000
identifier = TypeAdapter(Identifier)


@contextmanager
def connect():
    endpoints = os.getenv("IOTDB_NODES", "iotdb:6667").split(",")
    config = TableSessionConfig(
        node_urls=endpoints,
        username=os.getenv("IOTDB_USER", "root"),
        password=os.getenv("IOTDB_PASSWORD", "root"),
        connection_timeout_in_ms=10_000,
    )
    with closing(TableSession(config)) as session:
        yield session


def initialize(session):
    session.execute_non_query_statement(f"CREATE DATABASE IF NOT EXISTS {DATABASE}")
    session.execute_non_query_statement(f"USE {DATABASE}")
    session.execute_non_query_statement(f"""
        CREATE TABLE IF NOT EXISTS {DATABASE}.readings (
            scid STRING TAG,
            mnemonic STRING TAG,
            number_value DOUBLE FIELD,
            enum_value STRING FIELD
        )
    """)


def write_readings(session, readings: list[Reading]):
    groups = defaultdict(dict)
    for reading in readings:
        is_numeric = isinstance(reading.value, float)
        key = (reading.scid, reading.mnemonic, milliseconds(reading.timestamp))
        groups[is_numeric][key] = reading.value

    # IoTDB upserts the same (time, SCID, mnemonic) on redelivery.
    for is_numeric, points in groups.items():
        field = "number_value" if is_numeric else "enum_value"
        data_type = TSDataType.DOUBLE if is_numeric else TSDataType.STRING
        ordered = sorted(points.items(), key=lambda item: item[0][2])
        session.insert(Tablet(
            "readings",
            ["scid", "mnemonic", field],
            [TSDataType.STRING, TSDataType.STRING, data_type],
            [[scid, mnemonic, value] for (scid, mnemonic, _), value in ordered],
            [timestamp for (_, _, timestamp), _ in ordered],
            [ColumnType.TAG, ColumnType.TAG, ColumnType.FIELD],
        ))


def query_series(session, scid: str, mnemonic: str, start: int, end: int, numeric: bool):
    # The identifier grammar excludes quotes and SQL punctuation.
    scid = identifier.validate_python(scid)
    mnemonic = identifier.validate_python(mnemonic)
    field = "number_value" if numeric else "enum_value"
    statement = f"""
        SELECT CAST(time AS INT64) AS epoch_ms, {field} AS reading_value
        FROM {DATABASE}.readings
        WHERE scid = '{scid}' AND mnemonic = '{mnemonic}'
            AND time >= {start:d} AND time <= {end:d} AND {field} IS NOT NULL
        ORDER BY time
        LIMIT {POINT_LIMIT + 1}
    """
    result = session.execute_query_statement(statement, timeout_in_ms=15_000)
    try:
        frame = result.todf()
    finally:
        result.close_operation_handle()
    if len(frame) > POINT_LIMIT:
        return {"points": [], "tooManyPoints": True}
    columns = frame[["epoch_ms", "reading_value"]]
    return {
        "points": [[int(time), value] for time, value in columns.itertuples(index=False, name=None)],
        "tooManyPoints": False,
    }
