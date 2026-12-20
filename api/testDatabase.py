import sqlite3

import pytest

import database


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB", str(tmp_path / "test.db"))
    database.initialise_database()


def test_initialise_seeds_default_rows_once():
    database.initialise_database()

    costs = database.list_records("microservice_costs")
    carbon = database.list_records("carbon_profiles")

    assert len(costs) == 10
    assert len(carbon) == 8
    assert [r["service_name"] for r in costs] == sorted(
        r["service_name"] for r in costs
    )


def test_insert_get_update_delete_round_trip():
    i = database.insert_record(
        "microservice_costs",
        {"service_name": "vector-database", "cost_per_hour": 0.075}
    )

    assert database.get_record("microservice_costs", i)["cost_per_hour"] == 0.075

    assert database.update_record(
        "microservice_costs", i, {"cost_per_hour": 0.085}
    )
    assert database.get_record("microservice_costs", i)["cost_per_hour"] == 0.085

    assert database.delete_record("microservice_costs", i)
    assert database.get_record("microservice_costs", i) is None


def test_missing_records_are_reported():
    assert database.get_record("carbon_profiles", 999) is None
    assert not database.update_record("carbon_profiles", 999, {"notes": "x"})
    assert not database.delete_record("carbon_profiles", 999)


def test_duplicate_service_name_raises():
    with pytest.raises(sqlite3.IntegrityError):
        database.insert_record(
            "microservice_costs",
            {"service_name": "api", "cost_per_hour": 1}
        )


def test_records_for_services():
    rows = database.records_for_services(
        "carbon_profiles", ["redis", "api", "unknown"]
    )
    assert [r["service_name"] for r in rows] == ["api", "redis"]

    database.update_record(
        "microservice_costs",
        database.records_for_services("microservice_costs", ["grafana"])[0]["id"],
        {"enabled_by_default": 0}
    )
    enabled = database.records_for_services(
        "microservice_costs", enabled_only=True
    )
    assert "grafana" not in {r["service_name"] for r in enabled}
    assert database.records_for_services("carbon_profiles", []) == []


def test_unknown_table_is_rejected():
    with pytest.raises(ValueError):
        database.list_records("users; DROP TABLE carbon_profiles")
