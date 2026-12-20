"""Unit tests for the Prometheus telemetry used by the measured SCI."""
import io
import json
import urllib.parse

import pytest

import telemetry


def answer(result, status="success"):
    body = {"status": status, "data": {"result": result}}
    if status != "success":
        body = {"status": status, "error": "bad query"}
    return io.BytesIO(json.dumps(body).encode())


def test_query_calls_the_prometheus_http_api(monkeypatch):
    seen = {}

    def urlopen(url, timeout):
        seen["url"], seen["timeout"] = url, timeout
        return answer([{"metric": {}, "value": [0, "1"]}])

    monkeypatch.setattr(telemetry.urllib.request, "urlopen", urlopen)

    assert telemetry.query("up") == [{"metric": {}, "value": [0, "1"]}]
    assert seen["url"].startswith("http://prometheus:9090/api/v1/query?")
    assert urllib.parse.parse_qs(seen["url"].split("?")[1]) == {
        "query": ["up"]
    }
    assert seen["timeout"] == 5


def test_query_raises_on_prometheus_errors(monkeypatch):
    monkeypatch.setattr(
        telemetry.urllib.request, "urlopen",
        lambda url, timeout: answer([], status="error")
    )

    with pytest.raises(RuntimeError, match="bad query"):
        telemetry.query("not promql")


def test_measure_combines_cpu_generation_and_commands(monkeypatch):
    def query(promql):
        if "process_cpu_seconds_total" in promql:
            assert "[15m]" in promql
            return [
                {"metric": {"job": "api"}, "value": [0, "12.5"]},
                {"metric": {"job": "llm-worker"}, "value": [0, "3"]},
            ]
        if "llm_generation_seconds_sum" in promql:
            return [{"metric": {}, "value": [0, "10"]}]
        return []

    monkeypatch.setattr(telemetry, "query", query)

    assert telemetry.measure(15) == {
        "cpu_seconds": {
            "api": 12.5,
            "semantic-worker": 0.0,
            "llm-worker": 3.0,
            "ollama": 40.0,
        },
        "commands": 0.0,
    }


def test_energy_and_embodied_emissions():
    assert telemetry.energy_kwh(3600) == pytest.approx(0.012)

    life = 4 * 365 * 24 * 3600
    assert telemetry.embodied_gco2e(life * 4) == pytest.approx(1_200_000)


def test_assumptions_are_reported():
    assert telemetry.assumptions() == {
        "cpu_watts_per_core": 12.0,
        "host_cpu_cores": 4.0,
        "hardware_embodied_kgco2e": 1200.0,
        "hardware_lifespan_years": 4.0,
        "ollama_cpu_cores": 4.0,
    }
