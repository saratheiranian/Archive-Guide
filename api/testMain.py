"""Unit tests for the API.

Redis is replaced by fakeredis, RabbitMQ by a recording publisher and Firebase
by a dependency override, so these tests run offline during the image build.
"""
import uuid

import fakeredis
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import database
import firebase_authentication as fa
import main
from main import app


USER = {"uid": "user-1", "email": "a@example.com"}
OTHER = {"uid": "user-2", "email": "b@example.com"}


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB", str(tmp_path / "test.db"))
    database.initialise_database()

    monkeypatch.setattr(
        main.store, "r", fakeredis.FakeRedis(decode_responses=True)
    )

    sent = []
    monkeypatch.setattr(
        main.publisher, "publish", lambda q, m: sent.append((q, m))
    )
    monkeypatch.setattr(main.publisher, "ping", lambda: True)

    current = {"user": USER}
    app.dependency_overrides[fa.get_current_user] = lambda: current["user"]

    yield {"sent": sent, "current": current}

    app.dependency_overrides.clear()


@pytest.fixture
def client():
    return TestClient(app)


def run_pipeline(rid, action, entities, confidence=0.9, narrative="Go on."):
    """Simulate both AI workers answering a request."""
    published = []

    main.handle_semantic_result(
        {
            "correlation_id": rid,
            "payload": {
                "action": action,
                "confidence": confidence,
                "entities": entities,
            },
        },
        lambda q, m: published.append((q, m)),
    )
    main.handle_llm_result(
        {"correlation_id": rid, "payload": {"message": narrative}}
    )

    return published


def act(client, gid, text, action, entities):
    r = client.post(f"/api/v1/games/{gid}/actions", json={"text": text})
    assert r.status_code == 202
    rid = r.json()["request_id"]
    run_pipeline(rid, action, entities)
    return client.get(f"/api/v1/requests/{rid}").json()


def test_health(client, monkeypatch):
    monkeypatch.setattr(main, "firebase_status", lambda: "firebase")

    r = client.get("/health")

    assert r.status_code == 200
    assert r.json() == {
        "status": "healthy",
        "database": "sqlite",
        "authentication": "firebase",
    }


def test_health_reports_redis_outage(client, monkeypatch):
    def down():
        raise ConnectionError("down")

    monkeypatch.setattr(main.store, "ping", down)

    r = client.get("/health")

    assert r.status_code == 503
    assert r.json()["status"] == "unhealthy"


def test_me(client):
    assert client.get("/api/v1/authentication/me").json() == USER


def test_endpoints_require_authentication(client):
    app.dependency_overrides.clear()

    for method, path in [
        ("get", "/api/v1/authentication/me"),
        ("post", "/api/v1/games"),
        ("get", "/api/v1/games/x"),
        ("get", "/api/v1/requests/x"),
        ("get", "/api/v1/costs"),
        ("get", "/api/v1/carbon"),
    ]:
        assert getattr(client, method)(path).status_code == 401


def test_metrics_exposed(client):
    client.get("/health")
    body = client.get("/metrics/").text

    assert "api_http_requests_total" in body


def test_create_and_get_game(client):
    r = client.post("/api/v1/games")

    assert r.status_code == 201
    game = r.json()
    assert game["owner"] == "user-1"
    assert game["location"] == "reception"
    assert game["room"]["items"] == ["access_card"]
    assert game["room_items"]["laboratory"] == ["fragment_2", "fragment_3"]

    r = client.get(f"/api/v1/games/{game['game_id']}")
    assert r.status_code == 200
    assert r.json()["game_id"] == game["game_id"]


def test_game_not_found_and_ownership(client, env):
    gid = client.post("/api/v1/games").json()["game_id"]

    assert client.get("/api/v1/games/missing").status_code == 404

    env["current"]["user"] = OTHER
    assert client.get(f"/api/v1/games/{gid}").status_code == 404
    assert client.post(
        f"/api/v1/games/{gid}/actions", json={"text": "look"}
    ).status_code == 404


