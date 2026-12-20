import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    status
)
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Gauge, Histogram, make_asgi_app

from database import (
    connection,
    delete_record,
    get_record,
    initialise_database,
    insert_record,
    list_records,
    records_for_services,
    update_record
)
import telemetry
from commands import correct_action, normalise
from firebase_authentication import firebase_status, get_current_user
from game import apply, fresh, hint, present
from messaging import (
    DEAD_LETTER_QUEUE,
    LLM_REQUEST_QUEUE,
    LLM_RESULT_QUEUE,
    SEMANTIC_REQUEST_QUEUE,
    SEMANTIC_RESULT_QUEUE,
    envelope,
    publisher,
    run_consumer
)
from models import (
    ActionCreate,
    CarbonCreate,
    CarbonUpdate,
    CostCalculation,
    CostCreate,
    CostUpdate,
    SCICalculation
)
from state import store


ACTIONS_PER_MINUTE = int(os.getenv("ACTIONS_PER_MINUTE", "30"))

REQUEST_FIELDS = {
    "PENDING": ["request_id", "game_id", "text", "status"],
    "WAITING_FOR_NARRATIVE": [
        "request_id", "game_id", "text", "status",
        "semantic_result", "game_result"
    ],
    "COMPLETED": [
        "request_id", "game_id", "text", "status",
        "semantic_result", "game_result", "game_state", "ai_response",
        "error"
    ]
}


