import logging
import os
import time
from contextlib import contextmanager

import pika
from pydantic import TypeAdapter

from . import BATCH_LIMIT
from .catalog import Reading
from .storage import connect, initialize, write_readings

INGEST = "telemetry.ingest"
QUARANTINE = "telemetry.invalid"
Batch = TypeAdapter(list[Reading])
logger = logging.getLogger(__name__)


@contextmanager
def channel():
    connection = pika.BlockingConnection(pika.ConnectionParameters(
        host=os.getenv("RABBITMQ_HOST", "rabbitmq"),
        credentials=pika.PlainCredentials(
            os.getenv("RABBITMQ_USER", "telemetry"), os.environ["RABBITMQ_PASSWORD"],
        ),
        socket_timeout=5,
        stack_timeout=10,
        blocked_connection_timeout=10,
        heartbeat=60,
    ))
    try:
        active = connection.channel()
        for name in (INGEST, QUARANTINE):
            # Keep transient failures queued until the database recovers.
            active.queue_declare(name, durable=True, arguments={
                "x-queue-type": "quorum", "x-delivery-limit": -1,
            })
        active.confirm_delivery()
        yield active
    finally:
        if connection.is_open:
            connection.close()


def publish(active, destination: str, payload: bytes):
    active.basic_publish(
        exchange="", routing_key=destination, body=payload, mandatory=True,
        properties=pika.BasicProperties(delivery_mode=2, content_type="application/json"),
    )


def enqueue(readings: list[Reading]):
    with channel() as active:
        publish(active, INGEST, Batch.dump_json(readings))


def consume():
    with connect() as session, channel() as active:
        initialize(session)
        active.basic_qos(prefetch_count=1)

        def receive(ch, message, properties, body):
            try:
                readings = Batch.validate_json(body)
                if not 1 <= len(readings) <= BATCH_LIMIT:
                    raise ValueError("Invalid queued batch size.")
            except ValueError:
                logger.warning("Moving an invalid batch to %s", QUARANTINE)
                publish(ch, QUARANTINE, body)
            else:
                write_readings(session, readings)
            ch.basic_ack(message.delivery_tag)

        active.basic_consume(INGEST, receive, auto_ack=False)
        # Closing the channel on a write failure returns its unacknowledged batch.
        active.start_consuming()


def main():
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            consume()
        except Exception:
            logger.exception("Ingest worker disconnected; retrying in five seconds")
            time.sleep(5)


if __name__ == "__main__":
    main()