def test_action_lifecycle(client, env):
    gid = client.post("/api/v1/games").json()["game_id"]

    r = client.post(
        f"/api/v1/games/{gid}/actions",
        json={"text": "take the access card"},
    )
    assert r.status_code == 202
    req = r.json()
    assert req["status"] == "PENDING"
    assert set(req) == {"request_id", "game_id", "text", "status"}

    queue, message = env["sent"][0]
    assert queue == "semantic.requests"
    assert message["correlation_id"] == req["request_id"]
    assert message["payload"] == {"text": "take the access card"}

    rid = req["request_id"]
    published = []
    main.handle_semantic_result(
        {
            "correlation_id": rid,
            "payload": {
                "action": "TAKE_ITEM",
                "confidence": 0.91,
                "entities": {"item": "access_card"},
            },
        },
        lambda q, m: published.append((q, m)),
    )

    waiting = client.get(f"/api/v1/requests/{rid}").json()
    assert waiting["status"] == "WAITING_FOR_NARRATIVE"
    assert waiting["game_result"] == {
        "success": True,
        "message": "You collected access card.",
    }
    assert "game_state" not in waiting

    queue, message = published[0]
    assert queue == "llm.requests"
    assert message["payload"]["hint"] == "Try using the access card."
    assert message["payload"]["game_state"]["inventory"] == ["access_card"]

    main.handle_llm_result(
        {"correlation_id": rid, "payload": {"message": "Use the card."}}
    )

    done = client.get(f"/api/v1/requests/{rid}").json()
    assert done["status"] == "COMPLETED"
    assert done["ai_response"] == {"message": "Use the card."}
    assert done["game_state"]["inventory"] == ["access_card"]
    assert done["game_state"]["turn"] == 1
    assert done["game_state"]["room"]["items"] == []


@pytest.mark.parametrize(
    "location, inventory, status, expected",
    [
        ("reception", [], "IN_PROGRESS", "Look for and take the access card."),
        ("archive", ["access_card"], "IN_PROGRESS",
         "Take fragment 1, then explore east."),
        ("archive", ["access_card", "fragment_1"], "IN_PROGRESS",
         "Move east to the laboratory."),
        ("exit", ["fragment_1"], "WON",
         "The archive is complete. No further command is required."),
    ],
)
def test_next_step(location, inventory, status, expected):
    state = main.fresh("u")
    state.update(location=location, inventory=inventory, status=status)

    assert main.next_step(state) == expected


def test_duplicate_results_are_ignored(client):
    gid = client.post("/api/v1/games").json()["game_id"]
    rid = client.post(
        f"/api/v1/games/{gid}/actions", json={"text": "look"}
    ).json()["request_id"]

    run_pipeline(rid, "LOOK", {})
    run_pipeline(rid, "LOOK", {})

    assert client.get(f"/api/v1/games/{gid}").json()["turn"] == 1


def test_full_playthrough_reaches_won(client):
    gid = client.post("/api/v1/games").json()["game_id"]

    steps = [
        ("take the access card", "TAKE_ITEM", {"item": "access_card"}),
        ("use the access card", "USE_ITEM", {"item": "access_card"}),
        ("go north", "MOVE", {"direction": "north"}),
        ("take fragment 1", "TAKE_ITEM", {"item": "fragment_1"}),
        ("go east", "MOVE", {"direction": "east"}),
        ("take the fragment", "TAKE_ITEM", {"item_type": "fragment"}),
        ("take fragment 2", "TAKE_ITEM", {"item": "fragment_2"}),
        ("take fragment 3", "TAKE_ITEM", {"item": "fragment_3"}),
        ("go north", "MOVE", {"direction": "north"}),
    ]

    results = [act(client, gid, *s) for s in steps]

    assert results[5]["game_result"] == {
        "success": False,
        "message": "Please specify fragment 2 or fragment 3.",
    }
    assert results[-1]["game_state"]["status"] == "WON"
    assert results[-1]["game_state"]["location"] == "exit"