HTTP_REQUESTS = Counter(
    "api_http_requests_total",
    "HTTP requests handled by the API",
    ["method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "api_http_request_seconds",
    "HTTP request latency",
    ["method", "route"]
)
GAMES_CREATED = Counter("api_games_created_total", "Games created")
GAMES_WON = Counter("api_games_won_total", "Games completed")
ACTIONS = Counter(
    "api_actions_total",
    "Actions applied to games",
    ["action", "success"]
)
PIPELINE_LATENCY = Histogram(
    "api_pipeline_seconds",
    "Time from command submission to completed narrative",
    buckets=(0.5, 1, 2, 3, 5, 8, 13, 21, 34, 60)
)
PIPELINE_STAGE = Gauge(
    "api_requests_in_stage",
    "Requests currently in each pipeline stage",
    ["stage"]
)
PIPELINE_FAILURES = Counter(
    "api_pipeline_failures_total",
    "Requests that failed in an AI service"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Run start-up work before the API accepts requests."""
    startup()
    yield


app = FastAPI(
    lifespan=lifespan,
    title="The AI Archive API",
    version="1.0.0",
    description=(
        "Game, cost and Software Carbon Intensity API for the AI Archive."
    )
)

app.mount("/metrics", make_asgi_app())


@app.middleware("http")
async def record_metrics(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)

    route = request.scope.get("route")
    path = route.path if route else "unmatched"

    if not request.url.path.startswith("/metrics"):
        HTTP_REQUESTS.labels(
            request.method, path, response.status_code
        ).inc()
        HTTP_LATENCY.labels(request.method, path).observe(
            time.perf_counter() - started
        )

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


def _set_stage(old, new):
    if old:
        PIPELINE_STAGE.labels(old).dec()
    if new:
        PIPELINE_STAGE.labels(new).inc()


def next_step(state: dict) -> str:
    """The single next action the guide should recommend.

    game.hint() (which must stay unmodified) has no case for the archive after
    fragment 1 is taken, or for a finished game, and falls through to "You have
    completed the archive.". The guide needs an accurate step in every state.
    """
    if state["status"] == "WON":
        return "The archive is complete. No further command is required."

    if state["location"] == "archive" and "fragment_1" in state["inventory"]:
        return "Move east to the laboratory."

    return hint(state)


def handle_semantic_result(message: dict, publish):
    """Apply the classified action to the game, then ask the LLM to narrate."""
    rid = message["correlation_id"]
    req = store.get_request(rid)

    if not req or req["status"] != "PENDING":
        return

    result = message["payload"]
    state = store.get_game(req["game_id"])

    if state is None:
        return complete_with_error(rid, "The game no longer exists.")

    model_action = result.get("action", "UNKNOWN")

    action = correct_action(model_action, req["text"])

    entities = normalise(
        action, req["text"], result.get("entities", {}), state
    )
    was_won = state["status"] == "WON"

    success, text = apply(state, action, entities)
    store.save_game(state)

    ACTIONS.labels(action, str(success).lower()).inc()
    if state["status"] == "WON" and not was_won:
        GAMES_WON.inc()

    view = present(state)
    req.update({
        "status": "WAITING_FOR_NARRATIVE",
        "semantic_result": {
            "action": action,
            "confidence": round(float(result.get("confidence", 0)), 4),
            "entities": entities,
            **(
                {"model_action": model_action}
                if action != model_action else {}
            )
        },
        "game_result": {"success": success, "message": text},
        "game_state": {k: v for k, v in view.items() if k != "room_items"}
    })
    store.save_request(req)
    _set_stage("PENDING", "WAITING_FOR_NARRATIVE")

    publish(
        LLM_REQUEST_QUEUE,
        envelope("llm.requested", rid, {
            "text": req["text"],
            "action": action,
            "entities": entities,
            "success": success,
            "message": text,
            "hint": next_step(state),
            "game_state": {
                "location": view["location"],
                "room": view["room"],
                "inventory": view["inventory"],
                "unlocked": view["unlocked"],
                "status": view["status"],
                "turn": view["turn"]
            }
        })
    )


def handle_llm_result(message: dict, publish=None):
    """Attach the guide's narrative and complete the request."""
    rid = message["correlation_id"]
    req = store.get_request(rid)

    if not req or req["status"] != "WAITING_FOR_NARRATIVE":
        return

    req["status"] = "COMPLETED"
    req["ai_response"] = {"message": message["payload"]["message"]}
    req["completed_at"] = time.time()
    store.save_request(req)

    _set_stage("WAITING_FOR_NARRATIVE", None)
    PIPELINE_LATENCY.observe(req["completed_at"] - req["created_at"])


def handle_dead_letter(message: dict, publish=None):
    """A worker rejected a message: complete the request with an error."""
    rid = message.get("correlation_id")
    if rid:
        complete_with_error(
            rid,
            "The command could not be processed. Please try again."
        )


def complete_with_error(rid: str, reason: str):
    req = store.get_request(rid)

    if not req or req["status"] == "COMPLETED":
        return

    state = store.get_game(req["game_id"])
    old = req["status"]

    req.update({
        "status": "COMPLETED",
        "error": reason,
        "game_result": req.get("game_result")
        or {"success": False, "message": reason},
        "ai_response": {"message": reason},
        "completed_at": time.time()
    })
    if state is not None and "game_state" not in req:
        req["game_state"] = {
            k: v for k, v in present(state).items() if k != "room_items"
        }
    store.save_request(req)

    _set_stage(old, None)
    PIPELINE_FAILURES.inc()


def consume():
    run_consumer(
        {
            SEMANTIC_RESULT_QUEUE: handle_semantic_result,
            LLM_RESULT_QUEUE: handle_llm_result,
            DEAD_LETTER_QUEUE: handle_dead_letter
        },
        on_error=handle_dead_letter
    )


def startup():
    initialise_database()

    threading.Thread(
        target=consume,
        daemon=True
    ).start()


@app.get("/health")
def health():
    body = {
        "status": "healthy",
        "database": "sqlite",
        "authentication": firebase_status()
    }

    try:
        store.ping()
        with connection() as c:
            c.execute("SELECT 1")
        publisher.ping()
    except Exception:
        body["status"] = "unhealthy"
        return JSONResponse(body, status.HTTP_503_SERVICE_UNAVAILABLE)

    return body


@app.get("/api/v1/authentication/me")
def me(user: dict = Depends(get_current_user)):
    return user


def _game_view(state: dict) -> dict:
    return {"game_id": state["game_id"], **present(state)}


def _owned_game(gid: str, user: dict) -> dict:
    state = store.get_game(gid)

    if state is None or state["owner"] != user["uid"]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Game not found")

    return state


@app.post("/api/v1/games", status_code=status.HTTP_201_CREATED)
def create_game(user: dict = Depends(get_current_user)):
    state = {"game_id": str(uuid.uuid4()), **fresh(user["uid"])}
    store.save_game(state)
    GAMES_CREATED.inc()

    return _game_view(state)


@app.get("/api/v1/games/{gid}")
def get_game(gid: str, user: dict = Depends(get_current_user)):
    return _game_view(_owned_game(gid, user))


def _request_view(req: dict) -> dict:
    return {
        k: req[k]
        for k in REQUEST_FIELDS[req["status"]]
        if k in req
    }


@app.post(
    "/api/v1/games/{gid}/actions",
    status_code=status.HTTP_202_ACCEPTED
)
def create_action(
    gid: str,
    body: ActionCreate,
    user: dict = Depends(get_current_user)
):
    _owned_game(gid, user)

    text = body.text.strip()
    if not text:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Command text must not be blank"
        )

    rid = str(body.request_id or uuid.uuid4())
    req = {
        "request_id": rid,
        "game_id": gid,
        "owner": user["uid"],
        "text": text,
        "status": "PENDING",
        "created_at": time.time()
    }

    if not store.create_request(req):
        existing = store.get_request(rid)

        if existing is None or existing["game_id"] != gid \
                or existing["owner"] != user["uid"]:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "request_id already used for another game"
            )

        return _request_view(existing)

    if not store.allow_action(user["uid"], ACTIONS_PER_MINUTE):
        store.delete_request(rid)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many commands, please slow down"
        )

    try:
        publisher.publish(
            SEMANTIC_REQUEST_QUEUE,
            envelope("semantic.requested", rid, {"text": text})
        )
    except Exception:
        store.delete_request(rid)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The game engine is busy, please try again"
        )

    _set_stage(None, "PENDING")
    return _request_view(req)


