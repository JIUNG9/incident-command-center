#!/usr/bin/env python3
"""Replay a game-day exercise against a running war API and export the timeline.

Scenario: the `payments-db` dependency of `checkout` goes down. Alertmanager fires,
the incident opens, an engineer takes it, someone tries an illegal move, and the
incident is resolved. The script checks the HTTP status of every step and exits
non-zero on the first surprise, so it doubles as a smoke test of the state machine.

Standard library only. Usage:

    ALERTMANAGER_WEBHOOK_TOKEN=... python replay.py --base-url http://127.0.0.1:8080 \
        --out timeline.md

The token must match the one the API process was started with.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from typing import Any

# call(method, path, body, token) -> (http_status, parsed_json_or_None)
Call = Callable[[str, str, dict | None, str | None], tuple[int, Any]]

FINGERPRINT = "gameday-checkout-payments-db"

ALERT = {
    "version": "4",
    "status": "firing",
    "alerts": [
        {
            "status": "firing",
            "fingerprint": FINGERPRINT,
            "labels": {
                "alertname": "CheckoutErrorRate",
                "severity": "critical",
                "service": "checkout",
            },
            "annotations": {
                "summary": "checkout 5xx above 20% for 5m",
                "description": "checkout returns 503 on /pay. Connections to payments-db time out.",
                "runbook_url": "https://runbooks.example.com/checkout/payments-db-down",
            },
        }
    ],
}

# Column order of `SELECT *` on `incidents`, as in examples/k8s/war-api/postgres-schema.sql.
# GET /incident/<id> has no column names, so the API returns them as col_0, col_1, ...
INCIDENT_COLUMNS = (
    "id",
    "source",
    "state",
    "title",
    "summary",
    "severity",
    "affected_service",
    "declared_by",
    "created_at",
    "resolved_at",
    "version",
    "alert_fingerprint",
)


class ReplayError(RuntimeError):
    """A step returned a different HTTP status than the exercise expects."""


def http_call(base_url: str) -> Call:
    def call(method: str, path: str, body: dict | None, token: str | None) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base_url.rstrip("/") + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read() or "null")
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw or "null")
            except ValueError:
                return exc.code, raw.decode(errors="replace")

    return call


def _expect(step: str, got: int, want: int, body: Any) -> None:
    if got != want:
        raise ReplayError(f"{step}: expected HTTP {want}, got {got}: {body}")
    print(f"ok  {step} -> {got}")


def run(call: Call, token: str) -> str:
    """Play the exercise and return the incident id."""
    status, body = call("POST", "/alertmanager/webhook", ALERT, token)
    _expect("alert fires", status, 200, body)
    if len(body.get("created", [])) != 1:
        raise ReplayError(f"alert fires: expected one created incident, got {body}")
    incident_id = body["created"][0]

    status, body = call("POST", "/alertmanager/webhook", ALERT, token)
    _expect("same alert again", status, 200, body)
    if body.get("duplicates") != [incident_id] or body.get("created"):
        raise ReplayError(f"same alert again: expected a duplicate of {incident_id}, got {body}")

    path = f"/incident/{incident_id}"
    status, body = call(
        "POST", f"{path}/transition", {"target_state": "active", "actor": "alice"}, None
    )
    _expect("alice takes it (open -> active)", status, 200, body)

    for user, text in (
        ("alice", "checkout 503s, payments-db connections time out"),
        ("bob", "database failover started, the writer endpoint is moving"),
        ("alice", "pointed checkout at the new writer, error rate falling"),
    ):
        status, body = call("POST", f"{path}/event", {"user": user, "text": text}, None)
        _expect(f"{user} posts a chat event", status, 200, body)

    status, body = call(
        "POST", f"{path}/transition", {"target_state": "open", "actor": "bob"}, None
    )
    _expect("bob tries active -> open (illegal)", status, 409, body)

    status, body = call(
        "POST", f"{path}/transition", {"target_state": "resolved", "actor": "alice"}, None
    )
    _expect("alice resolves it", status, 200, body)

    status, body = call(
        "POST", f"{path}/transition", {"target_state": "active", "actor": "bob"}, None
    )
    _expect("bob tries resolved -> active (illegal)", status, 409, body)
    return incident_id


def render_timeline(detail: dict) -> str:
    """Markdown timeline from GET /incident/<id>. The API lists events newest first."""
    inc = {name: detail["incident"].get(f"col_{i}") for i, name in enumerate(INCIDENT_COLUMNS)}
    lines = [
        f"# Timeline: {inc['title']}",
        "",
        f"- Incident: `{inc['id']}`",
        f"- Service: {inc['affected_service']}, severity {inc['severity']}",
        f"- Final state: {inc['state']}",
        "",
        "| Time | Actor | Event |",
        "|---|---|---|",
    ]
    for event in sorted(detail["events"], key=lambda e: str(e["col_3"])):
        etype, actor, payload, ts = event["col_0"], event["col_1"], event["col_2"], event["col_3"]
        if etype == "state_change":
            text = f"state -> {payload.get('new_state')}"
        elif etype == "chat":
            text = payload.get("text", "").replace("|", "\\|")
        else:
            text = etype
        lines.append(f"| {_clock(ts)} | {actor} | {text} |")
    return "\n".join(lines) + "\n"


def _clock(ts: Any) -> str:
    try:
        return datetime.fromisoformat(str(ts)).strftime("%H:%M:%S")
    except ValueError:
        return str(ts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--out", default="timeline.md", help="where to write the timeline")
    args = parser.parse_args(argv)

    token = os.environ.get("ALERTMANAGER_WEBHOOK_TOKEN", "")
    if not token:
        print(
            "set ALERTMANAGER_WEBHOOK_TOKEN to the token the API was started with", file=sys.stderr
        )
        return 2

    call = http_call(args.base_url)
    try:
        incident_id = run(call, token)
        status, detail = call("GET", f"/incident/{incident_id}", None, None)
        _expect("read the incident back", status, 200, detail)
    except (ReplayError, urllib.error.URLError) as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 1

    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(render_timeline(detail))
    print(f"timeline written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
