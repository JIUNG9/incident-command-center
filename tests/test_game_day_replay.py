"""The game-day replay script: step order, strict status checks, and timeline order."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "game_day_replay", Path(__file__).parent.parent / "examples" / "game-day" / "replay.py"
)
assert _SPEC and _SPEC.loader
replay = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(replay)


class _ScriptedApi:
    """Answers like the war API for one incident and records every call."""

    def __init__(self, *, illegal_status: int = 409) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.illegal_status = illegal_status
        self.state = "open"
        self.seen_alert = False

    def __call__(
        self, method: str, path: str, body: dict | None, token: str | None
    ) -> tuple[int, Any]:
        self.calls.append((method, path, body))
        if path == "/alertmanager/webhook":
            assert token == "tok"
            if self.seen_alert:
                return 200, {"created": [], "duplicates": ["inc1"], "ignored": 0}
            self.seen_alert = True
            return 200, {"created": ["inc1"], "duplicates": [], "ignored": 0}
        if path.endswith("/transition"):
            assert body is not None
            target = body["target_state"]
            legal = {"open": {"active", "resolved"}, "active": {"resolved"}}
            if target in legal.get(self.state, set()):
                self.state = target
                return 200, {"ok": True}
            return self.illegal_status, {"detail": "illegal"}
        return 200, {"ok": True}


def test_run_plays_the_exercise_in_order() -> None:
    api = _ScriptedApi()
    assert replay.run(api, "tok") == "inc1"
    moves = [c[2]["target_state"] for c in api.calls if c[1].endswith("/transition")]
    assert moves == ["active", "open", "resolved", "active"]
    assert api.state == "resolved"


def test_run_fails_when_an_illegal_move_is_accepted() -> None:
    # A server that lets active -> open through must fail the exercise, not pass it.
    api = _ScriptedApi(illegal_status=200)
    with pytest.raises(replay.ReplayError, match="expected HTTP 409, got 200"):
        replay.run(api, "tok")


def test_timeline_is_oldest_first_and_reads_positional_columns() -> None:
    # GET /incident/<id> returns events newest first and rows as col_N, in schema order.
    incident = dict(
        zip(
            (f"col_{i}" for i in range(len(replay.INCIDENT_COLUMNS))),
            (
                "inc1",
                "auto",
                "resolved",
                "CheckoutErrorRate: 5xx",
                "",
                "critical",
                "checkout",
                "alertmanager",
                "2026-01-01T12:00:00+00:00",
                None,
                3,
                "fp",
            ),
            strict=True,
        )
    )
    detail = {
        "incident": incident,
        "events": [
            {
                "col_0": "state_change",
                "col_1": "alice",
                "col_2": {"new_state": "resolved"},
                "col_3": "2026-01-01T12:09:00+00:00",
            },
            {
                "col_0": "chat",
                "col_1": "bob",
                "col_2": {"text": "a | b"},
                "col_3": "2026-01-01T12:05:00+00:00",
            },
        ],
    }
    out = replay.render_timeline(detail)
    assert "- Final state: resolved" in out
    assert "- Service: checkout, severity critical" in out
    assert out.index("12:05:00") < out.index("12:09:00")
    assert "a \\| b" in out
    assert "state -> resolved" in out