def test_idempotent_request_id(client, env):
    gid = client.post("/api/v1/games").json()["game_id"]
    rid = str(uuid.uuid4())
    body = {"text": "look around", "request_id": rid}

    first = client.post(f"/api/v1/games/{gid}/actions", json=body)
    second = client.post(f"/api/v1/games/{gid}/actions", json=body)

    assert first.json()["request_id"] == rid
    assert second.json() == first.json()
    assert len(env["sent"]) == 1


def test_request_id_reused_for_other_game(client):
    gid1 = client.post("/api/v1/games").json()["game_id"]
    gid2 = client.post("/api/v1/games").json()["game_id"]
    body = {"text": "look", "request_id": str(uuid.uuid4())}

    client.post(f"/api/v1/games/{gid1}/actions", json=body)
    r = client.post(f"/api/v1/games/{gid2}/actions", json=body)

    assert r.status_code == 409


def test_request_ownership(client, env):
    gid = client.post("/api/v1/games").json()["game_id"]
    rid = client.post(
        f"/api/v1/games/{gid}/actions", json={"text": "look"}
    ).json()["request_id"]

    assert client.get("/api/v1/requests/missing").status_code == 404

    env["current"]["user"] = OTHER
    assert client.get(f"/api/v1/requests/{rid}").status_code == 404


@pytest.mark.parametrize("text", ["", "   ", "x" * 251])
def test_action_validation(client, text):
    gid = client.post("/api/v1/games").json()["game_id"]

    r = client.post(f"/api/v1/games/{gid}/actions", json={"text": text})

    assert r.status_code == 422


def test_rate_limit(client, monkeypatch):
    monkeypatch.setattr(main, "ACTIONS_PER_MINUTE", 2)
    gid = client.post("/api/v1/games").json()["game_id"]

    codes = [
        client.post(
            f"/api/v1/games/{gid}/actions", json={"text": "look"}
        ).status_code
        for _ in range(3)
    ]

    assert codes == [202, 202, 429]


def test_broker_unavailable(client, monkeypatch):
    def fail(q, m):
        raise RuntimeError("broker down")

    monkeypatch.setattr(main.publisher, "publish", fail)
    gid = client.post("/api/v1/games").json()["game_id"]

    r = client.post(f"/api/v1/games/{gid}/actions", json={"text": "look"})

    assert r.status_code == 503


def test_dead_letter_completes_with_error(client):
    gid = client.post("/api/v1/games").json()["game_id"]
    rid = client.post(
        f"/api/v1/games/{gid}/actions", json={"text": "look"}
    ).json()["request_id"]

    main.handle_dead_letter({"correlation_id": rid, "payload": {}})

    r = client.get(f"/api/v1/requests/{rid}").json()
    assert r["status"] == "COMPLETED"
    assert r["game_result"]["success"] is False
    assert r["game_state"]["location"] == "reception"
    assert "error" in r


def test_dead_letter_is_ignored_once_completed(client):
    gid = client.post("/api/v1/games").json()["game_id"]
    rid = client.post(
        f"/api/v1/games/{gid}/actions", json={"text": "look"}
    ).json()["request_id"]

    main.handle_dead_letter({"correlation_id": rid})
    first = client.get(f"/api/v1/requests/{rid}").json()

    main.handle_dead_letter({"correlation_id": rid})
    main.handle_dead_letter({"correlation_id": "unknown"})
    main.handle_dead_letter({})

    assert client.get(f"/api/v1/requests/{rid}").json() == first


def test_startup_starts_the_result_consumer(monkeypatch):
    started = []

    class FakeThread:
        def __init__(self, target, daemon):
            self.target, self.daemon = target, daemon

        def start(self):
            started.append(self)

    calls = []
    monkeypatch.setattr(main.threading, "Thread", FakeThread)
    monkeypatch.setattr(
        main, "run_consumer",
        lambda handlers, on_error: calls.append((handlers, on_error))
    )

    main.startup()

    assert len(started) == 1 and started[0].daemon
    started[0].target()
    assert calls == [(
        {
            "semantic.results": main.handle_semantic_result,
            "llm.results": main.handle_llm_result,
            "pipeline.dead_letter": main.handle_dead_letter,
        },
        main.handle_dead_letter,
    )]


