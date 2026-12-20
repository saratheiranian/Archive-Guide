"""Unit tests for the RabbitMQ helpers (pika is mocked)."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pika
import pytest
import redis

import messaging


def test_envelope_format():
    m = messaging.envelope("semantic.requested", "rid", {"text": "look"})

    assert m["schema_version"] == "1.0"
    assert m["correlation_id"] == "rid"
    assert m["event_type"] == "semantic.requested"
    assert m["payload"] == {"text": "look"}
    assert m["message_id"]


def test_declare_queues_matches_workers():
    ch = MagicMock()

    messaging.declare_queues(ch)

    declared = {c.args[0]: c.kwargs for c in ch.queue_declare.call_args_list}
    assert declared["semantic.requests"]["arguments"] == {
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": "pipeline.dead_letter",
    }
    assert set(declared) == {
        "pipeline.dead_letter", "semantic.requests", "semantic.results",
        "llm.requests", "llm.results",
    }


def test_publisher_connects_lazily_and_publishes(monkeypatch):
    channel = MagicMock(is_closed=False)
    conn = MagicMock()
    conn.channel.return_value = channel
    monkeypatch.setattr(pika, "BlockingConnection", lambda p: conn)

    p = messaging.Publisher("amqp://guest:guest@localhost:5672/")
    p.publish("semantic.requests", {"a": 1})
    p.publish("semantic.requests", {"a": 2})

    conn.channel.assert_called_once()
    assert channel.basic_publish.call_count == 2
    args, kwargs = channel.basic_publish.call_args
    assert args[1] == "semantic.requests"
    assert json.loads(args[2]) == {"a": 2}
    assert kwargs["properties"].delivery_mode == 2


def test_publisher_reconnects_once(monkeypatch):
    broken = MagicMock(is_closed=False)
    broken.basic_publish.side_effect = pika.exceptions.AMQPConnectionError()
    healthy = MagicMock(is_closed=False)
    channels = iter([broken, healthy])

    conn = MagicMock()
    conn.channel.side_effect = lambda: next(channels)
    monkeypatch.setattr(pika, "BlockingConnection", lambda p: conn)

    p = messaging.Publisher("amqp://localhost")
    p.publish("q", {})

    healthy.basic_publish.assert_called_once()


def test_publisher_raises_after_second_failure(monkeypatch):
    def refuse(params):
        raise pika.exceptions.AMQPConnectionError()

    monkeypatch.setattr(pika, "BlockingConnection", refuse)

    with pytest.raises(pika.exceptions.AMQPError):
        messaging.Publisher("amqp://localhost").publish("q", {})


def test_wrap_acks_after_handler():
    seen = []
    ch = MagicMock()
    handler = messaging._wrap(lambda m, publish: seen.append(m), None)

    handler(ch, SimpleNamespace(delivery_tag=1), None, b'{"x": 1}')

    assert seen == [{"x": 1}]
    ch.basic_ack.assert_called_once_with(1)


def test_wrap_drops_poison_messages():
    ch = MagicMock()
    handler = messaging._wrap(lambda m, publish: None, None)

    handler(ch, SimpleNamespace(delivery_tag=2), None, b"not json")

    ch.basic_ack.assert_called_once_with(2)


def test_wrap_reports_failures_so_requests_complete():
    failed = []
    ch = MagicMock()

    def broken(m, publish):
        raise KeyError("payload")

    messaging._wrap(broken, None, failed.append)(
        ch, SimpleNamespace(delivery_tag=4), None,
        b'{"correlation_id": "r1"}'
    )

    assert failed == [{"correlation_id": "r1"}]
    ch.basic_ack.assert_called_once_with(4)


def test_wrap_survives_a_failing_error_handler():
    ch = MagicMock()

    def broken(m, publish):
        raise KeyError("payload")

    def report(message):
        raise RuntimeError("redis down")

    messaging._wrap(broken, None, report)(
        ch, SimpleNamespace(delivery_tag=5), None, b"{}"
    )

    ch.basic_ack.assert_called_once_with(5)


def test_wrap_does_not_report_undecodable_messages():
    failed = []
    ch = MagicMock()

    messaging._wrap(lambda m, p: None, None, failed.append)(
        ch, SimpleNamespace(delivery_tag=6), None, b"not json"
    )

    assert failed == []
    ch.basic_ack.assert_called_once_with(6)


def test_publisher_ping_connects_and_checks_the_broker(monkeypatch):
    channel = MagicMock(is_closed=False)
    conn = MagicMock()
    conn.channel.return_value = channel
    monkeypatch.setattr(pika, "BlockingConnection", lambda p: conn)

    p = messaging.Publisher("amqp://localhost")

    assert p.ping() is True
    assert p.ping() is True
    conn.channel.assert_called_once()
    conn.process_data_events.assert_called_with(time_limit=0)


def test_publisher_ping_reconnects_once(monkeypatch):
    stale = MagicMock()
    stale.process_data_events.side_effect = pika.exceptions.StreamLostError()
    fresh = MagicMock()
    connections = iter([stale, fresh])
    monkeypatch.setattr(
        pika, "BlockingConnection", lambda p: next(connections)
    )

    assert messaging.Publisher("amqp://localhost").ping() is True
    fresh.process_data_events.assert_called_once_with(time_limit=0)


def test_publisher_ping_raises_when_broker_is_down(monkeypatch):
    def refuse(params):
        raise pika.exceptions.AMQPConnectionError()

    monkeypatch.setattr(pika, "BlockingConnection", refuse)

    with pytest.raises(pika.exceptions.AMQPError):
        messaging.Publisher("amqp://localhost").ping()


def test_wrap_requeues_when_redis_is_down(monkeypatch):
    monkeypatch.setattr(messaging.time, "sleep", lambda s: None)

    def down(m, publish):
        raise redis.exceptions.ConnectionError()

    ch = MagicMock()
    messaging._wrap(down, None)(
        ch, SimpleNamespace(delivery_tag=3), None, b"{}"
    )

    ch.basic_nack.assert_called_once_with(3, requeue=True)
    ch.basic_ack.assert_not_called()


class StopLoop(BaseException):
    """Escapes run_consumer's endless loop (it only catches Exception)."""


def test_run_consumer_retries_then_consumes(monkeypatch):
    channel = MagicMock()
    channel.start_consuming.side_effect = StopLoop
    healthy = MagicMock()
    healthy.channel.return_value = channel

    attempts = iter([
        pika.exceptions.AMQPConnectionError("down"),
        RuntimeError("unexpected"),
        healthy,
    ])

    def connect(params):
        result = next(attempts)
        if isinstance(result, Exception):
            raise result
        return result

    sleeps = []
    monkeypatch.setattr(pika, "BlockingConnection", connect)
    monkeypatch.setattr(messaging.time, "sleep", sleeps.append)

    handled = []
    with pytest.raises(StopLoop):
        messaging.run_consumer({
            "semantic.results":
                lambda m, publish: (handled.append(m), publish("llm.requests", m))
        })

    assert sleeps == [3, 3]
    channel.basic_qos.assert_called_once_with(prefetch_count=10)
    queue, on_message = channel.basic_consume.call_args.args
    assert queue == "semantic.results"

    on_message(channel, SimpleNamespace(delivery_tag=1), None, b'{"a": 1}')
    assert handled == [{"a": 1}]
    assert channel.basic_publish.call_args.args[1] == "llm.requests"
    channel.basic_ack.assert_called_once_with(1)
