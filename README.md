# The AI Archive

Cloud-native backend for **The AI Archive**, which is a little game with a natural language interface. The player issues commands like *"pick up the access card"*. An embedding model translates commands to game actions, the deterministic game engine processes it, and the LLM-based guide hosted by Ollama generates a short hint.

After the [Firebase setup](#1-before-the-first-run-firebase), the entire system is built and started with only two commands and works on a machine that is made up of a CPU having **4 cores, 16GB RAM, and 50GB disk**.

```bash
docker compose build
docker compose up
```

Then open **http://localhost:8080** to sign up using your email and password and start playing.

---

## Highlights: advanced features and optimisations

Apart from the necessary end-points, the system also comprises:

| Area | Feature | Details |
|---|---|---|
| AI quality | **Grounded RAG guide.** The LLM only sees the validated game result plus the two most relevant knowledge sections, and every reply is checked against the game state before the player sees it. | [Section 4](#4-how-a-command-flows-through-the-system), [7](#7-ai-models-and-resource-budget) |
| AI quality | **Understands everyday phrasing.** A clear verb corrects the model's take/use mix-ups, and "pick up the card", "use the card", "unlock the door", "go through the door", "take fragment two", "take the third fragment" and "take fragment3" all work. The API completes the semantic worker's entities from the text and the game state, so the provided `entities()` and `game.py` stay unchanged. | [Section 4](#4-how-a-command-flows-through-the-system) |
| AI quality | **Hallucination filter.** Replies that invent items, rooms, events or a win are rejected and replaced by a safe answer. | [Section 4](#4-how-a-command-flows-through-the-system) |
| Reliability | **Always playable.** A deterministic fallback answers while models download or if Ollama is slow, so the game never blocks. | [Section 4](#4-how-a-command-flows-through-the-system) |
| Reliability | **Idempotent commands, dead-letter queue, automatic reconnection.** A retried command is never applied twice, a failed message (in a worker *or* in the API) never leaves a request stuck, and every service reconnects to RabbitMQ on its own. `/health` checks Redis, SQLite and RabbitMQ. | [Section 4](#4-how-a-command-flows-through-the-system) |
| Performance | **Response cache, model warm-up, tuned context sizes, `prefetch_count=1`.** Repeated situations skip the LLM, the first player doesn't wait for a cold model, and memory use stays small. | [Section 7](#7-ai-models-and-resource-budget) |
| Performance | **Embedding model baked into the image.** The semantic worker starts instantly and needs no internet at runtime. | [Section 7](#7-ai-models-and-resource-budget) |
| Resources | **Fits 4 cores and 16 GB.** Models were chosen and memory limits set for that budget: the limits of all services add up to about 11 GB, and the three AI models together are about 1.4 GB. | [Section 7](#7-ai-models-and-resource-budget) |
| Testing | **100% unit test coverage, enforced in the build.** If a test fails or coverage drops, `docker compose build` fails. **31 system tests** run against the live stack with one command, including two full playthroughs. | [Section 9](#9-testing) |
| Delivery | **CI pipeline.** `.github/workflows/ci.yml` builds every image (running the unit tests and coverage gate) on each push. | [Section 9](#9-testing) |
| Security | **Firebase token verification, per-user ownership, rate limiting, credentials as a Docker secret, non-root containers.** | [Section 10](#10-security) |
| Operations | **Prometheus and Grafana provisioned automatically**, with per-queue RabbitMQ metrics, pipeline latency, AI response sources, Redis metrics through `redis-exporter` and **seven alert rules** (service down, Redis down, pipeline failures, slow commands, API errors, queue backlog, LLM not ready). | [Section 8](#8-monitoring) |
| Sustainability | **Cost and Software Carbon Intensity endpoints** backed by SQLite, with input validation. | [Section 6](#6-costs-and-software-carbon-intensity) |
| Sustainability | **Measured SCI from live telemetry.** `GET /api/v1/carbon/sci/measured` computes the SCI per player command from the CPU time each service really used (Prometheus), the carbon intensities in SQLite, and embodied emissions apportioned as the SCI specification describes. | [Section 6](#6-costs-and-software-carbon-intensity) |

---

## Contents

1. [Before the first run: Firebase](#1-before-the-first-run-firebase)
2. [Architecture](#2-architecture)
3. [Services, ports and naming](#3-services-ports-and-naming)
4. [How a command flows through the system](#4-how-a-command-flows-through-the-system)
5. [API reference](#5-api-reference)
6. [Costs and Software Carbon Intensity](#6-costs-and-software-carbon-intensity)
7. [AI models and resource budget](#7-ai-models-and-resource-budget)
8. [Monitoring](#8-monitoring)
9. [Testing](#9-testing)
10. [Security](#10-security)
11. [Configuration (.env)](#11-configuration-env)
12. [Project structure](#12-project-structure)
13. [Troubleshooting](#13-troubleshooting)

---

## 1. Before the first run: Firebase

For authentication, Firebase is used. Credentials are **not** included in this repository, so add your own before the first run:

```bash
cp .env.example .env   # then fill in FIREBASE_WEB_API_KEY and a Grafana password
```

Then provide these two files for your own Firebase project. `.env` and `firebase_credentials.json` are ignored by Git and must never be committed.

| File | What goes in it | Where to find it in the Firebase console |
|---|---|---|
| `frontend/firebase-config.js` | Web app config (`apiKey`, `authDomain`, `projectId`, ...) | Project settings → General → Your apps → Web app → *SDK setup and configuration* |
| `firebase_credentials.json` | Service-account private key used by the API to verify tokens | Project settings → Service accounts → *Generate new private key* |

Also enable **Authentication → Sign-in method → Email/Password**.

The `apiKey` is also defined in `.env` under the key `FIREBASE_WEB_API_KEY`, allowing the tests to log in using a temporary test user (refer to [Testing](#9-testing)).

> The API still starts without credentials. `/health` then reports
> `"authentication": "firebase-not-configured"` and protected endpoints return 503.

---

## 2. Architecture

```
                        ┌──────────────┐
  Browser ──:8080──────▶│   frontend   │  nginx: static client + reverse proxy
  (Firebase JS SDK      └──────┬───────┘
   issues ID token)            │ /api/*, /health
                               ▼
                        ┌──────────────┐  verifies Firebase ID tokens
                        │     api      │  FastAPI + game.py
                        └─┬────┬────┬──┘
           runtime state  │    │    │  persistent cost / carbon data
              ┌───────────┘    │    └──────────┐
              ▼                │               ▼
        ┌──────────┐           │         ┌──────────┐
        │  redis   │           │         │  SQLite  │ (./data/cloud_ai.db)
        └──────────┘           ▼         └──────────┘
                        ┌──────────────┐
                        │   rabbitmq   │  durable queues + dead-letter queue
                        └──┬────────┬──┘
          semantic.requests│        │llm.requests
                           ▼        ▼
                ┌────────────────┐ ┌────────────┐     ┌──────────┐
                │semantic-worker │ │ llm-worker │────▶│  ollama  │
                │ MiniLM-L6-v2   │ │ RAG + guide│     │ qwen2.5  │
                └────────────────┘ └────────────┘     └──────────┘

        prometheus ◀── scrapes api, workers, rabbitmq, redis-exporter ──▶ grafana (:3000)
```

* **The only piece of software that interacts with Redis is the API.** Frontend and AI workers have no information about internal state. AI workers get only necessary information from queue messages.
* **Two data storage systems exist with distinct responsibilities.** Redis stores fast and volatile state information: games (7 days TTL), action requests (24 hours TTL), and rate limiters. SQLite stores persistent information about service costs and carbon footprints.
* **Service communication is asynchronous.** Browser sends a request to the service and receives `request_id` immediately, then polls it until the `COMPLETED` state.

---

## 3. Services, ports and naming

The names of the provided services, their ports, and the compose project name (`ai-archive`) remain unchanged. The new services use the service names listed in the cost and carbon tables within `database.py`.

| Service | Image / build | Host port | Purpose |
|---|---|---|---|
| `frontend` | `./frontend` (nginx) | **8080** | Game client, proxies `/api` and `/health` to the API |
| `api` | `./api` (FastAPI) | **8000** | REST API, game engine, auth, costs, SCI (`/docs` for Swagger) |
| `semantic-worker` | `./semantic_worker` | – | Classifies commands with `all-MiniLM-L6-v2` |
| `llm-worker` | `./llm_worker` | – | RAG over `descriptions/knowledge`, calls Ollama |
| `ollama` | `ollama/ollama:0.12.6` | – | CPU model server |
| `rabbitmq` | `rabbitmq:3.13-management-alpine` | – | Message broker |
| `redis` | `redis:7.4-alpine` | – | Runtime state store |
| `redis-exporter` | `oliver006/redis_exporter` | – | Exposes Redis metrics to Prometheus (as in the Chapter 12 monitoring lab) |
| `prometheus` | `prom/prometheus:v3.5.0` | **9090** | Metrics collection |
| `grafana` | `grafana/grafana:12.2.0` | **3000** | Dashboard (login from `.env`) |
| `tests` | `./tests` (profile `test`) | – | System tests, run with `docker compose run --rm tests` |

**Queue names** follow `<service>.<direction>`: `semantic.requests`,
`semantic.results`, `llm.requests`, `llm.results` and `pipeline.dead_letter`.

---

## 4. How a command flows through the system

1. **`POST /api/v1/games/{id}/actions`.** Token and game ownership checks are performed by the API. The request is stored in Redis as `PENDING` and sent to `semantic.requests` channel. After that, the API responds with `202` status and `request_id`.
2. **The semantic worker** embeds the text, finds the closest example intent (`predict`), extracts items and directions (`entities`) and publishes to `semantic.results`.
3. **The API consumer** (background thread) first validates the action. The embedding model sometimes confuses take and use (it classified "pick up the card" as `USE_ITEM`), so when the command contains a clear verb (*take, pick up, grab, collect, get* or *use, unlock, open, activate*), the API uses that verb to settle a `TAKE_ITEM`/`USE_ITEM` mix-up. No other actions are ever altered, and `semantic_result.model_action` shows the model's original decision whenever a correction has been applied. Then, it completes the worker's entities from the text of the command and the state of the game (`api/commands.py`): card synonyms ("card", "keycard", "key"), fragment numbers as words, ordinals or `fragment3` / `#3`, access card in hand for "unlock the door", full word directions ("northeast" is not "east") including `n`/`s`/`e`/`w`, and the only way out for "go through the door". It then applies the action with `game.apply()`. It saves the new state of the game and marks the request `WAITING_FOR_NARRATIVE`. Then it publishes the validated result, the next step and a compact state of the game to `llm.requests`. The next step comes from `game.hint()`, plus two extra cases which `hint()` cannot handle: the archive after fragment 1 is collected, and the completed game.
4. **The LLM worker** finds two most relevant knowledge sections using Ollama embeddings. Then it asks the chat model for a reply of no more than 45 words, based only on that context and the validated facts. The reply is checked against the list of validated facts (see below). Finally, it publishes to `llm.results`.
5. **The API** adds the guide's message to the request and marks it `COMPLETED`.
6. **The frontend** queries `GET /api/v1/requests/{id}` to show the result.

**Reliability features:**

* Messages and queues are persistent. Workers use `prefetch_count=1` and acknowledge the message once the result has been published.
* **Dead-lettering.** Message that cannot be processed by the worker ends up in `pipeline.dead_letter`. The API then responds to the request with an error message and does not make the player wait forever.
* **Idempotency.** The client can provide its own `request_id`. Retrying a request with the same `request_id` returns the existing request instead of applying the command again (Redis `SET NX`). Worker results are silently ignored if they duplicate or are sent too late.
* **Validated guidance.** Small models sometimes come up with things of their own. Every response from the LLM is being validated before it is sent to the player. It is rejected if it refers to an item or a room which is not present in the validation data, describes something that didn't happen (like "you moved" when moving has failed, "you found" in response to `LOOK`, "entered the archive" if the player is in the exit chamber) or celebrates victory in advance of winning the game. A rejected response is replaced by the fallback described below.
* **LLM fallback.** If Ollama is running slowly, is unavailable or has not yet downloaded its model, the worker provides a deterministic response based on the game engine's result and hint. The game is always playable.
* **Response cache.** Identical validated situations (such as requesting the hint twice in the same situation) produce identical narratives avoiding heavy CPU generation.
* **No stuck requests in the API as well.** In case the API could not process the result message, the request is responded to with an error, just as in dead-lettered cases.
* All services automatically reconnect to RabbitMQ and run with `restart: unless-stopped`.

---

## 5. API reference

All `/api/v1` endpoints require `Authorization: Bearer <Firebase ID token>`. The interactive documentation can be accessed via **http://localhost:8000/docs**.

| Method | Path | Description |
|---|---|---|
| GET | `/health` | `{"status":"healthy","database":"sqlite","authentication":"firebase"}`, or 503 if Redis, SQLite or RabbitMQ is down |
| GET | `/metrics/` | Prometheus metrics |
| GET | `/api/v1/authentication/me` | The authenticated user (`uid`, `email`, ...) |
| POST | `/api/v1/games` | Create a game (201) |
| GET | `/api/v1/games/{game_id}` | Get one of your games (404 for others' games) |
| POST | `/api/v1/games/{game_id}/actions` | `{"text": "...", "request_id": "<optional uuid>"}` → 202 `PENDING` |
| GET | `/api/v1/requests/{request_id}` | `PENDING` → `WAITING_FOR_NARRATIVE` → `COMPLETED` |
| GET / POST | `/api/v1/costs` | List (sorted by name) / create (409 on duplicate name) |
| PUT / DELETE | `/api/v1/costs/{id}` | Partial update / delete |
| POST | `/api/v1/costs/calculate` | Cost for a duration (see below) |
| GET / POST | `/api/v1/carbon` | List / create carbon profiles |
| PUT / DELETE | `/api/v1/carbon/{id}` | Partial update / delete |
| POST | `/api/v1/carbon/sci` | Software Carbon Intensity (see below) |
| GET | `/api/v1/carbon/sci/measured?window_minutes=60` | SCI per command from live Prometheus telemetry (see below) |

**Validation.** Commands should not be blank and have 1 to 250 characters. Costs and energy values should be non-negative, while functional units should be positive. Invalid requests generate 401, 404, 409, 422, 429 or 503 error codes with JSON `detail` error message. The 404 error specifies what is not available, e.g., `Game not found`, `Request not found`, `Cost record not found` or `Carbon profile not found`.

### Examples with curl

The following commands involve an actual Firebase account. Substitute the email and password with your own that you created within the game. The responses below are examples (ids shortened); ids and the guide's wording differ on every run.

**1. Obtain a Firebase ID token.** The frontend does this in the browser. In a terminal, use the Firebase REST API with `FIREBASE_WEB_API_KEY` from `.env`:

```bash
source .env
TOKEN=$(curl -s "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=$FIREBASE_WEB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"email": "player@example.com", "password": "secret123", "returnSecureToken": true}' \
  | python3 -c 'import sys, json; print(json.load(sys.stdin)["idToken"])')
```

**2. Check health** (no token needed):

```bash
curl -s http://localhost:8000/health
```
```json
{"status": "healthy", "database": "sqlite", "authentication": "firebase"}
```

**3. Create a game:**

```bash
GAME=$(curl -s -X POST http://localhost:8000/api/v1/games \
  -H "Authorization: Bearer $TOKEN" \
  | python3 -c 'import sys, json; print(json.load(sys.stdin)["game_id"])')
```
```json
{
  "game_id": "f0aad681-...", "owner": "C6yynZAF...", "location": "reception",
  "inventory": [], "turn": 0, "status": "IN_PROGRESS", "unlocked": [],
  "room_items": {"reception": ["access_card"], "archive": ["fragment_1"],
                 "laboratory": ["fragment_2", "fragment_3"], "exit": []},
  "room": {"id": "reception", "name": "Reception",
           "description": "A moonlit console faces a sealed northern door.",
           "exits": ["north"], "items": ["access_card"]}
}
```

**4. Send a command** (returns `202` straight away):

```bash
REQ=$(curl -s -X POST http://localhost:8000/api/v1/games/$GAME/actions \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text": "take the access card"}' \
  | python3 -c 'import sys, json; print(json.load(sys.stdin)["request_id"])')
```
```json
{"request_id": "ce9f9174-...", "game_id": "f0aad681-...", "text": "take the access card", "status": "PENDING"}
```

**5. Poll the request** until `status` is `COMPLETED` (typically a couple of seconds):

```bash
curl -s http://localhost:8000/api/v1/requests/$REQ -H "Authorization: Bearer $TOKEN"
```
```json
{
  "request_id": "ce9f9174-...", "game_id": "f0aad681-...",
  "text": "take the access card", "status": "COMPLETED",
  "semantic_result": {"action": "TAKE_ITEM", "confidence": 1.0, "entities": {"item": "access_card"}},
  "game_result": {"success": true, "message": "You collected access card."},
  "game_state": {"location": "reception", "inventory": ["access_card"], "turn": 1,
                 "status": "IN_PROGRESS", "unlocked": [], "room": {"id": "reception", "...": "..."}},
  "ai_response": {"message": "You collected the access card. Try using it now."}
}
```

**6. Calculate costs** for 10 hours with three API instances:

```bash
curl -s -X POST http://localhost:8000/api/v1/costs/calculate \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"services": ["api", "ollama"], "hours": 10, "instances": {"api": 3}}'
```
```json
{
  "currency": "GBP", "hours": 10.0,
  "services": [
    {"service_name": "api", "cost_per_hour": 0.03, "instances": 3, "hours": 10.0, "subtotal": 0.9},
    {"service_name": "ollama", "cost_per_hour": 0.12, "instances": 1, "hours": 10.0, "subtotal": 1.2}
  ],
  "total": 2.1
}
```

**7. Calculate the SCI** for the API:

```bash
curl -s -X POST http://localhost:8000/api/v1/carbon/sci \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"services": ["api"]}'
```
```json
{
  "formula": "SCI = ((E * I) + M) / R",
  "services": [{"service_name": "api", "energy_kwh": 0.02, "carbon_intensity_gco2e_per_kwh": 180.0,
                "operational_emissions_gco2e": 3.6, "embodied_emissions_gco2e": 0.45,
                "functional_units": 1000.0, "functional_unit_name": "request",
                "total_emissions_gco2e": 4.05, "sci": 0.00405, "sci_gco2e_per_unit": 0.00405}],
  "total_emissions_gco2e": 4.05, "sci": 0.00405, "sci_gco2e_per_unit": 0.00405, "...": "..."
}
```

**8. Without a token**, every `/api/v1` endpoint refuses the request:

```bash
curl -s -X POST http://localhost:8000/api/v1/games
```
```json
{"detail": "Expected 'Authorization: Bearer <Firebase ID token>'"}
```

---

## 6. Costs and Software Carbon Intensity

### `POST /api/v1/costs/calculate`

```json
{"services": ["api", "ollama"], "hours": 10, "instances": {"api": 3}}
```

`subtotal = cost_per_hour * instances * hours` for each service, where `total` equals the sum. In case `services` is not provided, all services with `enabled_by_default == true` will be chosen. By default, the number of instances is 1. The endpoint rejects unknown services (404), instance counts for services that were not selected, instance counts below 1, and mixed currencies (422).

### `POST /api/v1/carbon/sci`

Utilizes the Green Software Foundation equation:

```
SCI = ((E × I) + M) / R
```

| Symbol | Column | Meaning |
|---|---|---|
| E | `energy_kwh` | Energy used by the service |
| I | `carbon_intensity_gco2e_per_kwh` | Grid carbon intensity |
| M | `embodied_emissions_gco2e` | Share of hardware manufacturing emissions |
| R | `functional_unit` | Number of functional units (for example requests) |

The result provides for each service as well as for the entire system the following information: energy, operation emissions `E × I`, embodied emissions `M`, total emissions, and SCI per functional unit, gCO2e. `services` specifies which profile to use (all by default). `functional_units` replaces each stored R, so the whole system is expressed per the same unit.

Example: for `api` alone, ((0.020 × 180) + 0.45) / 1000 = **0.00405 gCO2e per request**.

### `GET /api/v1/carbon/sci/measured?window_minutes=60`

The endpoint above uses estimated values stored in SQLite. This endpoint measures what the system actually used within the last `window_minutes` (between 1 and 10080), using the same formula, where:

| Symbol | How it is measured |
|---|---|
| E | CPU seconds each service used (`process_cpu_seconds_total` from Prometheus) × `CPU_WATTS_PER_CORE`. Ollama exports no process metrics, so its CPU time is estimated as LLM generation time × `OLLAMA_CPU_CORES` |
| I | `carbon_intensity_gco2e_per_kwh` from the service's carbon profile in SQLite (services without a profile are skipped) |
| M | SCI specification: `M = TE × (TiR / EL) × (RR / ToR)`. TE = `HARDWARE_EMBODIED_KGCO2E`, EL = `HARDWARE_LIFESPAN_YEARS`, and the resource share RR / ToR is the CPU time the service used over the CPU time the 4-core host had in the window |
| R | Player commands completed in the window (`api_pipeline_seconds_count`) |

This output lists CPU seconds, energy usage and emissions, total for each service, `sci_gco2e_per_unit` (grams CO2 equivalent per command, or `null` if no command was completed within the time period), and assumptions made. If Prometheus is unavailable, it will return 503. The *CPU used by service* panel on the Grafana dashboard takes the same input in real-time.

---

## 7. AI models and resource budget

| Role | Model | Size | Why |
|---|---|---|---|
| Command classification | `sentence-transformers/all-MiniLM-L6-v2` | ~90 MB | Provided. Baked into the image at build time, so it runs offline and starts instantly |
| Guide (chat) | `qwen2.5:1.5b` (Q4_K_M) | ~1 GB | Strong instruction following for its size and fast enough on 4 CPU cores to answer inside the frontend's 30 s polling window |
| RAG embeddings | `nomic-embed-text` | ~270 MB | Small, high-quality embedding model served by the same Ollama instance |

**Why not a larger model?** The 7B model will require at least 5 GB of memory and takes a few tokens per second when using 4 cores. The responses will take more than the 30 seconds allowed by the frontend. The guide's task is narrow: explain the validated result and suggest one next step. A grounded 1.5B model does that well, and the response cache and fallback cover slow cases.

**Retrieval-augmented generation.** The contents of `descriptions/knowledge/*.md` are mounted read-only into the LLM worker. It is broken down into one chunk per section and embedded once during startup. Two nearest chunks are added to every prompt, along with the validated facts stated as short second person sentences (smaller models perform better with such format than JSON). System prompt from the recommendation is provided, followed by one example (few-shot). Temperature is 0.1. Replies should be not longer than 45 words.

**Performance.** Using `qwen2.5:1.5b` with the laptop's CPU, each command takes a few seconds, within the 30-second timeout limit of the frontend. The entire suite of system tests (31 tests, which include two full games) is executed in about 12 seconds. To see memory use per service while playing, run `docker stats`.

**First start.** The LLM worker downloads both Ollama models into the `ollama-models` volume (approximately 1.3 GB, one-time only). Until they are ready, the game still works, using deterministic fallback responses.

**Memory limits** (compose `deploy.resources.limits`): ollama 6GB, semantic-worker 1.5GB, rabbitmq 768MB, frontend 128MB, redis-exporter 64MB, api 512MB, llm-worker 512MB, redis 512MB, prometheus 512MB, and grafana 512MB. In total, it sums up to around 11 GB, which is under 16GB budget. It is an upper limit and actual usage is lower.

---

## 8. Monitoring

* **Prometheus** (http://localhost:9090) scrapes the API (`/metrics/`), both
  workers (port 8001), RabbitMQ's built-in exporter (per-queue metrics) and
  `redis-exporter` (port 9121, Redis health, memory, keys and clients).
  RabbitMQ's built-in Prometheus plugin is used instead of a separate
  `rabbitmq-exporter` container, as the RabbitMQ team recommends.
  The config is in `monitoring/prometheus.yml`.
* **Grafana** (http://localhost:3000, user and password from `.env`) is
  provisioned automatically with the Prometheus data source and the
  **AI Archive** dashboard (`monitoring/grafana/dashboards/ai-archive.json`):
  * service up/down, games created and won, LLM readiness, pipeline failures
  * API request rate and 4xx/5xx error rate by route
  * end-to-end command latency (p50/p95) and requests in each pipeline stage
  * RabbitMQ queue depth per queue
  * semantic inference latency, actions by type
  * LLM generation latency, responses by source (`llm` / `cache` / `fallback`)
  * memory use per process
  * **active alerts** and CPU used by service (the measured SCI input)
  * Redis up/down, memory used, keys and connected clients
* **Alert rules** (`monitoring/alert_rules.yml`) are loaded by Prometheus and
  listed at http://localhost:9090/alerts:

  | Alert | Fires when |
  |---|---|
  | `ServiceDown` | A scraped service is down for 1 minute |
  | `RedisDown` | Redis stops answering the exporter for 1 minute |
  | `PipelineFailures` | Any command completed with an error in the last 5 minutes |
  | `SlowCommands` | p95 command latency is above 20 s for 5 minutes (the frontend waits 30 s) |
  | `HighApiErrorRate` | More than 5% of API requests return 5xx for 5 minutes |
  | `QueueBacklog` | A RabbitMQ queue has more than 20 waiting messages for 2 minutes |
  | `LLMNotReady` | The guide model is still not loaded after 15 minutes |

---

## 9. Testing

### Unit tests run inside `docker compose build`

Each Python service has a `test` stage in its Dockerfile, and the runtime image
depends on it. Following the lab convention, each service folder has a
`test.bash` that runs its unit tests, and each test file is named `test` plus
the module it tests (`testMain.py` for `main.py`, `testWorker.py` for
`worker.py`). **If any unit test fails, or line coverage drops below 100%, the
build fails**, so a broken or untested service can never be deployed. The build
output prints the coverage report for each service.

| Service | File | What it covers |
|---|---|---|
| api (145 tests, **100%**) | `api/testMain.py`, `api/testMessaging.py`, `api/testDatabase.py`, `api/testGame.py`, `api/testCommands.py`, `api/testTelemetry.py` | Every endpoint, the database CRUD functions, every game rule and hint, ownership, idempotency, rate limit, pipeline handlers, dead-letter and consumer-error handling, TAKE/USE verb correction, entity completion for everyday phrasing, two full playthroughs, cost, SCI and measured-SCI maths, Prometheus queries, Firebase start-up and verification, RabbitMQ health ping, publisher retry and consumer reconnection. Redis is replaced by fakeredis |
| semantic-worker (19 tests, **100%**) | `semantic_worker/testWorker.py` | `predict` and `entities` with the real model (including the examples from the brief), the callback, queue declaration, RabbitMQ reconnection |
| llm-worker (37 tests, **100%**) | `llm_worker/testWorker.py` | Chunking, retrieval, prompt grounding, rejecting invented state (including naming the wrong room after a move), word limit, cache, fallback, model pulling and warm-up, callback, RabbitMQ reconnection |

The only line excluded from coverage is each worker's `if __name__ == "__main__":`
entry point, which just calls the tested `main()` function.

### System tests run against the live stack

The `tests` service keeps the `test` profile from the provided template, so
`docker compose up` starts only the application. With the stack running, run
the system tests from a second terminal:

```bash
docker compose build
docker compose up
```

Then, in a second terminal:

```bash
docker compose run --rm tests
```

`tests/test_system.py` (31 tests) uses the real HTTP API, exactly like the
frontend. It covers health, authentication failures, metrics, the frontend proxy,
game creation, both AI services end to end, **two complete natural-language
playthroughs to `WON`** (one with everyday phrasing such as "unlock the door"
and "take fragment two"), rule enforcement, hints, idempotency, validation, cost
and carbon CRUD and calculations, and the measured SCI from Prometheus.

Authenticated tests create a temporary Firebase user through the Firebase REST
API, using `FIREBASE_WEB_API_KEY` from `.env`, and delete it afterwards. If the
key is empty those tests are skipped with a clear message.

### Continuous integration

`.github/workflows/ci.yml` runs on every push and pull request. It runs
`docker compose build`, which includes all unit tests and the coverage gate. The
system tests need a real Firebase project, so they are run locally.

---

## 10. Security

* **Authentication.** Every `/api/v1` endpoint verifies the Firebase ID token with
  the Firebase Admin SDK. A missing, malformed, expired or forged token returns 401.
* **Authorisation.** Games and requests are only visible to their owner. Other
  users get 404, so game ids cannot be probed.
* **Secrets.** `firebase_credentials.json` is mounted as a Docker **secret**
  (`/run/secrets/firebase_credentials`). It is never copied into an image or
  passed as an environment variable.
* **Network exposure.** Only the frontend, the API, Prometheus and Grafana publish
  ports. Redis, RabbitMQ and Ollama are reachable only on the internal compose
  network.
* **Least privilege.** The Python services (api, semantic-worker, llm-worker and
  tests) run as an unprivileged user (uid 10001); the API starts as root only to
  prepare its data folder, then drops privileges. The SQLite file
  `data/cloud_ai.db` is left readable and writable from the host, so it can be
  inspected, backed up or seeded outside the container.
  The knowledge base and configs are mounted read-only.
* **Abuse protection.** Commands are rate-limited to `ACTIONS_PER_MINUTE` per user
  (429). Input length is validated. The CPU-bound AI services process one message
  at a time.
* **Grafana** has sign-up and anonymous access disabled.
* **Responses** carry `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`.

---

## 11. Configuration (.env)

| Variable | Value | Notes |
|---|---|---|
| `RABBITMQ_URL`, `REDIS_URL`, `OLLAMA_URL` | provided | Unchanged |
| `OLLAMA_CHAT_MODEL` | `qwen2.5:1.5b` | Any Ollama chat model can be used |
| `OLLAMA_EMBED_MODEL` | `nomic-embed-text` | Used for RAG |
| `SEMANTIC_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Must match the model baked into the image |
| `SEMANTIC_CONFIDENCE_THRESHOLD` | `0.35` | Below this the action is `UNKNOWN` |
| `DATABASE_PATH` | `/data/cloud_ai.db` | Bind-mounted from `./data/cloud_ai.db` on the host |
| `ACTIONS_PER_MINUTE` | `30` | Per-user rate limit |
| `LLM_TIMEOUT_SECONDS` | `20` | After this the guide uses the fallback reply |
| `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` | set in `.env` | Choose your own password |
| `FIREBASE_WEB_API_KEY` | the project's web `apiKey` | Lets the system tests sign in a temporary test user. If empty, the authenticated tests are skipped |
| `PROMETHEUS_URL` | `http://prometheus:9090` | Used by the measured SCI endpoint |
| `CPU_WATTS_PER_CORE` | `12` | Power of one busy core (measured SCI) |
| `HOST_CPU_CORES` | `4` | Cores of the target machine (measured SCI) |
| `HARDWARE_EMBODIED_KGCO2E` / `HARDWARE_LIFESPAN_YEARS` | `1200` / `4` | Embodied emissions of the host and its life (measured SCI) |
| `OLLAMA_CPU_CORES` | `4` | Cores Ollama uses while generating (measured SCI) |

---

## 12. Project structure

```
.
├── docker-compose.yaml          – all services, volumes, secret, limits
├── .env.example                 – configuration template (copy to .env)
├── firebase_credentials.json    – you provide this; ignored by Git (Docker secret)
├── api/
│   ├── main.py                  – FastAPI app, endpoints, pipeline handlers
│   ├── messaging.py             – RabbitMQ queues, publisher, consumer
│   ├── state.py                 – Redis state store and rate limiter
│   ├── database.py              – SQLite schema, default data and CRUD functions
│   ├── firebase_authentication.py
│   ├── commands.py              – completes entities from text and game state
│   ├── telemetry.py             – Prometheus queries for the measured SCI
│   ├── models.py                – Pydantic request models
│   ├── game.py                  – provided game engine (unchanged)
│   ├── testMain.py, testMessaging.py, testDatabase.py, testGame.py,
│   │   testCommands.py, testTelemetry.py
│   ├── test.bash                – runs the unit tests with the coverage gate
│   └── Dockerfile               – base → test → runtime
├── semantic_worker/             – worker.py, testWorker.py, test.bash, Dockerfile
├── llm_worker/                  – worker.py (RAG + Ollama), testWorker.py, test.bash, Dockerfile
├── frontend/                    – provided client (only firebase-config.js edited)
├── descriptions/knowledge/      – RAG knowledge base
├── database/                    – provided empty folder (unchanged)
├── data/                        – created on first start; holds cloud_ai.db (SQLite)
├── monitoring/
│   ├── prometheus.yml
│   ├── alert_rules.yml          – Prometheus alert rules
│   ├── rabbitmq/                – RabbitMQ metrics setting
│   └── grafana/                 – provisioning + dashboard JSON
├── tests/                       – system tests (profile "test")
└── .github/workflows/ci.yml     – CI: build + unit tests
```

---

## 13. Troubleshooting

| Symptom | Fix |
|---|---|
| Login fails in the browser | Check `frontend/firebase-config.js` and that Email/Password sign-in is enabled |
| `/health` says `firebase-not-configured` | Replace `firebase_credentials.json` with your service-account key |
| Guide replies look generic at first | The LLM is still downloading on first start. Check with `docker compose logs -f llm-worker` and wait for `LLM ready` |
| "Pipeline timeout" in the client | Check `docker compose ps`. All services should be running |
| Start again from a clean state | `docker compose down -v && rm -rf data` (also deletes downloaded models) |