def test_lifespan_runs_startup(monkeypatch):
    ran = []
    monkeypatch.setattr(main, "startup", lambda: ran.append(True))

    with TestClient(app):
        assert ran == [True]


def test_semantic_result_for_expired_game(client):
    gid = client.post("/api/v1/games").json()["game_id"]
    rid = client.post(
        f"/api/v1/games/{gid}/actions", json={"text": "look"}
    ).json()["request_id"]
    main.store.r.delete(f"game:{gid}")

    run_pipeline(rid, "LOOK", {})

    req = main.store.get_request(rid)
    assert req["status"] == "COMPLETED"
    assert req["error"] == "The game no longer exists."


def test_list_costs_sorted(client):
    rows = client.get("/api/v1/costs").json()
    names = [r["service_name"] for r in rows]

    assert names == sorted(names)
    assert len(rows) == 10
    assert rows[0]["enabled_by_default"] is True


def test_cost_crud(client):
    r = client.post(
        "/api/v1/costs",
        json={"service_name": "cache", "cost_per_hour": 0.5},
    )
    assert r.status_code == 201
    cost = r.json()
    assert cost["currency"] == "GBP"

    dup = client.post(
        "/api/v1/costs",
        json={"service_name": "cache", "cost_per_hour": 1},
    )
    assert dup.status_code == 409

    r = client.put(
        f"/api/v1/costs/{cost['id']}",
        json={"cost_per_hour": 0.75, "enabled_by_default": False},
    )
    assert r.json()["cost_per_hour"] == 0.75
    assert r.json()["enabled_by_default"] is False
    assert r.json()["description"] == ""

    assert client.put(
        f"/api/v1/costs/{cost['id']}", json={}
    ).json()["cost_per_hour"] == 0.75

    assert client.delete(f"/api/v1/costs/{cost['id']}").status_code == 204
    assert client.delete(f"/api/v1/costs/{cost['id']}").status_code == 404
    assert client.put("/api/v1/costs/9999", json={}).status_code == 404
    assert client.put(
        "/api/v1/costs/9999", json={"cost_per_hour": 1}
    ).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"service_name": "", "cost_per_hour": 1},
        {"service_name": "x", "cost_per_hour": -1},
        {"service_name": "x"},
    ],
)
def test_cost_validation(client, body):
    assert client.post("/api/v1/costs", json=body).status_code == 422


def test_calculate_costs_default_services(client):
    r = client.post("/api/v1/costs/calculate", json={"hours": 2})

    assert r.status_code == 200
    body = r.json()
    assert len(body["services"]) == 10
    assert body["total"] == pytest.approx(0.341 * 2)
    assert body["currency"] == "GBP"


def test_calculate_costs_selected_with_instances(client):
    r = client.post(
        "/api/v1/costs/calculate",
        json={
            "services": ["api", "ollama"],
            "hours": 10,
            "instances": {"api": 3},
        },
    )

    body = r.json()
    subtotals = {s["service_name"]: s["subtotal"] for s in body["services"]}
    assert subtotals == {"api": pytest.approx(0.9), "ollama": pytest.approx(1.2)}
    assert body["total"] == pytest.approx(2.1)


def test_calculate_costs_excludes_disabled(client):
    rows = {r["service_name"]: r for r in client.get("/api/v1/costs").json()}
    client.put(
        f"/api/v1/costs/{rows['grafana']['id']}",
        json={"enabled_by_default": False},
    )

    body = client.post("/api/v1/costs/calculate", json={}).json()

    assert "grafana" not in [s["service_name"] for s in body["services"]]


@pytest.mark.parametrize(
    "body, code",
    [
        ({"services": ["nope"]}, 404),
        ({"services": []}, 422),
        ({"hours": 0}, 422),
        ({"services": ["api"], "instances": {"redis": 2}}, 422),
        ({"services": ["api"], "instances": {"api": 0}}, 422),
    ],
)
def test_calculate_costs_validation(client, body, code):
    assert client.post(
        "/api/v1/costs/calculate", json=body
    ).status_code == code


