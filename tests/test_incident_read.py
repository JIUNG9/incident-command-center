"""GET /incident and GET /incident/<id>: every row carries column names and the old col_N keys."""

from __future__ import annotations

import sys
import types

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from vigil.war import api  # noqa: E402

# table -> (column names, one row)
_TABLES = {
    "incidents": (("id", "state", "title"), ("inc1", "open", "checkout 5xx")),
    "incident_preload": (("incident_id", "summary"), ("inc1", "payments-db is down")),
    "incident_events": (("event_type", "actor"), ("chat", "alice.dev")),
}


class _Cursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        names, row = _TABLES[sql.split("FROM ")[1].split()[0]]
        self.description = [types.SimpleNamespace(name=n) for n in names]
        self.rows = [row]

    def fetchall(self):
        return self.rows


class _Conn(_Cursor):
    def cursor(self):
        return _Cursor()


@pytest.fixture
def client(monkeypatch):
    psycopg = types.ModuleType("psycopg")
    psycopg.connect = lambda dsn: _Conn()
    psycopg.ProgrammingError = type("ProgrammingError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "psycopg", psycopg)
    monkeypatch.setattr(api, "POSTGRES_DSN", "postgresql://db01.prod.internal/war")
    return TestClient(api.app)


def test_list_rows_have_names_and_positions(client):
    assert client.get("/incident").json() == {
        "incidents": [
            {
                "col_0": "inc1", "col_1": "open", "col_2": "checkout 5xx",
                "id": "inc1", "state": "open", "title": "checkout 5xx",
            }
        ]
    }


def test_detail_rows_have_names_and_positions(client):
    body = client.get("/incident/inc1").json()
    assert body["incident"]["title"] == body["incident"]["col_2"] == "checkout 5xx"
    assert body["preload"] == {
        "col_0": "inc1", "col_1": "payments-db is down",
        "incident_id": "inc1", "summary": "payments-db is down",
    }
    assert body["events"] == [
        {"col_0": "chat", "col_1": "alice.dev", "event_type": "chat", "actor": "alice.dev"}
    ]


def test_list_casts_the_optional_state_filter(client, monkeypatch):
    # Postgres cannot type a bare `$1 IS NULL`, so the route answered 500 on a real database.
    seen: list[str] = []
    monkeypatch.setattr(api, "_query_dicts", lambda sql, params: seen.append(sql) or [])
    assert client.get("/incident").status_code == 200
    assert "%s::text IS NULL" in seen[0]
