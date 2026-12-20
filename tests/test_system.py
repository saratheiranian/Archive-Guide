"""End-to-end system tests for the running AI Archive stack.

Run with:
    docker compose --profile test run --rm tests

The tests talk to the API over HTTP exactly like the frontend does. Requests
that need a user sign in a temporary Firebase account, using either
FIREBASE_WEB_API_KEY (real Firebase project) or FIREBASE_AUTH_EMULATOR_HOST
(local Auth emulator). The account is deleted when the tests finish.
"""
import os
import time
import uuid

import pytest
import requests


BASE_URL = os.getenv("BASE_URL", "http://api:8000").rstrip("/")
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://frontend").rstrip("/")
API_KEY = os.getenv("FIREBASE_WEB_API_KEY", "")
EMULATOR = os.getenv("FIREBASE_AUTH_EMULATOR_HOST", "")
PIPELINE_TIMEOUT = float(os.getenv("PIPELINE_TIMEOUT_SECONDS", "90"))


def identity_url(method: str) -> str:
    if EMULATOR:
        base = f"http://{EMULATOR}/identitytoolkit.googleapis.com"
    else:
        base = "https://identitytoolkit.googleapis.com"
    return f"{base}/v1/accounts:{method}?key={API_KEY or 'emulator'}"


@pytest.fixture(scope="session")
def token():
    if not (API_KEY or EMULATOR):
        pytest.skip(
            "Set FIREBASE_WEB_API_KEY in .env to run authenticated tests"
        )

    r = requests.post(
        identity_url("signUp"),
        json={
            "email": f"system-test-{uuid.uuid4().hex[:10]}@example.com",
            "password": uuid.uuid4().hex,
            "returnSecureToken": True,
        },
        timeout=15,
    )
    assert r.status_code == 200, r.text
    id_token = r.json()["idToken"]

    yield id_token

    requests.post(identity_url("delete"), json={"idToken": id_token}, timeout=15)


@pytest.fixture(scope="session")
def api(token):
    s = requests.Session()
    s.headers.update({
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    })
    return s


def url(path: str) -> str:
    return BASE_URL + path


def new_game(api) -> dict:
    r = api.post(url("/api/v1/games"))
    assert r.status_code == 201, r.text
    return r.json()


def wait_for(api, rid: str) -> dict:
    deadline = time.time() + PIPELINE_TIMEOUT
    seen = set()

    while time.time() < deadline:
        r = api.get(url(f"/api/v1/requests/{rid}"))
        assert r.status_code == 200, r.text
        body = r.json()
        seen.add(body["status"])

        assert body["status"] in {
            "PENDING", "WAITING_FOR_NARRATIVE", "COMPLETED"
        }
        if body["status"] == "COMPLETED":
            return body
        time.sleep(0.5)

    pytest.fail(f"Request {rid} not completed in time (saw {seen})")


def play(api, gid: str, text: str) -> dict:
    r = api.post(url(f"/api/v1/games/{gid}/actions"), json={"text": text})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "PENDING"
    assert body["text"] == text
    return wait_for(api, body["request_id"])


def test_health():
    r = requests.get(url("/health"), timeout=10)

    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "healthy"
    assert body["database"] == "sqlite"
    assert body["authentication"].startswith("firebase")


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/api/v1/authentication/me"),
        ("POST", "/api/v1/games"),
        ("GET", "/api/v1/games/some-game"),
        ("POST", "/api/v1/games/some-game/actions"),
        ("GET", "/api/v1/requests/some-request"),
        ("GET", "/api/v1/costs"),
        ("POST", "/api/v1/costs/calculate"),
        ("GET", "/api/v1/carbon"),
        ("POST", "/api/v1/carbon/sci"),
        ("GET", "/api/v1/carbon/sci/measured"),
    ],
)
def test_protected_endpoints_reject_missing_token(method, path):
    r = requests.request(method, url(path), json={}, timeout=10)

    assert r.status_code == 401


def test_invalid_token_is_rejected():
    r = requests.get(
        url("/api/v1/authentication/me"),
        headers={"Authorization": "Bearer not-a-real-token"},
        timeout=10,
    )

    assert r.status_code in (401, 503)


def test_metrics_endpoint():
    r = requests.get(url("/metrics/"), timeout=10)

    assert r.status_code == 200
    assert "api_http_requests_total" in r.text


def test_frontend_serves_client_and_proxies_health():
    try:
        page = requests.get(FRONTEND_URL + "/", timeout=5)
    except requests.ConnectionError:
        pytest.skip("frontend is not running (start the full stack)")

    assert page.status_code == 200
    assert "The AI Archive" in page.text
    assert requests.get(FRONTEND_URL + "/health", timeout=5).json()[
        "status"
    ] == "healthy"


