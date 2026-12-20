import glob
import json
import os
import re
import threading
import time
import uuid
from collections import OrderedDict

import numpy as np
import pika
import requests
from prometheus_client import Counter, Gauge, Histogram, start_http_server


O = os.getenv("OLLAMA_URL", "")
M = os.getenv("OLLAMA_CHAT_MODEL", "")
E = os.getenv("OLLAMA_EMBED_MODEL", "")

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/")
KNOWLEDGE_DIR = os.getenv("KNOWLEDGE_DIR", "/app/knowledge")
METRICS_PORT = int(os.getenv("METRICS_PORT", "8001"))

LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT_SECONDS", "20"))
TOP_K = int(os.getenv("RAG_TOP_K", "2"))
MAX_WORDS = 45

REQUEST_QUEUE = "llm.requests"
RESULT_QUEUE = "llm.results"
DEAD_LETTER_QUEUE = "pipeline.dead_letter"
REQUEST_ARGUMENTS = {
    "x-dead-letter-exchange": "",
    "x-dead-letter-routing-key": DEAD_LETTER_QUEUE
}

SYSTEM_PROMPT = (
    "You are a concise game guide. "
    "Use only retrieved instructions "
    "and validated data. For hints "
    "give exactly one next step. "
    "Never invent state. Maximum "
    "45 words."
)


RESPONSES = Counter(
    "llm_responses_total",
    "Guide responses by source",
    ["source"]
)
LATENCY = Histogram(
    "llm_generation_seconds",
    "Time spent producing one guide response",
    buckets=(0.1, 0.5, 1, 2, 3, 5, 8, 13, 20, 30)
)
READY = Gauge("llm_model_ready", "1 when the chat model is loaded")


def ollama(path: str, body: dict, timeout: float = LLM_TIMEOUT) -> dict:
    r = requests.post(f"{O}{path}", json=body, timeout=timeout)
    r.raise_for_status()
    return r.json()


def embed(texts: list[str]) -> np.ndarray:
    body = {"model": E, "input": texts, "options": {"num_ctx": 2048}}
    vectors = np.array(
        ollama("/api/embed", body)["embeddings"],
        dtype=np.float32
    )
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(norms, 1e-12)


def ensure_models():
    """Pull the configured models if Ollama does not have them yet.

    Models live on the `ollama` volume, so this download happens only on the
    first `docker compose up`.
    """
    while True:
        try:
            tags = requests.get(f"{O}/api/tags", timeout=5).json()
            break
        except requests.RequestException:
            print("Waiting for Ollama...", flush=True)
            time.sleep(3)

    present = {m["name"] for m in tags.get("models", [])}

    for model in (E, M):
        names = {model, f"{model}:latest"}
        if not names & present:
            print(f"Pulling {model} (first start only)...", flush=True)
            ollama(
                "/api/pull",
                {"model": model, "stream": False},
                timeout=None
            )


class KnowledgeBase:
    """Tiny in-memory vector store over the game's markdown descriptions."""

    def __init__(self, chunks: list[str]):
        self.chunks = chunks
        self.vectors = None

    @classmethod
    def from_directory(cls, path: str):
        return cls(chunk_documents(path))

    def index(self):
        self.vectors = embed(self.chunks)

    def search(self, query: str, k: int = TOP_K) -> list[str]:
        if self.vectors is None:
            self.index()

        scores = self.vectors @ embed([query])[0]
        best = np.argsort(-scores)[:k]
        return [self.chunks[i] for i in best]


def chunk_documents(path: str) -> list[str]:
    """Split each markdown file into one chunk per section.

    The document title is repeated in each chunk so a section keeps its
    context when retrieved on its own.
    """
    chunks = []

    for file in sorted(glob.glob(os.path.join(path, "*.md"))):
        with open(file, encoding="utf-8") as f:
            text = f.read()

        title_match = re.search(r"^# (.+)$", text, re.M)
        title = title_match.group(1).strip() if title_match else ""

        for part in re.split(r"^## ", text, flags=re.M):
            part = re.sub(r"^# .+$", "", part, flags=re.M).strip()
            if part:
                chunks.append(f"{title}: {part}" if title else part)

    return chunks


def build_query(p: dict) -> str:
    room = p["game_state"]["room"]["name"]
    return f"{p['action']} {p['text']} in the {room}. {p['message']}"


def _names(items: list[str]) -> str:
    return ", ".join(x.replace("_", " ") for x in items) or "nothing"


