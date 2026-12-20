"""Unit tests for the semantic worker.

They run during `docker compose build` (see the Dockerfile test stage), so a
broken model or callback stops the build instead of reaching deployment.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import worker


@pytest.mark.parametrize(
    "text, expected",
    [
        ("collect fragment", "TAKE_ITEM"),
        ("pick up the access card", "TAKE_ITEM"),
        ("go to the south", "MOVE"),
        ("go north", "MOVE"),
        ("look around", "LOOK"),
        ("what am I carrying", "CHECK_INVENTORY"),
        ("give me a hint", "ASK_FOR_HINT"),
        ("use the access card", "USE_ITEM"),
    ],
)
def test_predict_maps_text_to_action(text, expected):
    action, confidence = worker.predict(text)

    assert action == expected
    assert 0.0 <= confidence <= 1.0


def test_predict_empty_text_is_unknown():
    assert worker.predict("   ") == ("UNKNOWN", 0.0)


def test_predict_low_confidence_is_unknown(monkeypatch):
    monkeypatch.setattr(worker, "CONFIDENCE_THRESHOLD", 1.01)

    action, _ = worker.predict("go north")

    assert action == "UNKNOWN"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("collect fragment", {"item_type": "fragment"}),
        ("go to the south", {"direction": "south"}),
        ("take the access card", {"item": "access_card"}),
        ("Take FRAGMENT 2", {"item": "fragment_2"}),
        ("look around", {}),
    ],
)
def test_entities(text, expected):
    assert worker.entities(text) == expected


def _message(body):
    return json.dumps(body).encode()


def test_callback_publishes_result_and_acks():
    ch = MagicMock()
    method = SimpleNamespace(delivery_tag=7)

    worker.callback(
        ch,
        method,
        None,
        _message({
            "correlation_id": "req-1",
            "payload": {"text": "take the access card"},
        }),
    )

    ch.basic_ack.assert_called_once_with(7)
    args, _ = ch.basic_publish.call_args
    assert args[1] == worker.RESULT_QUEUE

    out = json.loads(args[2])
    assert out["correlation_id"] == "req-1"
    assert out["event_type"] == "semantic.completed"
    assert out["payload"]["action"] == "TAKE_ITEM"
    assert out["payload"]["entities"] == {"item": "access_card"}


def test_callback_rejects_malformed_message():
    ch = MagicMock()
    method = SimpleNamespace(delivery_tag=3)

    worker.callback(ch, method, None, b"not json")

    ch.basic_nack.assert_called_once_with(3, requeue=False)
    ch.basic_publish.assert_not_called()


def test_declare_queues_uses_dead_letter():
    ch = MagicMock()

    worker.declare_queues(ch)

    ch.queue_declare.assert_any_call(
        worker.REQUEST_QUEUE,
        durable=True,
        arguments=worker.REQUEST_ARGUMENTS,
    )


class StopLoop(BaseException):
    """Escapes main()'s endless loop (it only catches connection errors)."""


def test_main_retries_until_rabbitmq_is_up(monkeypatch):
    channel = MagicMock()
    channel.start_consuming.side_effect = StopLoop
    connection = MagicMock()
    connection.channel.return_value = channel

    attempts = iter([worker.pika.exceptions.AMQPConnectionError("down")])

    def connect(params):
        for error in attempts:
            raise error
        return connection

    servers, sleeps = [], []
    monkeypatch.setattr(worker, "start_http_server", servers.append)
    monkeypatch.setattr(worker.pika, "BlockingConnection", connect)
    monkeypatch.setattr(worker.time, "sleep", sleeps.append)

    with pytest.raises(StopLoop):
        worker.main()

    assert servers == [worker.METRICS_PORT]
    assert sleeps == [3]
    channel.basic_qos.assert_called_once_with(prefetch_count=1)
    channel.basic_consume.assert_called_once_with(
        "semantic.requests", worker.callback
    )