def test_calculate_costs_mixed_currencies(client):
    client.post(
        "/api/v1/costs",
        json={"service_name": "gpu", "cost_per_hour": 1, "currency": "USD"},
    )

    r = client.post(
        "/api/v1/costs/calculate", json={"services": ["api", "gpu"]}
    )

    assert r.status_code == 422


def test_carbon_crud(client):
    rows = client.get("/api/v1/carbon").json()
    assert [r["service_name"] for r in rows] == sorted(
        r["service_name"] for r in rows
    )

    body = {
        "service_name": "grafana",
        "energy_kwh": 0.01,
        "carbon_intensity_gco2e_per_kwh": 200,
        "embodied_emissions_gco2e": 0.1,
        "functional_unit": 100,
    }
    r = client.post("/api/v1/carbon", json=body)
    assert r.status_code == 201
    i = r.json()["id"]

    assert client.post("/api/v1/carbon", json=body).status_code == 409

    r = client.put(f"/api/v1/carbon/{i}", json={"notes": "estimate"})
    assert r.json()["notes"] == "estimate"
    assert r.json()["energy_kwh"] == 0.01

    assert client.put(
        f"/api/v1/carbon/{i}", json={"functional_unit": 0}
    ).status_code == 422
    assert client.delete(f"/api/v1/carbon/{i}").status_code == 204
    assert client.delete(f"/api/v1/carbon/{i}").status_code == 404


def test_sci_single_service(client):
    r = client.post("/api/v1/carbon/sci", json={"services": ["api"]})

    body = r.json()
    assert body["energy_kwh"] == pytest.approx(0.02)
    assert body["operational_emissions_gco2e"] == pytest.approx(3.6)
    assert body["embodied_emissions_gco2e"] == pytest.approx(0.45)
    assert body["sci_gco2e_per_unit"] == pytest.approx(0.00405)


def test_sci_keeps_full_precision_for_tiny_values(client):
    client.post("/api/v1/carbon", json={
        "service_name": "marker",
        "energy_kwh": 0.0012345,
        "carbon_intensity_gco2e_per_kwh": 211.7,
        "embodied_emissions_gco2e": 0.0321,
        "functional_unit": 987654,
    })

    body = client.post(
        "/api/v1/carbon/sci", json={"services": ["marker"]}
    ).json()

    expected = ((0.0012345 * 211.7) + 0.0321) / 987654
    assert body["sci"] == pytest.approx(expected, rel=1e-12)
    assert body["services"][0]["sci"] == pytest.approx(expected, rel=1e-12)
    assert body["sci_gco2e_per_unit"] == body["sci"]


def test_missing_records_name_the_resource(client):
    cost = client.put("/api/v1/costs/9999", json={"cost_per_hour": 1})
    carbon = client.put("/api/v1/carbon/9999", json={"notes": "x"})

    assert cost.status_code == carbon.status_code == 404
    assert cost.json() == {"detail": "Cost record not found"}
    assert carbon.json() == {"detail": "Carbon profile not found"}
    assert client.delete("/api/v1/carbon/9999").json() == {
        "detail": "Carbon profile not found"
    }


def test_sci_all_services_with_shared_units(client):
    body = client.post(
        "/api/v1/carbon/sci", json={"functional_units": 500}
    ).json()

    energy = 0.020 + 0.035 + 0.055 + 0.120 + 0.018 + 0.018 + 0.012 + 0.008
    embodied = 0.45 + 0.70 + 1.10 + 2.40 + 0.35 + 0.35 + 0.20 + 0.15

    assert len(body["services"]) == 8
    assert body["energy_kwh"] == pytest.approx(energy)
    assert body["sci_gco2e_per_unit"] == pytest.approx(
        (energy * 180 + embodied) / 500
    )


