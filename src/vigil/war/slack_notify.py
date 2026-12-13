"""Post a new Alertmanager incident to Slack, with a Runbook button when the alert has one.

Off unless SLACK_INCIDENT_WEBHOOK_URL is set to a Slack incoming-webhook URL. The URL is a
secret: it is never logged. A failed post is logged and swallowed, because the incident is
already stored and a 5xx would only make Alertmanager resend the group.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 5
_SEVERITY_EMOJI = {"critical": ":red_circle:", "high": ":large_orange_circle:"}


def _is_http_url(value: str) -> bool:
    parts = urlsplit(value)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def build_message(
    *,
    incident_id: str,
    title: str,
    severity: str,
    affected_service: str | None,
    runbook_url: str | None,
) -> dict:
    """Slack Block Kit body. The Runbook button appears only for an http(s) URL."""
    emoji = _SEVERITY_EMOJI.get(severity, ":large_yellow_circle:")
    service = f" · service `{affected_service}`" if affected_service else ""
    text = f"{emoji} *Incident {incident_id}* ({severity}){service}\n{title}"
    blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
    if runbook_url and _is_http_url(runbook_url):
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Runbook"},
                        "url": runbook_url,
                        "action_id": "open_runbook",
                    }
                ],
            }
        )
    return {"text": f"Incident {incident_id}: {title}", "blocks": blocks}


def notify_new_incident(
    *,
    incident_id: str,
    title: str,
    severity: str,
    affected_service: str | None,
    runbook_url: str | None,
) -> bool:
    """Post to Slack. Returns True if Slack accepted it, False if off or failed."""
    url = os.environ.get("SLACK_INCIDENT_WEBHOOK_URL", "")
    if not url:
        return False
    if not url.startswith("https://"):
        log.error("SLACK_INCIDENT_WEBHOOK_URL must be an https URL; no Slack post sent")
        return False
    body = json.dumps(
        build_message(
            incident_id=incident_id,
            title=title,
            severity=severity,
            affected_service=affected_service,
            runbook_url=runbook_url,
        )
    ).encode()
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as resp:  # noqa: S310
            return 200 <= resp.status < 300
    except Exception as exc:  # the URL embeds a secret, so log the type only
        log.warning("slack post for incident %s failed: %s", incident_id, type(exc).__name__)
        return False