def test_me(api):
    body = api.get(url("/api/v1/authentication/me")).json()

    assert body["uid"]
    assert body["email"].startswith("system-test-")


def test_create_and_get_game(api):
    game = new_game(api)

    assert game["location"] == "reception"
    assert game["inventory"] == []
    assert game["turn"] == 0
    assert game["status"] == "IN_PROGRESS"
    assert game["room"]["items"] == ["access_card"]

    r = api.get(url(f"/api/v1/games/{game['game_id']}"))
    assert r.status_code == 200
    assert r.json()["game_id"] == game["game_id"]


def test_unknown_game_and_request(api):
    assert api.get(url("/api/v1/games/does-not-exist")).status_code == 404
    assert api.get(url("/api/v1/requests/does-not-exist")).status_code == 404


def test_action_goes_through_both_ai_services(api):
    gid = new_game(api)["game_id"]

    result = play(api, gid, "take the access card")

    assert result["semantic_result"]["action"] == "TAKE_ITEM"
    assert result["semantic_result"]["entities"] == {"item": "access_card"}
    assert 0 < result["semantic_result"]["confidence"] <= 1
    assert result["game_result"] == {
        "success": True,
        "message": "You collected access card.",
    }
    assert result["game_state"]["inventory"] == ["access_card"]
    assert result["game_state"]["turn"] == 1

    narrative = result["ai_response"]["message"]
    assert narrative.strip()
    assert len(narrative.split()) <= 46


def test_full_playthrough_with_natural_language(api):
    gid = new_game(api)["game_id"]

    commands = [
        "pick up the access card",
        "use the access card",
        "go north",
        "take fragment 1",
        "move east",
        "collect fragment 2",
        "take fragment 3",
        "go north",
    ]
    results = [play(api, gid, c) for c in commands]

    assert all(r["game_result"]["success"] for r in results), [
        (c, r["game_result"]) for c, r in zip(commands, results)
    ]
    final = results[-1]["game_state"]
    assert final["status"] == "WON"
    assert final["location"] == "exit"
    assert sorted(final["inventory"]) == [
        "access_card", "fragment_1", "fragment_2", "fragment_3"
    ]


def test_playthrough_with_everyday_phrasing(api):
    """Commands whose entities the API completes from the text and state."""
    gid = new_game(api)["game_id"]

    commands = [
        "pick up the card",
        "unlock the door",
        "go through the door",
        "collect the fragment",
        "go east",
        "take fragment two",
        "take the third fragment",
        "go north",
    ]
    results = [play(api, gid, c) for c in commands]

    assert all(r["game_result"]["success"] for r in results), [
        (c, r["semantic_result"], r["game_result"])
        for c, r in zip(commands, results)
    ]
    assert results[-1]["game_state"]["status"] == "WON"


def test_game_rules_are_enforced(api):
    gid = new_game(api)["game_id"]

    locked = play(api, gid, "go north")
    assert locked["game_result"] == {
        "success": False,
        "message": "The door is locked.",
    }
    assert locked["game_state"]["location"] == "reception"


def test_hint_and_inventory(api):
    gid = new_game(api)["game_id"]

    hint = play(api, gid, "give me a hint")
    assert hint["semantic_result"]["action"] == "ASK_FOR_HINT"
    assert hint["game_result"]["message"] == (
        "Look for and take the access card."
    )

    inventory = play(api, gid, "what am I carrying")
    assert inventory["game_result"]["message"] == "Inventory: empty"


def test_idempotent_request_id(api):
    gid = new_game(api)["game_id"]
    body = {"text": "look around", "request_id": str(uuid.uuid4())}

    first = api.post(url(f"/api/v1/games/{gid}/actions"), json=body)
    second = api.post(url(f"/api/v1/games/{gid}/actions"), json=body)

    assert first.json()["request_id"] == body["request_id"]
    assert second.json()["request_id"] == body["request_id"]

    wait_for(api, body["request_id"])
    assert api.get(url(f"/api/v1/games/{gid}")).json()["turn"] == 1


@pytest.mark.parametrize("text", ["", "   ", "x" * 251])
def test_action_validation(api, text):
    gid = new_game(api)["game_id"]

    r = api.post(url(f"/api/v1/games/{gid}/actions"), json={"text": text})

    assert r.status_code == 422