def facts(p: dict) -> list[str]:
    """Validated facts, in the second person, from the game engine only."""
    state = p["game_state"]
    outcome = "succeeded" if p["success"] else "failed"

    lines = [
        f"You are in the {state['room']['name']}.",
        f'You said: "{p["text"]}".',
        f"Result: {outcome}. The game says: \"{p['message']}\"",
        f"You carry: {_names(state['inventory'])}.",
        f"Visible here: {_names(state['room']['items'])}.",
        f"Correct next step: \"{p['hint']}\"",
    ]
    if state["status"] == "WON":
        lines.append("You have won the game.")
    return lines


INSTRUCTION = (
    "Reply to the player using \"you\", in at most two short sentences: "
    "say what just happened, then give the correct next step. Use only the "
    "facts. Do not add rooms, items or events."
)

EXAMPLE_PROMPT = (
    "Validated facts:\n"
    "- You are in the Reception.\n"
    '- You said: "go north".\n'
    '- Result: failed. The game says: "The door is locked."\n'
    "- You carry: access card.\n"
    "- Visible here: nothing.\n"
    '- Correct next step: "Try using the access card."\n\n'
    + INSTRUCTION
)
EXAMPLE_REPLY = (
    "The northern door is still locked. Try using your access card to open it."
)


def build_prompt(p: dict, context: list[str]) -> str:
    """Retrieved context plus validated facts written as plain sentences.

    Small models follow short factual statements more reliably than JSON.
    """
    return (
        "Retrieved instructions:\n"
        + "\n".join(f"- {c}" for c in context)
        + "\n\nValidated facts:\n"
        + "\n".join(f"- {f}" for f in facts(p))
        + "\n\n"
        + INSTRUCTION
    )


ROOMS = ["reception", "archive", "laboratory", "exit chamber"]
ITEMS = ["access card", "fragment 1", "fragment 2", "fragment 3"]
WIN_WORDS = ["congratulat", "you have won", "you've won", "completed the archive"]

ARRIVAL = re.compile(
    r"\b(?:entered|enter|reached|reach|arrived (?:at|in)|into|now in|are in)"
    r" the (" + "|".join(ROOMS) + r")\b"
)

CLAIMS = {
    "MOVE": r"\b(moved|entered|went|walked)\b",
    "TAKE_ITEM": (
        r"\b(found|collected|picked up|took|taken|received|obtained|grabbed)\b"
    ),
    "USE_ITEM": r"\b(unlocked|opened)\b",
}


def contradicts(reply: str, p: dict) -> bool:
    """Reject replies that mention state the game engine did not report.

    A reply may only name items and rooms that appear in the validated data,
    and may only celebrate a win when the game status is WON.
    """
    state = p["game_state"]
    text = reply.lower()
    allowed = " ".join([
        p["message"], p["hint"], state["room"]["name"],
        _names(state["inventory"]), _names(state["room"]["items"])
    ]).lower()

    item_words = {"fragment one": "fragment 1", "fragment two": "fragment 2",
                  "fragment three": "fragment 3"}
    for word, item in item_words.items():
        text = text.replace(word, item)

    if any(i in text and i not in allowed for i in ITEMS):
        return True

    if any(r in text and r not in allowed for r in ROOMS):
        return True

    current = state["room"]["name"].lower()
    if any(room != current for room in ARRIVAL.findall(text)):
        return True

    for action, pattern in CLAIMS.items():
        happened = p["action"] == action and p["success"]
        if re.search(pattern, text) and not happened \
                and not re.search(pattern, allowed):
            return True

    return state["status"] != "WON" and any(w in text for w in WIN_WORDS)


def limit_words(text: str, n: int = MAX_WORDS) -> str:
    """Trim to n words, preferring to end on a complete sentence."""
    text = " ".join(text.replace("\n", " ").split()).strip("\"' ")
    words = text.split()

    if len(words) <= n:
        return text

    cut = " ".join(words[:n])
    end = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
    return cut[:end + 1] if end > 0 else cut + "..."


def fallback(p: dict) -> str:
    """Deterministic guide reply used when the model is unavailable."""
    if p["game_state"]["status"] == "WON":
        return "The archive opens to the stars. Well done, explorer!"

    if p["hint"] in p["message"]:
        return limit_words(p["message"])

    return limit_words(f"{p['message']} {p['hint']}")