@app.get("/api/v1/requests/{rid}")
def get_request(rid: str, user: dict = Depends(get_current_user)):
    req = store.get_request(rid)

    if req is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")

    _owned_game(req["game_id"], user)

    return _request_view(req)


def _cost_row(r) -> dict:
    d = dict(r)
    d["enabled_by_default"] = bool(d["enabled_by_default"])
    return d


NOT_FOUND = {
    "microservice_costs": "Cost record not found",
    "carbon_profiles": "Carbon profile not found"
}


def _not_found(table: str):
    return HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND[table])


def _fetch(table: str, i: int, row=dict) -> dict:
    r = get_record(table, i)

    if r is None:
        raise _not_found(table)

    return row(r)


def _insert(table: str, values: dict, row=dict) -> dict:
    try:
        i = insert_record(table, values)
    except sqlite3.IntegrityError:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Service '{values['service_name']}' already exists"
        )

    return _fetch(table, i, row)


def _update(table: str, i: int, values: dict, row=dict) -> dict:
    if values and not update_record(table, i, values):
        raise _not_found(table)

    return _fetch(table, i, row)


def _delete(table: str, i: int):
    if not delete_record(table, i):
        raise _not_found(table)

    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _select_services(
    table: str,
    services: list[str] | None,
    enabled_only: bool = False
):
    names = None if services is None else list(dict.fromkeys(services))
    rows = records_for_services(table, names, enabled_only)

    if names is not None:
        missing = set(names) - {r["service_name"] for r in rows}
        if missing:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"Unknown services: {', '.join(sorted(missing))}"
            )

    if not rows:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "No services selected"
        )

    return rows


@app.get("/api/v1/costs")
def list_costs(user: dict = Depends(get_current_user)):
    return [_cost_row(r) for r in list_records("microservice_costs")]


@app.post("/api/v1/costs", status_code=status.HTTP_201_CREATED)
def create_cost(body: CostCreate, user: dict = Depends(get_current_user)):
    values = body.model_dump()
    values["enabled_by_default"] = int(values["enabled_by_default"])

    return _insert("microservice_costs", values, _cost_row)


@app.put("/api/v1/costs/{i}")
def update_cost(
    i: int,
    body: CostUpdate,
    user: dict = Depends(get_current_user)
):
    values = body.model_dump(exclude_unset=True, exclude_none=True)
    if "enabled_by_default" in values:
        values["enabled_by_default"] = int(values["enabled_by_default"])

    return _update("microservice_costs", i, values, _cost_row)


@app.delete(
    "/api/v1/costs/{i}",
    status_code=status.HTTP_204_NO_CONTENT
)
def delete_cost(i: int, user: dict = Depends(get_current_user)):
    return _delete("microservice_costs", i)


@app.post("/api/v1/costs/calculate")
def calculate_costs(
    body: CostCalculation,
    user: dict = Depends(get_current_user)
):
    rows = _select_services(
        "microservice_costs",
        body.services,
        enabled_only=True
    )
    selected = {r["service_name"] for r in rows}

    unknown = set(body.instances) - selected
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Instances given for unselected services: "
            f"{', '.join(sorted(unknown))}"
        )
    if any(n < 1 for n in body.instances.values()):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Instance counts must be at least 1"
        )

    currencies = {r["currency"] for r in rows}
    if len(currencies) > 1:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Selected services use different currencies"
        )

    items = []
    for r in rows:
        instances = body.instances.get(r["service_name"], 1)
        items.append({
            "service_name": r["service_name"],
            "cost_per_hour": r["cost_per_hour"],
            "instances": instances,
            "hours": body.hours,
            "subtotal": round(r["cost_per_hour"] * instances * body.hours, 6)
        })

    return {
        "currency": currencies.pop(),
        "hours": body.hours,
        "services": items,
        "total": round(sum(x["subtotal"] for x in items), 6)
    }


@app.get("/api/v1/carbon")
def list_carbon(user: dict = Depends(get_current_user)):
    return [dict(r) for r in list_records("carbon_profiles")]


@app.post("/api/v1/carbon", status_code=status.HTTP_201_CREATED)
def create_carbon(body: CarbonCreate, user: dict = Depends(get_current_user)):
    return _insert("carbon_profiles", body.model_dump())


