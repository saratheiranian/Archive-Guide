"""Measured Software Carbon Intensity from live Prometheus telemetry.

The stored carbon profiles in SQLite hold estimated values. This module
measures what the system actually used over a time window instead:

* E (energy) comes from the CPU seconds each service really consumed
  (process_cpu_seconds_total). Ollama does not export process metrics, so its
  CPU time is estimated as LLM generation time x the cores Ollama uses.
* I (grid carbon intensity) is read from each service's carbon profile.
* M (embodied emissions) follows the SCI specification,
  M = TE x (TiR / EL) x (RR / ToR), where the resource share RR / ToR is the
  CPU time the service used over the CPU time the host had available.
* R (functional units) is the number of player commands completed.
"""
import json
import os
import urllib.parse
import urllib.request


PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")

CPU_WATTS_PER_CORE = float(os.getenv("CPU_WATTS_PER_CORE", "12"))
HOST_CPU_CORES = float(os.getenv("HOST_CPU_CORES", "4"))
HARDWARE_EMBODIED_KGCO2E = float(os.getenv("HARDWARE_EMBODIED_KGCO2E", "1200"))
HARDWARE_LIFESPAN_YEARS = float(os.getenv("HARDWARE_LIFESPAN_YEARS", "4"))
OLLAMA_CPU_CORES = float(os.getenv("OLLAMA_CPU_CORES", "4"))

PYTHON_SERVICES = ("api", "semantic-worker", "llm-worker")
SECONDS_PER_YEAR = 365 * 24 * 3600


def query(promql: str) -> list:
    """Run an instant PromQL query and return its result vector."""
    url = (
        f"{PROMETHEUS_URL}/api/v1/query?"
        + urllib.parse.urlencode({"query": promql})
    )
    with urllib.request.urlopen(url, timeout=5) as r:
        body = json.load(r)

    if body.get("status") != "success":
        raise RuntimeError(body.get("error", "Prometheus query failed"))

    return body["data"]["result"]


def by_job(promql: str) -> dict:
    """Return {job: value} for a query grouped by job."""
    return {
        x["metric"].get("job", ""): float(x["value"][1])
        for x in query(promql)
    }


def total(promql: str) -> float:
    """Return the single value of a summed query (0 when there is no data)."""
    result = query(promql)
    return float(result[0]["value"][1]) if result else 0.0


def measure(window_minutes: int) -> dict:
    """CPU seconds per service and completed commands over the window."""
    w = f"{window_minutes}m"
    jobs = "|".join(PYTHON_SERVICES)

    cpu = by_job(
        f'sum by (job) (increase(process_cpu_seconds_total{{job=~"{jobs}"}}[{w}]))'
    )
    generation = total(
        f'sum(increase(llm_generation_seconds_sum{{job="llm-worker"}}[{w}]))'
    )
    commands = total(f"sum(increase(api_pipeline_seconds_count[{w}]))")

    cpu_seconds = {s: cpu.get(s, 0.0) for s in PYTHON_SERVICES}
    cpu_seconds["ollama"] = generation * OLLAMA_CPU_CORES

    return {"cpu_seconds": cpu_seconds, "commands": commands}


def energy_kwh(cpu_seconds: float) -> float:
    return cpu_seconds * CPU_WATTS_PER_CORE / 3_600_000


def embodied_gco2e(cpu_seconds: float) -> float:
    """M = TE x (TiR / EL) x (RR / ToR).

    With RR / ToR = cpu_seconds / (TiR x HOST_CPU_CORES) the window length
    TiR cancels out, leaving TE x cpu_seconds / (EL x HOST_CPU_CORES).
    """
    te = HARDWARE_EMBODIED_KGCO2E * 1000
    el = HARDWARE_LIFESPAN_YEARS * SECONDS_PER_YEAR
    return te * cpu_seconds / (el * HOST_CPU_CORES)


def assumptions() -> dict:
    return {
        "cpu_watts_per_core": CPU_WATTS_PER_CORE,
        "host_cpu_cores": HOST_CPU_CORES,
        "hardware_embodied_kgco2e": HARDWARE_EMBODIED_KGCO2E,
        "hardware_lifespan_years": HARDWARE_LIFESPAN_YEARS,
        "ollama_cpu_cores": OLLAMA_CPU_CORES
    }
