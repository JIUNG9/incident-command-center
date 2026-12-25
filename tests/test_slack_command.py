"""`POST /slack/command` acts only on requests signed with the Slack signing secret."""

from __future__ import annotations

import hashlib
import hmac
import time
from urllib.parse import urlencode

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from vigil.war import alert_bridge, api  # noqa: E402

SECRET = "test-signing-secret"


@pytest.fixture
def created(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Record incident creations instead of performing them."""
    calls: list[dict] = []

    def fake_create(**kwargs):
        calls.append(kwargs)
        return type("Incident", (), {"id": "inc1"})()

    monkeypatch.setattr(alert_bridge, "create_incident", fake_create)
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    return calls


def _body(command: str = "/war") -> bytes:
    return urlencode(
        {"command": command, "text": "checkout is down & slow", "user_name": "alice.dev"}
    ).encode()


def _headers(body: bytes, secret: str = SECRET, age: int = 0) -> dict[str, str]:
    ts = str(int(time.time()) - age)
    digest = hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": ts,
        "X-Slack-Signature": f"v0={digest}",
    }


def _post(body: bytes, headers: dict):
    return TestClient(api.app).post("/slack/command", content=body, headers=headers)


def test_signed_command_is_run_with_the_decoded_form(created: list[dict]) -> None:
    body = _body()

    r = _post(body, _headers(body))

    assert r.status_code == 200
    assert "inc1" in r.json()["text"]
    assert [(c["title"], c["declared_by"]) for c in created] == [
        ("checkout is down & slow", "alice.dev")
    ]


@pytest.mark.parametrize(
    "tamper",
    [
        lambda h: {},
        lambda h: {k: v for k, v in h.items() if k != "X-Slack-Signature"},
        lambda h: {k: v for k, v in h.items() if k != "X-Slack-Request-Timestamp"},
        lambda h: {**h, "X-Slack-Signature": "v0=" + "0" * 64},
        lambda h: {**h, "X-Slack-Signature": "v0=é".encode("latin-1")},
        lambda h: {**h, "X-Slack-Request-Timestamp": "not-a-number"},
        lambda h: {**h, "X-Slack-Request-Timestamp": "9" * 400},
    ],
    ids=["no-headers", "no-signature", "no-timestamp", "wrong", "non-ascii", "text-ts", "huge-ts"],
)
def test_bad_or_missing_signature_is_refused(created: list[dict], tamper) -> None:
    body = _body()

    r = _post(body, tamper(_headers(body)))

    assert r.status_code == 401
    assert created == []


def test_wrong_secret_is_refused(created: list[dict]) -> None:
    body = _body()

    assert _post(body, _headers(body, secret="someone-else")).status_code == 401
    assert created == []


def test_signature_of_another_body_is_refused(created: list[dict]) -> None:
    assert _post(_body("/war"), _headers(_body("/war-list"))).status_code == 401
    assert created == []


@pytest.mark.parametrize("age", [600, -600], ids=["old", "future"])
def test_timestamp_outside_the_window_is_refused(created: list[dict], age: int) -> None:
    body = _body()

    assert _post(body, _headers(body, age=age)).status_code == 401
    assert created == []


@pytest.mark.parametrize("secret", ["", None], ids=["empty", "unset"])
def test_without_a_secret_the_route_is_off(
    created: list[dict], monkeypatch: pytest.MonkeyPatch, secret: str | None
) -> None:
    if secret is None:
        monkeypatch.delenv("SLACK_SIGNING_SECRET")
    else:
        monkeypatch.setenv("SLACK_SIGNING_SECRET", secret)
    body = _body()

    assert _post(body, _headers(body, secret="")).status_code == 503
    assert created == []