@app.put("/api/v1/carbon/{i}")
def update_carbon(
    i: int,
    body: CarbonUpdate,
    user: dict = Depends(get_current_user)
):
    values = body.model_dump(exclude_unset=True, exclude_none=True)
    return _update("carbon_profiles", i, values)


@app.delete(
    "/api/v1/carbon/{i}",
    status_code=status.HTTP_204_NO_CONTENT
)
def delete_carbon(i: int, user: dict = Depends(get_current_user)):
    return _delete("carbon_profiles", i)


@app.post("/api/v1/carbon/sci")
def calculate_sci(
    body: SCICalculation,
    user: dict = Depends(get_current_user)
):
    """Software Carbon Intensity: SCI = ((E * I) + M) / R.

    E is energy (kWh), I is grid carbon intensity (gCO2e/kWh), M is embodied
    emissions (gCO2e) and R is the number of functional units. When
    functional_units is supplied it replaces each profile's stored R, so the
    whole system can be expressed per the same unit.
    """
    rows = _select_services("carbon_profiles", body.services)

    items = []
    for r in rows:
        units = body.functional_units or r["functional_unit"]
        operational = r["energy_kwh"] * r["carbon_intensity_gco2e_per_kwh"]
        embodied = r["embodied_emissions_gco2e"]
        sci = (operational + embodied) / units

        items.append({
            "service_name": r["service_name"],
            "energy_kwh": r["energy_kwh"],
            "carbon_intensity_gco2e_per_kwh":
                r["carbon_intensity_gco2e_per_kwh"],
            "operational_emissions_gco2e": operational,
            "embodied_emissions_gco2e": embodied,
            "total_emissions_gco2e": operational + embodied,
            "functional_units": units,
            "functional_unit_name": r["functional_unit_name"],
            "sci": sci,
            "sci_gco2e_per_unit": sci
        })

    energy = sum(x["energy_kwh"] for x in items)
    operational = sum(x["operational_emissions_gco2e"] for x in items)
    embodied = sum(x["embodied_emissions_gco2e"] for x in items)
    unit_names = sorted({x["functional_unit_name"] for x in items})

    sci = sum(x["sci"] for x in items)

    return {
        "formula": "SCI = ((E * I) + M) / R",
        "services": items,
        "energy_kwh": energy,
        "operational_emissions_gco2e": operational,
        "embodied_emissions_gco2e": embodied,
        "total_emissions_gco2e": operational + embodied,
        "functional_units": body.functional_units,
        "functional_unit_name": ", ".join(unit_names),
        "sci": sci,
        "sci_gco2e_per_unit": sci
    }


@app.get("/api/v1/carbon/sci/measured")
def measured_sci(
    window_minutes: int = Query(60, ge=1, le=7 * 24 * 60),
    user: dict = Depends(get_current_user)
):
    """Measured Software Carbon Intensity over the last window_minutes.

    E comes from measured CPU time, I from each service's carbon profile in
    SQLite, M from the SCI specification's time and resource share, and R is
    the number of player commands completed in the window.
    """
    try:
        measured = telemetry.measure(window_minutes)
    except Exception:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Prometheus is not available"
        )

    profiles = {
        r["service_name"]: r
        for r in records_for_services(
            "carbon_profiles", list(measured["cpu_seconds"]), False
        )
    }

    items = []
    for name, cpu in measured["cpu_seconds"].items():
        if name not in profiles:
            continue

        intensity = profiles[name]["carbon_intensity_gco2e_per_kwh"]
        energy = telemetry.energy_kwh(cpu)
        embodied = telemetry.embodied_gco2e(cpu)

        items.append({
            "service_name": name,
            "cpu_seconds": cpu,
            "energy_kwh": energy,
            "carbon_intensity_gco2e_per_kwh": intensity,
            "operational_emissions_gco2e": energy * intensity,
            "embodied_emissions_gco2e": embodied,
            "total_emissions_gco2e": energy * intensity + embodied
        })

    units = measured["commands"]
    emissions = sum(x["total_emissions_gco2e"] for x in items)

    return {
        "formula": "SCI = ((E * I) + M) / R",
        "source": "prometheus",
        "window_minutes": window_minutes,
        "functional_unit_name": "command",
        "functional_units": units,
        "services": items,
        "energy_kwh": sum(x["energy_kwh"] for x in items),
        "operational_emissions_gco2e":
            sum(x["operational_emissions_gco2e"] for x in items),
        "embodied_emissions_gco2e":
            sum(x["embodied_emissions_gco2e"] for x in items),
        "total_emissions_gco2e": emissions,
        "sci_gco2e_per_unit": emissions / units if units else None,
        "assumptions": telemetry.assumptions()
    }
