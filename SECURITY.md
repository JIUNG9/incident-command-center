# Security Policy

## Reporting a vulnerability

Open a private security advisory:
https://github.com/JIUNG9/incident-command-center/security/advisories/new

If that page does not offer a report form, open a
[public issue](https://github.com/JIUNG9/incident-command-center/issues) that asks for a private
contact. Leave the details of the vulnerability out of it.

This is a personally maintained project, so response is best-effort.

## What the HTTP APIs check

| Route | Check |
|---|---|
| `POST /alertmanager/webhook` | Bearer token, `ALERTMANAGER_WEBHOOK_TOKEN` |
| `POST /slack/command` | Slack request signature, `SLACK_SIGNING_SECRET` |
| Every other route of the war API (`vigil.war.api`) | None |
| Every route of the chat API (`vigil.chat_api.main`) | None |

Run both APIs on a private network. Expose only the webhook paths you need.