class ResponseCache:
    """LRU cache: identical validated situations reuse the same narrative.

    The guide is grounded only in the engine's output, so repeated states
    (for example asking for a hint twice) need not hit the CPU-bound LLM.
    """

    def __init__(self, size: int = 256):
        self.size = size
        self.data = OrderedDict()

    @staticmethod
    def key(p: dict) -> str:
        s = p["game_state"]
        return json.dumps([
            p["action"], p["success"], p["message"], p["hint"],
            s["location"], sorted(s["inventory"]), sorted(s["unlocked"]),
            s["room"]["items"], s["status"]
        ])

    def get(self, p):
        k = self.key(p)
        if k in self.data:
            self.data.move_to_end(k)
            return self.data[k]

    def put(self, p, value):
        self.data[self.key(p)] = value
        self.data.move_to_end(self.key(p))
        while len(self.data) > self.size:
            self.data.popitem(last=False)


knowledge = KnowledgeBase.from_directory(KNOWLEDGE_DIR)
cache = ResponseCache()
model_ready = threading.Event()


def generate(p: dict) -> tuple[str, str]:
    """Return (message, source) where source is llm, cache or fallback."""
    cached = cache.get(p)
    if cached:
        return cached, "cache"

    if not model_ready.is_set():
        return fallback(p), "fallback"

    try:
        context = knowledge.search(build_query(p))
        reply = ollama("/api/chat", {
            "model": M,
            "stream": False,
            "keep_alive": "30m",
            "options": {
                "temperature": 0.1,
                "num_predict": 90,
                "num_ctx": 2048
            },
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": EXAMPLE_PROMPT},
                {"role": "assistant", "content": EXAMPLE_REPLY},
                {"role": "user", "content": build_prompt(p, context)}
            ]
        })["message"]["content"]

        message = limit_words(reply)
        if not message or contradicts(message, p):
            print(f"Rejected ungrounded reply: {reply!r}", flush=True)
            return fallback(p), "fallback"

        cache.put(p, message)
        return message, "llm"

    except Exception as e:
        print(f"LLM unavailable, using fallback: {e}", flush=True)
        return fallback(p), "fallback"


def callback(ch, m, p, b):
    try:
        x = json.loads(b)

        with LATENCY.time():
            message, source = generate(x["payload"])

        out = {
            "schema_version": "1.0",
            "message_id": str(uuid.uuid4()),
            "correlation_id": x["correlation_id"],
            "event_type": "llm.completed",
            "payload": {"message": message, "source": source}
        }

        ch.basic_publish(
            "",
            RESULT_QUEUE,
            json.dumps(out),
            properties=pika.BasicProperties(delivery_mode=2)
        )
        ch.basic_ack(m.delivery_tag)
        RESPONSES.labels(source).inc()

    except Exception as e:
        print(f"Failed to process LLM request: {e}", flush=True)
        ch.basic_nack(m.delivery_tag, requeue=False)
        RESPONSES.labels("error").inc()


def declare_queues(ch):
    ch.queue_declare(DEAD_LETTER_QUEUE, durable=True)
    ch.queue_declare(REQUEST_QUEUE, durable=True, arguments=REQUEST_ARGUMENTS)
    ch.queue_declare(RESULT_QUEUE, durable=True)


def prepare_models():
    """Download, index and warm up in the background.

    Until the model is ready the worker answers with deterministic fallback
    replies, so the game stays playable during the first-time download.
    """
    while not model_ready.is_set():
        try:
            ensure_models()
            knowledge.index()
            ollama(
                "/api/chat",
                {"model": M, "messages": [], "keep_alive": "30m"},
                timeout=300
            )
            model_ready.set()
            READY.set(1)
            print(
                f"LLM ready: chat={M}, embed={E}, "
                f"{len(knowledge.chunks)} knowledge chunks",
                flush=True
            )
        except Exception as e:
            print(f"Model preparation failed, retrying: {e}", flush=True)
            time.sleep(10)


def main():
    start_http_server(METRICS_PORT)
    threading.Thread(target=prepare_models, daemon=True).start()

    while True:
        try:
            connection = pika.BlockingConnection(
                pika.URLParameters(RABBITMQ_URL)
            )
            ch = connection.channel()
            declare_queues(ch)
            ch.basic_qos(prefetch_count=1)
            ch.basic_consume(REQUEST_QUEUE, callback)

            print("LLM worker consuming llm.requests", flush=True)
            ch.start_consuming()

        except pika.exceptions.AMQPConnectionError as e:
            print(f"RabbitMQ unavailable, retrying: {e}", flush=True)
            time.sleep(3)


if __name__ == "__main__":
    main()
