"""Redis runtime state: active games, action requests and rate limits.

The API is the only component that talks to Redis, which keeps the frontend
and the AI workers decoupled from the application's internal state.
"""
import json
import os

import redis


REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

GAME_TTL = int(os.getenv("GAME_TTL_SECONDS", str(7 * 24 * 3600)))
REQUEST_TTL = int(os.getenv("REQUEST_TTL_SECONDS", str(24 * 3600)))


class StateStore:
    def __init__(self, client):
        self.r = client

    def ping(self):
        return self.r.ping()

    def get_game(self, gid: str) -> dict | None:
        raw = self.r.get(f"game:{gid}")
        return json.loads(raw) if raw else None

    def save_game(self, state: dict):
        self.r.set(f"game:{state['game_id']}", json.dumps(state), ex=GAME_TTL)

    def get_request(self, rid: str) -> dict | None:
        raw = self.r.get(f"request:{rid}")
        return json.loads(raw) if raw else None

    def create_request(self, req: dict) -> bool:
        """Store a new request; return False if the id already exists."""
        return bool(self.r.set(
            f"request:{req['request_id']}",
            json.dumps(req),
            ex=REQUEST_TTL,
            nx=True
        ))

    def save_request(self, req: dict):
        self.r.set(
            f"request:{req['request_id']}",
            json.dumps(req),
            ex=REQUEST_TTL
        )

    def delete_request(self, rid: str):
        self.r.delete(f"request:{rid}")

    def allow_action(self, uid: str, limit: int) -> bool:
        """Fixed one-minute window rate limit per user."""
        key = f"ratelimit:{uid}"
        pipe = self.r.pipeline()
        pipe.incr(key)
        pipe.expire(key, 60, nx=True)
        count, _ = pipe.execute()
        return count <= limit


store = StateStore(
    redis.Redis.from_url(
        REDIS_URL,
        decode_responses=True,
        socket_timeout=5,
        health_check_interval=30
    )
)
