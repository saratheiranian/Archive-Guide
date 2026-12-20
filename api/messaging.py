"""RabbitMQ messaging between the API and the AI workers.

Pipeline:
    API --semantic.requests--> semantic-worker --semantic.results--> API
    API --llm.requests-------> llm-worker      --llm.results-------> API

Workers reject messages they cannot process; those are dead-lettered to
pipeline.dead_letter so the API can complete the request with an error.
"""
import json
import os
import threading
import time
import uuid

import pika
import redis


RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/")

SEMANTIC_REQUEST_QUEUE = "semantic.requests"
SEMANTIC_RESULT_QUEUE = "semantic.results"
LLM_REQUEST_QUEUE = "llm.requests"
LLM_RESULT_QUEUE = "llm.results"
DEAD_LETTER_QUEUE = "pipeline.dead_letter"

REQUEST_ARGUMENTS = {
    "x-dead-letter-exchange": "",
    "x-dead-letter-routing-key": DEAD_LETTER_QUEUE
}


def declare_queues(ch):
    ch.queue_declare(DEAD_LETTER_QUEUE, durable=True)
    for q in (SEMANTIC_REQUEST_QUEUE, LLM_REQUEST_QUEUE):
        ch.queue_declare(q, durable=True, arguments=REQUEST_ARGUMENTS)
    for q in (SEMANTIC_RESULT_QUEUE, LLM_RESULT_QUEUE):
        ch.queue_declare(q, durable=True)


def envelope(event_type: str, correlation_id: str, payload: dict) -> dict:
    """Message format shared with the workers (see semantic_worker.callback)."""
    return {
        "schema_version": "1.0",
        "message_id": str(uuid.uuid4()),
        "correlation_id": correlation_id,
        "event_type": event_type,
        "payload": payload
    }


def _publish(ch, queue: str, message: dict):
    ch.basic_publish(
        "",
        queue,
        json.dumps(message),
        properties=pika.BasicProperties(
            delivery_mode=2,
            content_type="application/json"
        )
    )


class Publisher:
    """Thread-safe publisher used by HTTP request handlers.

    pika connections are not thread-safe, so a single connection is guarded by
    a lock and transparently reopened when the broker drops it.
    """

    def __init__(self, url: str):
        self.url = url
        self.lock = threading.Lock()
        self.connection = None
        self.channel = None

    def _connect(self):
        params = pika.URLParameters(self.url)
        params.heartbeat = 0
        params.blocked_connection_timeout = 10
        self.connection = pika.BlockingConnection(params)
        self.channel = self.connection.channel()
        self.channel.confirm_delivery()
        declare_queues(self.channel)

    def publish(self, queue: str, message: dict):
        with self.lock:
            for attempt in range(2):
                try:
                    if self.channel is None or self.channel.is_closed:
                        self._connect()
                    _publish(self.channel, queue, message)
                    return
                except pika.exceptions.AMQPError:
                    self.channel = None
                    if attempt:
                        raise

    def ping(self):
        """Check that RabbitMQ answers, reconnecting once if needed.

        Used by /health. Running the connection's I/O loop also keeps the
        publisher's connection fresh between commands.
        """
        with self.lock:
            for attempt in range(2):
                try:
                    if self.channel is None or self.channel.is_closed:
                        self._connect()
                    self.connection.process_data_events(time_limit=0)
                    return True
                except pika.exceptions.AMQPError:
                    self.channel = None
                    if attempt:
                        raise


publisher = Publisher(RABBITMQ_URL)


def run_consumer(handlers: dict, on_error=None):
    """Consume result queues forever, reconnecting when needed.

    Each handler receives the decoded message and a publish function bound to
    the consumer's own channel (pika channels must stay on one thread).
    on_error(message) is called when a handler fails, so the API can complete
    the request with an error instead of leaving it pending.
    """
    while True:
        try:
            connection = pika.BlockingConnection(
                pika.URLParameters(RABBITMQ_URL)
            )
            ch = connection.channel()
            declare_queues(ch)
            ch.basic_qos(prefetch_count=10)

            def publish(queue, message):
                _publish(ch, queue, message)

            for queue, handler in handlers.items():
                ch.basic_consume(queue, _wrap(handler, publish, on_error))

            print("API consumer connected to RabbitMQ", flush=True)
            ch.start_consuming()

        except pika.exceptions.AMQPConnectionError as e:
            print(f"RabbitMQ unavailable, retrying: {e}", flush=True)
            time.sleep(3)
        except Exception as e:
            print(f"Consumer stopped unexpectedly: {e}", flush=True)
            time.sleep(3)


def _wrap(handler, publish, on_error=None):
    def on_message(ch, method, properties, body):
        message = None
        try:
            message = json.loads(body)
            handler(message, publish)
        except redis.exceptions.ConnectionError as e:
            print(f"Redis unavailable, requeueing: {e}", flush=True)
            time.sleep(1)
            ch.basic_nack(method.delivery_tag, requeue=True)
            return
        except Exception as e:
            print(f"Failed to handle message: {e}", flush=True)
            if on_error and isinstance(message, dict):
                try:
                    on_error(message)
                except Exception as err:
                    print(f"Could not report the failure: {err}", flush=True)
        ch.basic_ack(method.delivery_tag)

    return on_message