@pytest.mark.parametrize(
    "body, code",
    [
        ({"services": ["nope"]}, 404),
        ({"functional_units": 0}, 422),
    ],
)
def test_sci_validation(client, body, code):
    assert client.post("/api/v1/carbon/sci", json=body).status_code == code


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer ", "token"])
def test_get_current_user_rejects_bad_header(header):
    with pytest.raises(HTTPException) as e:
        fa.get_current_user(header)

    assert e.value.status_code == 401


def test_get_current_user_with_valid_token(monkeypatch):
    monkeypatch.setattr(
        fa,
        "verify_firebase_token",
        lambda t: {
            "uid": "abc",
            "email": "x@example.com",
            "firebase": {"sign_in_provider": "password"},
        } if t == "good" else None,
    )

    user = fa.get_current_user("Bearer good")

    assert user["uid"] == "abc"
    assert user["provider"] == "password"


def test_verify_token_invalid(monkeypatch):
    monkeypatch.setattr(fa, "initialise_firebase", lambda: None)

    def bad(token, **kwargs):
        raise ValueError("bad token")

    monkeypatch.setattr(fa.auth, "verify_id_token", bad)

    with pytest.raises(HTTPException) as e:
        fa.verify_firebase_token("x")

    assert e.value.status_code == 401


def test_verify_token_valid(monkeypatch):
    monkeypatch.setattr(fa, "initialise_firebase", lambda: None)
    monkeypatch.setattr(
        fa.auth, "verify_id_token", lambda token, **kw: {"uid": token}
    )

    assert fa.verify_firebase_token("u1") == {"uid": "u1"}


def test_verify_token_without_credentials(monkeypatch):
    def missing():
        raise FileNotFoundError

    monkeypatch.setattr(fa, "initialise_firebase", missing)

    with pytest.raises(HTTPException) as e:
        fa.verify_firebase_token("x")

    assert e.value.status_code == 503
    assert fa.firebase_status() == "firebase-not-configured"


def test_firebase_status_when_configured(monkeypatch):
    monkeypatch.setattr(fa, "initialise_firebase", lambda: None)

    assert fa.firebase_status() == "firebase"


def test_initialise_firebase_reuses_existing_app(monkeypatch):
    monkeypatch.setattr(fa.firebase_admin, "_apps", {"[DEFAULT]": object()})
    monkeypatch.setattr(fa.firebase_admin, "get_app", lambda: "existing")

    assert fa.initialise_firebase.__wrapped__() == "existing"


def test_initialise_firebase_with_emulator(monkeypatch):
    monkeypatch.setattr(fa.firebase_admin, "_apps", {})
    monkeypatch.setenv("FIREBASE_AUTH_EMULATOR_HOST", "localhost:9099")
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "demo-test")
    monkeypatch.setattr(
        fa.firebase_admin, "initialize_app", lambda **kw: kw
    )

    app_options = fa.initialise_firebase.__wrapped__()

    assert app_options == {"options": {"projectId": "demo-test"}}


def test_health_reports_rabbitmq_outage(client, monkeypatch):
    def down():
        raise ConnectionError("down")

    monkeypatch.setattr(main.publisher, "ping", down)

    r = client.get("/health")

    assert r.status_code == 503
    assert r.json()["status"] == "unhealthy"


def test_pipeline_understands_everyday_phrasing(client):
    """Phrases the worker's entities() misses still play the game to WON."""
    gid = client.post("/api/v1/games").json()["game_id"]

    steps = [
        ("pick up the card", "TAKE_ITEM", {}),
        ("unlock the door", "USE_ITEM", {}),
        ("go through the door", "MOVE", {}),
        ("grab the fragment", "TAKE_ITEM", {"item_type": "fragment"}),
        ("head east", "MOVE", {"direction": "east"}),
        ("take fragment two", "TAKE_ITEM", {"item_type": "fragment"}),
        ("take the third fragment", "TAKE_ITEM", {"item_type": "fragment"}),
        ("go n", "MOVE", {}),
    ]

    for text, action, entities in steps:
        body = act(client, gid, text, action, entities)
        assert body["game_result"]["success"], (text, body)

    assert body["game_state"]["status"] == "WON"
    assert body["semantic_result"]["entities"] == {"direction": "north"}


