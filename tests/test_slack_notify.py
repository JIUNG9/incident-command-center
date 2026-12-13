"""Slack post for a new Alertmanager incident: message shape, off switch, failure handling."""

from __future__ import annotations

import json
import urllib.request
from typing import Any

import pytest

from vigil.war.slack_notify import build_message, notify_new_incident

URL = "https://hooks.slack.example/services/T000/B000/token"


def _kw(**over: Any) -> dict:
    base = {
        "incident_id": "ab12cd34",
        "title": "HighErrorRate: 5xx above 5%",
        "severity": "critical",
        "affected_service": "checkout",
        "runbook_url": "https://runbooks.example.com/high-error-rate",
    }
    return {**base, **over}


def _buttons(msg: dict) -> list[dict]:
    return [e for b in msg["blocks"] if b["type"] == "actions" for e in b["elements"]]


def test_runbook_button_carries_the_url() -> None:
    buttons = _buttons(build_message(**_kw()))
    assert len(buttons) == 1
    assert buttons[0]["text"]["text"] == "Runbook"
    assert buttons[0]["url"] == "https://runbooks.example.com/high-error-rate"


@pytest.mark.parametrize(
    "url", [None, "", "javascript:alert(1)", "runbooks.example.com/x", "https://"]
)
def test_no_button_without_a_usable_http_url(url: str | None) -> None:
    assert _buttons(build_message(**_kw(runbook_url=url))) == []


def test_message_names_incident_severity_and_service() -> None:
    text = build_message(**_kw())["blocks"][0]["text"]["text"]
    assert "ab12cd34" in text and "critical" in text and "`checkout`" in text
    assert "service" not in build_message(**_kw(affected_service=None))["blocks"][0]["text"]["text"]


def test_off_without_the_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_INCIDENT_WEBHOOK_URL", raising=False)
    called: list[Any] = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: called.append(a))
    assert notify_new_incident(**_kw()) is False
    assert called == []


def test_non_https_url_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_INCIDENT_WEBHOOK_URL", "http://hooks.slack.example/x")
    called: list[Any] = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: called.append(a))
    assert notify_new_incident(**_kw()) is False
    assert called == []


def test_posts_json_to_the_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_INCIDENT_WEBHOOK_URL", URL)
    seen: dict[str, Any] = {}

    class _Resp:
        status = 200

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    def fake_urlopen(req: urllib.request.Request, timeout: float) -> _Resp:
        seen["url"], seen["body"], seen["timeout"] = req.full_url, req.data, timeout
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert notify_new_incident(**_kw()) is True
    assert seen["url"] == URL and seen["timeout"] == 5
    assert json.loads(seen["body"])["blocks"][1]["elements"][0]["text"]["text"] == "Runbook"


def test_failure_is_swallowed_and_the_url_is_not_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SLACK_INCIDENT_WEBHOOK_URL", URL)

    def boom(*_: Any, **__: Any) -> None:
        raise OSError(f"cannot reach {URL}")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with caplog.at_level("WARNING"):
        assert notify_new_incident(**_kw()) is False
    assert "token" not in caplog.text and "OSError" in caplog.text
