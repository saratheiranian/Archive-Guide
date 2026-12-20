"""Unit tests for the LLM worker (Ollama and RabbitMQ are mocked)."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

import worker


def payload(**overrides):
    p = {
        "text": "take the access card",
        "action": "TAKE_ITEM",
        "entities": {"item": "access_card"},
        "success": True,
        "message": "You collected access card.",
        "hint": "Try using the access card.",
        "game_state": {
            "location": "reception",
            "room": {
                "id": "reception",
                "name": "Reception",
                "description": "A moonlit console faces a sealed door.",
                "exits": ["north"],
                "items": [],
            },
            "inventory": ["access_card"],
            "unlocked": [],
            "status": "IN_PROGRESS",
            "turn": 1,
        },
    }
    p.update(overrides)
    return p


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(worker, "cache", worker.ResponseCache())
    monkeypatch.setattr(worker, "model_ready", worker.threading.Event())


def fake_embed(texts):
    """Deterministic bag-of-letters embedding for retrieval tests."""
    v = np.zeros((len(texts), 26), dtype=np.float32)
    for i, t in enumerate(texts):
        for ch in t.lower():
            if ch.isalpha():
                v[i, ord(ch) - 97] += 1
    return v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-12)


def test_chunk_documents(tmp_path):
    (tmp_path / "rules.md").write_text(
        "# Rules\n\nIntro text.\n\n## Moving\n\nGo north.\n\n## Items\n\nTake.\n"
    )
    (tmp_path / "ignored.txt").write_text("not markdown")

    chunks = worker.chunk_documents(str(tmp_path))

    assert chunks == [
        "Rules: Intro text.",
        "Rules: Moving\n\nGo north.",
        "Rules: Items\n\nTake.",
    ]


def test_knowledge_search_returns_most_similar(monkeypatch):
    monkeypatch.setattr(worker, "embed", fake_embed)
    kb = worker.KnowledgeBase(["zzzz zzz", "access card", "qqqq"])

    assert kb.search("access card please", k=1) == ["access card"]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Short reply.", "Short reply."),
        ('  "Quoted\nreply."  ', "Quoted reply."),
    ],
)
def test_limit_words_keeps_short_text(text, expected):
    assert worker.limit_words(text) == expected


def test_limit_words_trims_to_sentence():
    text = "First sentence here. " + "word " * 60

    assert worker.limit_words(text) == "First sentence here."


def test_limit_words_without_sentence_end():
    out = worker.limit_words("word " * 60)

    assert out.endswith("...")
    assert len(out.split()) == 45


def test_prompt_contains_only_validated_data():
    prompt = worker.build_prompt(payload(), ["Rules: be concise."])

    assert "- Rules: be concise." in prompt
    assert "You are in the Reception." in prompt
    assert 'Correct next step: "Try using the access card."' in prompt
    assert "You carry: access card." in prompt
    assert "Visible here: nothing." in prompt
    assert "won the game" not in prompt


@pytest.mark.parametrize(
    "reply, bad",
    [
        ("You have the access card. Try using it now.", False),
        ("Great work! Try using the access card.", False),
        ("You collected fragment 3, move north.", True),
        ("You collected fragment three.", True),
        ("You are in the laboratory now.", True),
        ("Congratulations, you finished!", True),
        ("You collected the access card. Try using it.", False),
        ("You moved north. Try using the access card.", True),
        ("You unlocked the door.", True),
    ],
)
def test_contradicts_rejects_invented_state(reply, bad):
    assert worker.contradicts(reply, payload()) is bad


def test_contradicts_rejects_pickup_claim_on_look():
    look = payload(action="LOOK", message="A moonlit console.",
                   hint="Look for and take the access card.")

    assert worker.contradicts("You found the access card.", look)
    assert not worker.contradicts("Look for the access card and take it.", look)


def test_fallback_does_not_repeat_hint():
    p = payload(action="ASK_FOR_HINT", message="Move north.", hint="Move north.")

    assert worker.fallback(p) == "Move north."


def test_contradicts_allows_win_when_won():
    won = payload(hint="The archive is complete.", message="You move north.")
    won["game_state"]["status"] = "WON"
    won["game_state"]["room"]["name"] = "Exit Chamber"

    assert not worker.contradicts("Congratulations! The archive is complete.", won)


def test_contradicts_rejects_wrong_room_after_move():
    won = payload(action="MOVE", hint="The archive opens to the stars.",
                  message="You move north.")
    won["game_state"]["status"] = "WON"
    won["game_state"]["room"]["name"] = "Exit Chamber"

    assert worker.contradicts(
        "You moved north and entered the archive. You have won the game.", won
    )
    assert not worker.contradicts(
        "You moved north and entered the exit chamber. The archive opens to "
        "the stars.", won
    )


def test_generate_rejects_ungrounded_reply(monkeypatch):
    worker.model_ready.set()
    monkeypatch.setattr(
        worker,
        "ollama",
        lambda *a, **k: {"message": {"content": "You took fragment 2!"}},
    )
    monkeypatch.setattr(worker.knowledge, "search", lambda q: [])

    message, source = worker.generate(payload())

    assert source == "fallback"
    assert "fragment" not in message


def test_fallback_messages():
    assert worker.fallback(payload()) == (
        "You collected access card. Try using the access card."
    )
    won = payload()
    won["game_state"]["status"] = "WON"
    assert "stars" in worker.fallback(won)


def test_generate_uses_fallback_until_model_ready():
    assert worker.generate(payload())[1] == "fallback"


def test_generate_calls_llm_with_rag_and_caches(monkeypatch):
    worker.model_ready.set()
    calls = []

    def fake_ollama(path, body, timeout=None):
        calls.append((path, body))
        return {"message": {"content": "Splendid! Now use the card."}}

    monkeypatch.setattr(worker, "ollama", fake_ollama)
    monkeypatch.setattr(worker.knowledge, "search", lambda q: ["ctx"])

    first = worker.generate(payload())
    second = worker.generate(payload())

    assert first == ("Splendid! Now use the card.", "llm")
    assert second == ("Splendid! Now use the card.", "cache")
    assert len(calls) == 1

    path, body = calls[0]
    assert path == "/api/chat"
    assert body["messages"][0]["content"] == worker.SYSTEM_PROMPT
    assert body["messages"][2]["role"] == "assistant"
    assert "- ctx" in body["messages"][3]["content"]


def test_generate_falls_back_on_error(monkeypatch):
    worker.model_ready.set()

    def boom(*a, **k):
        raise TimeoutError("slow")

    monkeypatch.setattr(worker, "ollama", boom)
    monkeypatch.setattr(worker.knowledge, "search", lambda q: [])

    message, source = worker.generate(payload())

    assert source == "fallback"
    assert "access card" in message


def test_generate_falls_back_on_empty_reply(monkeypatch):
    worker.model_ready.set()
    monkeypatch.setattr(
        worker, "ollama", lambda *a, **k: {"message": {"content": "  "}}
    )
    monkeypatch.setattr(worker.knowledge, "search", lambda q: [])

    assert worker.generate(payload())[1] == "fallback"


def test_cache_evicts_oldest():
    c = worker.ResponseCache(size=1)
    a, b = payload(), payload(hint="Move north.")

    c.put(a, "A")
    c.put(b, "B")

    assert c.get(a) is None
    assert c.get(b) == "B"


def test_embed_normalises(monkeypatch):
    sent = []
    monkeypatch.setattr(
        worker, "ollama",
        lambda path, body: sent.append(body) or {"embeddings": [[3, 4], [0, 2]]}
    )

    v = worker.embed(["a", "b"])

    assert np.allclose(np.linalg.norm(v, axis=1), 1)
    assert sent[0]["options"] == {"num_ctx": 2048}


def test_callback_publishes_result():
    ch = MagicMock()
    body = json.dumps({"correlation_id": "r1", "payload": payload()})

    worker.callback(ch, SimpleNamespace(delivery_tag=5), None, body)

    ch.basic_ack.assert_called_once_with(5)
    args, _ = ch.basic_publish.call_args
    assert args[1] == "llm.results"
    out = json.loads(args[2])
    assert out["correlation_id"] == "r1"
    assert out["event_type"] == "llm.completed"
    assert out["payload"]["source"] == "fallback"


def test_callback_rejects_malformed():
    ch = MagicMock()

    worker.callback(ch, SimpleNamespace(delivery_tag=6), None, b"{}")

    ch.basic_nack.assert_called_once_with(6, requeue=False)


def test_ensure_models_pulls_missing(monkeypatch):
    monkeypatch.setattr(worker, "M", "chat-model")
    monkeypatch.setattr(worker, "E", "embed-model")
    monkeypatch.setattr(
        worker.requests,
        "get",
        lambda *a, **k: SimpleNamespace(
            json=lambda: {"models": [{"name": "embed-model:latest"}]}
        ),
    )
    pulled = []
    monkeypatch.setattr(
        worker, "ollama", lambda path, body, timeout=None: pulled.append(body)
    )

    worker.ensure_models()

    assert pulled == [{"model": "chat-model", "stream": False}]


def test_ollama_posts_json(monkeypatch):
    calls = []

    def post(url, json, timeout):
        calls.append((url, json, timeout))
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"ok": True})

    monkeypatch.setattr(worker, "O", "http://ollama:11434")
    monkeypatch.setattr(worker.requests, "post", post)

    assert worker.ollama("/api/chat", {"a": 1}, timeout=7) == {"ok": True}
    assert calls == [("http://ollama:11434/api/chat", {"a": 1}, 7)]


def test_ensure_models_waits_for_ollama(monkeypatch):
    replies = iter([
        worker.requests.ConnectionError("starting"),
        SimpleNamespace(json=lambda: {"models": [
            {"name": f"{worker.E}:latest"}, {"name": worker.M}
        ]}),
    ])

    def get(*a, **k):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    sleeps = []
    monkeypatch.setattr(worker.requests, "get", get)
    monkeypatch.setattr(worker.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        worker, "ollama", lambda *a, **k: pytest.fail("nothing to pull")
    )

    worker.ensure_models()

    assert sleeps == [3]


def test_facts_mention_a_win():
    won = payload()
    won["game_state"]["status"] = "WON"

    assert worker.facts(won)[-1] == "You have won the game."
    assert "You have won the game." not in worker.facts(payload())


def test_declare_queues_uses_dead_letter():
    ch = MagicMock()

    worker.declare_queues(ch)

    declared = {c.args[0]: c.kwargs for c in ch.queue_declare.call_args_list}
    assert set(declared) == {
        "pipeline.dead_letter", "llm.requests", "llm.results"
    }
    assert declared["llm.requests"]["arguments"] == worker.REQUEST_ARGUMENTS


def test_prepare_models_retries_then_warms_up(monkeypatch):
    attempts = iter([RuntimeError("pull failed"), None])

    def ensure():
        error = next(attempts)
        if error:
            raise error

    warmed, sleeps = [], []
    monkeypatch.setattr(worker, "ensure_models", ensure)
    monkeypatch.setattr(worker.knowledge, "index", lambda: None)
    monkeypatch.setattr(
        worker, "ollama", lambda path, body, timeout: warmed.append(path)
    )
    monkeypatch.setattr(worker.time, "sleep", sleeps.append)

    worker.prepare_models()

    assert sleeps == [10]
    assert warmed == ["/api/chat"]
    assert worker.model_ready.is_set()


class StopLoop(BaseException):
    """Escapes main()'s endless loop (it only catches connection errors)."""


def test_main_starts_preparation_and_consumes(monkeypatch):
    channel = MagicMock()
    channel.start_consuming.side_effect = StopLoop
    connection = MagicMock()
    connection.channel.return_value = channel
    attempts = iter([worker.pika.exceptions.AMQPConnectionError("down")])

    def connect(params):
        for error in attempts:
            raise error
        return connection

    threads, servers, sleeps = [], [], []
    monkeypatch.setattr(worker, "start_http_server", servers.append)
    monkeypatch.setattr(
        worker.threading, "Thread",
        lambda target, daemon: SimpleNamespace(
            start=lambda: threads.append((target, daemon))
        ),
    )
    monkeypatch.setattr(worker.pika, "BlockingConnection", connect)
    monkeypatch.setattr(worker.time, "sleep", sleeps.append)

    with pytest.raises(StopLoop):
        worker.main()

    assert servers == [worker.METRICS_PORT]
    assert threads == [(worker.prepare_models, True)]
    assert sleeps == [3]
    channel.basic_qos.assert_called_once_with(prefetch_count=1)
    channel.basic_consume.assert_called_once_with(
        "llm.requests", worker.callback
    )
