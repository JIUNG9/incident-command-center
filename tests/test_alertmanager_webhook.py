"""Alertmanager intake: auth, firing-only, and one live incident per fingerprint."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from vigil.war import alert_bridge
from vigil.war.alert_bridge import IncidentSource, create_incident_once

TOKEN = "s3cret-token"


class _FakeCursor:
    def __init__(self, db: _FakeDB) -> None:
        self.db = db
        self.rowcount = -1
        self._row: tuple | None = None

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple = ()) -> None:
        if sql.lstrip().startswith("INSERT INTO incidents"):
            # Mirrors the partial unique index: a live row with the same fingerprint refuses it.
            incident_id, state, fingerprint = params[0], params[2], params[10]
            live = any(
                r["fp"] == fingerprint and r["state"] in ("triage", "open", "active")
                for r in self.db.rows.values()
            )
            if fingerprint is not None and live:
                self.rowcount = 0
                return
            self.db.rows[incident_id] = {"fp": fingerprint, "state": state}
            self.rowcount = 1
        elif sql.lstrip().startswith("SELECT id FROM incidents"):
            fingerprint = params[0]
            ids = [
                i
                for i, r in self.db.rows.items()
                if r["fp"] == fingerprint and r["state"] in ("triage", "open", "active")
            ]
            self._row = (ids[0],) if ids else None

    def fetchone(self) -> tuple | None:
        return self._row


class _FakeDB:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def __enter__(self) -> _FakeDB:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        return None


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> _FakeDB:
    fake = _FakeDB()
    mod = types.ModuleType("psycopg")
    mod.connect = lambda dsn: fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg", mod)
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://test")
    monkeypatch.setenv("ALERTMANAGER_WEBHOOK_TOKEN", TOKEN)
    preloaded: list[str] = []
    preload = types.ModuleType("vigil.war.preload")
    preload.preload_panels = lambda inc: preloaded.append(inc.id)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "vigil.war.preload", preload)
    fake.preloaded = preloaded  # type: ignore[attr-defined]
    return fake


@pytest.fixture
def client(db: _FakeDB):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from vigil.war import api

    return TestClient(api.app)


def _alert(fp: str = "fp1", status: str = "firing", **labels: str) -> dict:
    return {
        "status": status,
        "fingerprint": fp,
        "labels": {
            "alertname": "HighErrorRate",
            "severity": "critical",
            "service": "checkout",
            **labels,
        },
        "annotations": {"summary": "5xx above 5%", "description": "checkout 5xx at 8% for 10m"},
    }


def _post(client, alerts: list[dict], token: str | None = TOKEN):
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return client.post(
        "/alertmanager/webhook", json={"version": "4", "alerts": alerts}, headers=headers
    )


def test_firing_alert_opens_one_incident(client, db: _FakeDB) -> None:
    r = _post(client, [_alert()])
    assert r.status_code == 200
    body = r.json()
    assert len(body["created"]) == 1 and body["duplicates"] == [] and body["ignored"] == 0
    row = db.rows[body["created"][0]]
    assert row == {"fp": "fp1", "state": "open"}
    assert db.preloaded == body["created"]  # type: ignore[attr-defined]


def test_same_fingerprint_twice_is_one_incident(client, db: _FakeDB) -> None:
    first = _post(client, [_alert()]).json()
    second = _post(client, [_alert()]).json()
    assert second["created"] == []
    assert second["duplicates"] == first["created"]  # points at the incident already open
    assert len(db.rows) == 1
    assert len(db.preloaded) == 1  # type: ignore[attr-defined]


def test_resolved_incident_frees_the_fingerprint(client, db: _FakeDB) -> None:
    first = _post(client, [_alert()]).json()["created"][0]
    db.rows[first]["state"] = "resolved"
    again = _post(client, [_alert()]).json()
    assert len(again["created"]) == 1 and again["created"] != [first]


def test_resolved_alert_and_missing_fingerprint_are_ignored(client, db: _FakeDB) -> None:
    body = _post(client, [_alert(status="resolved"), _alert(fp="")]).json()
    assert body == {"created": [], "duplicates": [], "ignored": 2}
    assert db.rows == {}


def test_two_alerts_in_one_group(client, db: _FakeDB) -> None:
    body = _post(client, [_alert("a"), _alert("b")]).json()
    assert len(body["created"]) == 2
    assert {r["fp"] for r in db.rows.values()} == {"a", "b"}


@pytest.mark.parametrize("token", [None, "wrong", ""])
def test_bad_or_missing_token_is_401(client, db: _FakeDB, token: str | None) -> None:
    assert _post(client, [_alert()], token=token).status_code == 401
    assert db.rows == {}


def test_unconfigured_intake_is_503(client, db: _FakeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALERTMANAGER_WEBHOOK_TOKEN")
    assert _post(client, [_alert()], token="anything").status_code == 503
    assert db.rows == {}


def test_alert_labels_become_incident_fields(monkeypatch: pytest.MonkeyPatch, client) -> None:
    seen: list[dict] = []

    def fake(**kw: Any):
        seen.append(kw)
        return alert_bridge.Incident(id="x1"), True

    monkeypatch.setattr(alert_bridge, "create_incident_once", fake)
    _post(client, [_alert(severity="warning"), _alert("p", severity="bogus", service="")])
    assert seen[0]["severity"] == "medium"
    assert seen[0]["title"] == "HighErrorRate: 5xx above 5%"
    assert seen[0]["affected_service"] == "checkout"
    assert seen[0]["source"] is IncidentSource.AUTO
    assert seen[0]["declared_by"] == "alertmanager"
    assert seen[1]["severity"] == "medium"  # unknown label falls back
    assert seen[1]["affected_service"] is None


def test_create_incident_without_fingerprint_never_conflicts(db: _FakeDB) -> None:
    _, a = create_incident_once(source=IncidentSource.ENG_MANUAL, title="t", skip_triage=True)
    _, b = create_incident_once(source=IncidentSource.ENG_MANUAL, title="t", skip_triage=True)
    assert a and b and len(db.rows) == 2


def test_slack_post_only_for_new_incidents(
    client, db: _FakeDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vigil.war import slack_notify

    posts: list[dict] = []
    monkeypatch.setattr(slack_notify, "notify_new_incident", lambda **kw: posts.append(kw) or True)
    alert = _alert()
    alert["annotations"]["runbook_url"] = "https://runbooks.example.com/high-error-rate"
    first = _post(client, [alert]).json()
    _post(client, [alert])  # same fingerprint: duplicate, no second post
    assert len(posts) == 1
    assert posts[0]["incident_id"] == first["created"][0]
    assert posts[0]["runbook_url"] == "https://runbooks.example.com/high-error-rate"
    assert posts[0]["affected_service"] == "checkout"


def test_slack_failure_does_not_fail_the_intake(
    client, db: _FakeDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SLACK_INCIDENT_WEBHOOK_URL", "https://hooks.slack.example/services/x")

    def boom(*_: Any, **__: Any) -> None:
        raise OSError("down")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    r = _post(client, [_alert()])
    assert r.status_code == 200 and len(r.json()["created"]) == 1