def test_llm_receives_normalised_entities(client, env):
    gid = client.post("/api/v1/games").json()["game_id"]
    rid = client.post(
        f"/api/v1/games/{gid}/actions", json={"text": "take the keycard"}
    ).json()["request_id"]

    published = run_pipeline(rid, "TAKE_ITEM", {})

    queue, message = published[0]
    assert queue == "llm.requests"
    assert message["payload"]["entities"] == {"item": "access_card"}
    assert message["payload"]["success"] is True


def fake_measure(cpu, commands):
    return lambda window: {"cpu_seconds": cpu, "commands": commands}


def test_measured_sci(client, monkeypatch):
    monkeypatch.setattr(main.telemetry, "measure", fake_measure(
        {"api": 36.0, "semantic-worker": 0.0, "llm-worker": 0.0,
         "ollama": 360.0},
        10.0,
    ))

    r = client.get("/api/v1/carbon/sci/measured?window_minutes=30")

    assert r.status_code == 200
    body = r.json()
    assert body["window_minutes"] == 30
    assert body["functional_units"] == 10.0
    assert body["functional_unit_name"] == "command"
    assert body["source"] == "prometheus"

    api = next(x for x in body["services"] if x["service_name"] == "api")
    assert api["energy_kwh"] == pytest.approx(0.00012)
    assert api["operational_emissions_gco2e"] == pytest.approx(0.0216)
    assert api["embodied_emissions_gco2e"] == pytest.approx(
        1_200_000 * 36 / (4 * 365 * 24 * 3600 * 4)
    )

    total = sum(x["total_emissions_gco2e"] for x in body["services"])
    assert body["total_emissions_gco2e"] == pytest.approx(total)
    assert body["sci_gco2e_per_unit"] == pytest.approx(total / 10)
    assert body["assumptions"]["host_cpu_cores"] == 4


def test_measured_sci_skips_services_without_a_profile(client, monkeypatch):
    rows = client.get("/api/v1/carbon").json()
    ollama = next(x for x in rows if x["service_name"] == "ollama")
    client.delete(f"/api/v1/carbon/{ollama['id']}")

    monkeypatch.setattr(main.telemetry, "measure", fake_measure(
        {"api": 1.0, "ollama": 50.0}, 0.0
    ))

    body = client.get("/api/v1/carbon/sci/measured").json()

    assert [x["service_name"] for x in body["services"]] == ["api"]
    assert body["window_minutes"] == 60
    assert body["sci_gco2e_per_unit"] is None


def test_measured_sci_without_prometheus(client, monkeypatch):
    def down(window):
        raise OSError("connection refused")

    monkeypatch.setattr(main.telemetry, "measure", down)

    r = client.get("/api/v1/carbon/sci/measured")

    assert r.status_code == 503
    assert r.json()["detail"] == "Prometheus is not available"


@pytest.mark.parametrize("window", [0, 10081])
def test_measured_sci_validates_window(client, window):
    r = client.get(f"/api/v1/carbon/sci/measured?window_minutes={window}")
    assert r.status_code == 422


def test_a_clear_verb_corrects_a_take_use_mix_up(client):
    """Seen live: the model classified "pick up the card" as USE_ITEM."""
    gid = client.post("/api/v1/games").json()["game_id"]

    body = act(
        client, gid, "pick up the card", "USE_ITEM", {"item": "access_card"}
    )

    assert body["semantic_result"]["action"] == "TAKE_ITEM"
    assert body["semantic_result"]["model_action"] == "USE_ITEM"
    assert body["game_result"] == {
        "success": True, "message": "You collected access card."
    }


def test_model_action_is_hidden_when_not_corrected(client):
    gid = client.post("/api/v1/games").json()["game_id"]

    body = act(client, gid, "take the access card", "TAKE_ITEM",
               {"item": "access_card"})

    assert "model_action" not in body["semantic_result"]
