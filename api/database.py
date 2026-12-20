import os
import sqlite3
from contextlib import contextmanager

DB = os.getenv("DATABASE_PATH", "/data/cloud_ai.db")


@contextmanager
def connection():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        yield con
        con.commit()
    finally:
        con.close()


def initialise_database():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)

    with connection() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS microservice_costs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_name TEXT UNIQUE NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            cost_per_hour REAL NOT NULL CHECK(cost_per_hour>=0),
            currency TEXT NOT NULL DEFAULT 'GBP',
            enabled_by_default INTEGER NOT NULL DEFAULT 1 CHECK(enabled_by_default IN(0,1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS carbon_profiles(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_name TEXT UNIQUE NOT NULL,
            energy_kwh REAL NOT NULL CHECK(energy_kwh>=0),
            carbon_intensity_gco2e_per_kwh REAL NOT NULL CHECK(carbon_intensity_gco2e_per_kwh>=0),
            embodied_emissions_gco2e REAL NOT NULL CHECK(embodied_emissions_gco2e>=0),
            functional_unit REAL NOT NULL CHECK(functional_unit>0),
            functional_unit_name TEXT NOT NULL DEFAULT 'request',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """)

        costs = [
            ('api', 'FastAPI gateway and game engine', 0.030),
            ('semantic-worker', 'Semantic action service', 0.045),
            ('llm-worker', 'Ollama guide worker', 0.060),
            ('ollama', 'CPU model server', 0.120),
            ('rabbitmq', 'Message broker', 0.025),
            ('firebase', 'Authentication', 0.001),
            ('redis', 'State and request cache', 0.020),
            ('frontend', 'Nginx frontend', 0.010),
            ('prometheus', 'Metrics collector', 0.015),
            ('grafana', 'Dashboard', 0.015),
        ]

        c.executemany(
            """
            INSERT OR IGNORE INTO microservice_costs(
                service_name,
                description,
                cost_per_hour
            ) VALUES(?,?,?)
            """,
            costs
        )

        carbon = [
            ('api', 0.020, 180.0, 0.45, 1000, 'request'),
            ('semantic-worker', 0.035, 180.0, 0.70, 1000, 'request'),
            ('llm-worker', 0.055, 180.0, 1.10, 1000, 'request'),
            ('ollama', 0.120, 180.0, 2.40, 1000, 'request'),
            ('rabbitmq', 0.018, 180.0, 0.35, 1000, 'request'),
            ('redis', 0.018, 180.0, 0.35, 1000, 'request'),
            ('firebase', 0.012, 180.0, 0.20, 1000, 'request'),
            ('frontend', 0.008, 180.0, 0.15, 1000, 'request'),
        ]

        c.executemany(
            """
            INSERT OR IGNORE INTO carbon_profiles(
                service_name,
                energy_kwh,
                carbon_intensity_gco2e_per_kwh,
                embodied_emissions_gco2e,
                functional_unit,
                functional_unit_name
            ) VALUES(?,?,?,?,?,?)
            """,
            carbon
        )


TABLES = ("microservice_costs", "carbon_profiles")


def _table(name):
    if name not in TABLES:
        raise ValueError(f"Unknown table: {name}")
    return name


def list_records(table):
    """Return every record in a table ordered by service name."""
    with connection() as c:
        return c.execute(
            f"SELECT * FROM {_table(table)} ORDER BY service_name"
        ).fetchall()


def get_record(table, record_id):
    """Return one record by id, or None when it does not exist."""
    with connection() as c:
        return c.execute(
            f"SELECT * FROM {_table(table)} WHERE id=?",
            (record_id,)
        ).fetchone()


def insert_record(table, values):
    """Insert a record and return its id.

    Raises sqlite3.IntegrityError when the service name already exists.
    """
    columns = ",".join(values)
    marks = ",".join("?" for _ in values)

    with connection() as c:
        cur = c.execute(
            f"INSERT INTO {_table(table)}({columns}) VALUES({marks})",
            tuple(values.values())
        )
        return cur.lastrowid


def update_record(table, record_id, values):
    """Update the given columns and refresh updated_at.

    Returns False when no record has that id.
    """
    sets = "".join(f"{k}=?, " for k in values)

    with connection() as c:
        cur = c.execute(
            f"UPDATE {_table(table)} SET {sets}updated_at=CURRENT_TIMESTAMP "
            "WHERE id=?",
            (*values.values(), record_id)
        )
        return cur.rowcount > 0


def delete_record(table, record_id):
    """Delete a record. Returns False when no record has that id."""
    with connection() as c:
        cur = c.execute(
            f"DELETE FROM {_table(table)} WHERE id=?",
            (record_id,)
        )
        return cur.rowcount > 0


def records_for_services(table, services=None, enabled_only=False):
    """Return the records for the named services, ordered by service name.

    When services is None every record is returned, or only the records with
    enabled_by_default set when enabled_only is True.
    """
    with connection() as c:
        if services is None:
            where = "WHERE enabled_by_default=1" if enabled_only else ""
            return c.execute(
                f"SELECT * FROM {_table(table)} {where} ORDER BY service_name"
            ).fetchall()

        marks = ",".join("?" for _ in services) or "NULL"
        return c.execute(
            f"SELECT * FROM {_table(table)} WHERE service_name IN ({marks}) "
            "ORDER BY service_name",
            list(services)
        ).fetchall()