def test_cost_crud_and_calculation(api):
    name = f"test-service-{uuid.uuid4().hex[:8]}"

    created = api.post(
        url("/api/v1/costs"),
        json={"service_name": name, "cost_per_hour": 0.5,
              "enabled_by_default": False},
    )
    assert created.status_code == 201
    cid = created.json()["id"]

    try:
        assert api.post(
            url("/api/v1/costs"),
            json={"service_name": name, "cost_per_hour": 1},
        ).status_code == 409

        updated = api.put(
            url(f"/api/v1/costs/{cid}"), json={"cost_per_hour": 0.25}
        ).json()
        assert updated["cost_per_hour"] == 0.25

        names = [c["service_name"] for c in api.get(url("/api/v1/costs")).json()]
        assert names == sorted(names)
        assert name in names

        calc = api.post(
            url("/api/v1/costs/calculate"),
            json={"services": [name, "api"], "hours": 4,
                  "instances": {name: 2}},
        ).json()
        subtotals = {s["service_name"]: s["subtotal"] for s in calc["services"]}
        assert subtotals[name] == pytest.approx(0.25 * 4 * 2)
        assert calc["total"] == pytest.approx(sum(subtotals.values()))

        default = api.post(url("/api/v1/costs/calculate"), json={}).json()
        assert name not in [s["service_name"] for s in default["services"]]
    finally:
        assert api.delete(url(f"/api/v1/costs/{cid}")).status_code == 204

    assert api.delete(url(f"/api/v1/costs/{cid}")).status_code == 404


def test_cost_validation(api):
    assert api.post(
        url("/api/v1/costs"), json={"service_name": "x", "cost_per_hour": -1}
    ).status_code == 422
    assert api.post(
        url("/api/v1/costs/calculate"), json={"hours": 0}
    ).status_code == 422
    assert api.post(
        url("/api/v1/costs/calculate"), json={"services": ["nope"]}
    ).status_code == 404


def test_carbon_crud_and_sci(api):
    name = f"test-service-{uuid.uuid4().hex[:8]}"

    created = api.post(
        url("/api/v1/carbon"),
        json={
            "service_name": name,
            "energy_kwh": 0.05,
            "carbon_intensity_gco2e_per_kwh": 200,
            "embodied_emissions_gco2e": 2,
            "functional_unit": 100,
        },
    )
    assert created.status_code == 201
    cid = created.json()["id"]

    try:
        sci = api.post(
            url("/api/v1/carbon/sci"), json={"services": [name]}
        ).json()
        assert sci["operational_emissions_gco2e"] == pytest.approx(10)
        assert sci["sci_gco2e_per_unit"] == pytest.approx(0.12)

        api.put(url(f"/api/v1/carbon/{cid}"), json={"functional_unit": 200})
        sci = api.post(
            url("/api/v1/carbon/sci"), json={"services": [name]}
        ).json()
        assert sci["sci_gco2e_per_unit"] == pytest.approx(0.06)

        shared = api.post(
            url("/api/v1/carbon/sci"),
            json={"services": [name], "functional_units": 1000},
        ).json()
        assert shared["sci_gco2e_per_unit"] == pytest.approx(0.012)
    finally:
        assert api.delete(url(f"/api/v1/carbon/{cid}")).status_code == 204


def test_sci_for_whole_system(api):
    body = api.post(url("/api/v1/carbon/sci"), json={}).json()

    assert body["formula"] == "SCI = ((E * I) + M) / R"
    assert len(body["services"]) >= 8
    assert body["sci_gco2e_per_unit"] > 0
    assert body["total_emissions_gco2e"] == pytest.approx(
        body["operational_emissions_gco2e"] + body["embodied_emissions_gco2e"]
    )


def test_measured_sci_from_prometheus(api):
    """Prometheus may still be starting, so allow it up to 60 seconds."""
    deadline = time.time() + 60

    while True:
        r = api.get(url("/api/v1/carbon/sci/measured?window_minutes=60"))
        if r.status_code != 503 or time.time() > deadline:
            break
        time.sleep(3)

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "prometheus"
    assert body["functional_unit_name"] == "command"
    assert {s["service_name"] for s in body["services"]} >= {
        "api", "semantic-worker", "llm-worker", "ollama"
    }
    assert body["total_emissions_gco2e"] == pytest.approx(
        body["operational_emissions_gco2e"] + body["embodied_emissions_gco2e"]
    )
    if body["functional_units"]:
        assert body["sci_gco2e_per_unit"] == pytest.approx(
            body["total_emissions_gco2e"] / body["functional_units"]
        )
    else:
        assert body["sci_gco2e_per_unit"] is None
