"""The game-day postmortem example: the draft is the drafter's real output, the filled copy keeps the template."""

from __future__ import annotations

import re
from pathlib import Path

from vigil.war.postmortem import _compose_markdown

DIR = Path(__file__).parent.parent / "examples" / "game-day"

# The timeline the replay produces, as `_fetch_timeline` returns it. Times are illustrative.
TIMELINE = [
    {
        "event_type": "state_change",
        "actor": "alice",
        "payload": {"new_state": "active"},
        "created_at": "2026-01-15T12:40:07+00:00",
    },
    {
        "event_type": "chat",
        "actor": "alice",
        "payload": {"text": "checkout 503s, payments-db connections time out"},
        "created_at": "2026-01-15T12:41:30+00:00",
    },
    {
        "event_type": "chat",
        "actor": "bob",
        "payload": {"text": "database failover started, the writer endpoint is moving"},
        "created_at": "2026-01-15T12:44:02+00:00",
    },
    {
        "event_type": "chat",
        "actor": "alice",
        "payload": {"text": "pointed checkout at the new writer, error rate falling"},
        "created_at": "2026-01-15T12:52:41+00:00",
    },
    {
        "event_type": "state_change",
        "actor": "alice",
        "payload": {"new_state": "resolved"},
        "created_at": "2026-01-15T12:58:19+00:00",
    },
]

PRELOAD = {
    "summary": "checkout 5xx above 20% for 5m (payments-db failover)",
    "candidate_causes": [
        {
            "cause": "payments-db writer failed over and checkout kept the old endpoint",
            "confidence": 0.7,
            "supporting_evidence": "connections to payments-db time out during the failover",
        },
    ],
    "actions": [
        {"text": "Point checkout at the new writer endpoint", "done": True},
        {"text": "Confirm checkout reconnects on its own after a failover", "done": False},
    ],
    "similar_incidents": [],
}


def test_draft_file_is_what_the_drafter_produces() -> None:
    expected = _compose_markdown("gameday-0001", TIMELINE, PRELOAD) + "\n"
    assert (DIR / "postmortem-draft.md").read_text(encoding="utf-8") == expected


def _headings(path: str) -> list[str]:
    text = (DIR / path).read_text(encoding="utf-8")
    return re.findall(r"^## .+$", text, flags=re.MULTILINE)


def test_filled_postmortem_keeps_every_template_section() -> None:
    assert _headings("postmortem.md") == _headings("postmortem-template.md")


def test_filled_postmortem_has_no_placeholder_left() -> None:
    text = (DIR / "postmortem.md").read_text(encoding="utf-8")
    assert "_to be edited_" not in text
    assert "<" not in text.replace("->", "")
