# Game day: payments-db outage

A scripted exercise for the war-room API. `replay.py` plays one incident from alert to resolution against a running instance, checks the HTTP status of every step, and writes the timeline as markdown.

## Scenario

The `payments-db` dependency of `checkout` fails over. `checkout` returns 503 and Alertmanager fires `CheckoutErrorRate`.

| Step | Call | Expected |
|---|---|---|
| 1 | `POST /alertmanager/webhook` with the alert | 200, one incident created in `open` |
| 2 | The same alert again | 200, no new incident, the existing id in `duplicates` |
| 3 | alice: `open` to `active` | 200 |
| 4 | alice and bob post three chat events | 200 each |
| 5 | bob: `active` to `open` | 409, the move is not in the table |
| 6 | alice: `active` to `resolved` | 200, the postmortem drafter starts |
| 7 | bob: `resolved` to `active` | 409, `resolved` is final |
| 8 | `GET /incident/<id>` | 200, timeline exported to the output file |

## Run it

You need Docker, Python 3.11+ and the `war` extra (`pip install -e ".[war]"`). Run these from the repo root.

```bash
docker run -d --name gameday-pg -e POSTGRES_PASSWORD=pw -p 55432:5432 postgres:16
docker exec -i gameday-pg psql -U postgres < examples/k8s/war-api/postgres-schema.sql   # retry if Postgres is still starting

export POSTGRES_DSN=postgresql://postgres:pw@127.0.0.1:55432/postgres
export ALERTMANAGER_WEBHOOK_TOKEN=gameday-token
uvicorn vigil.war.api:app --port 8080 &

python examples/game-day/replay.py --base-url http://127.0.0.1:8080 --out timeline.md
```

The script reads `ALERTMANAGER_WEBHOOK_TOKEN` from its own environment and exits with code 2 if it is unset. It exits with code 1 on the first step whose status differs from the table. It can run again against the same database, because the resolved incident frees the alert fingerprint.

Without `CONFLUENCE_*` settings the postmortem draft is only logged by the API process (`postmortem confluence config incomplete; draft logged only`). Without `SLACK_INCIDENT_WEBHOOK_URL` nothing is posted to Slack.

## Output

`timeline.md` lists the events oldest first, with the actor and the state changes:

```
| Time | Actor | Event |
|---|---|---|
| 12:40:07 | alice | state -> active |
| 12:40:07 | alice | checkout 503s, payments-db connections time out |
| 12:40:07 | bob | database failover started, the writer endpoint is moving |
| 12:40:07 | alice | pointed checkout at the new writer, error rate falling |
| 12:40:07 | alice | state -> resolved |
```

The two rejected moves (steps 5 and 7) are not events: the API refuses them before writing, so they appear only in the API log as `refused`.

## Postmortem

Three files show what the postmortem drafter produces and what an engineer makes of it. All times and numbers are illustrative; the replay does not measure impact.

| File | What it is |
|---|---|
| `postmortem-draft.md` | The exact output of `vigil.war.postmortem._compose_markdown` for this timeline, with a sample preload (summary, one candidate cause, two actions). `tests/test_game_day_postmortem.py` fails if it drifts from the drafter. |
| `postmortem-template.md` | The sections a finished blameless postmortem has. |
| `postmortem.md` | The draft after an engineer filled in the template. |

The template has three sections the drafter does not write: Impact, Contributing factors and What went well. The drafter's "Candidate root causes" become the engineer's "Root cause" after review. The drafter lists state changes as `state_change`, without the new state, so the engineer adds that when filling in the timeline. The draft stays a draft: nothing publishes without the engineer.

To regenerate the draft after changing the drafter, call `_compose_markdown("gameday-0001", TIMELINE, PRELOAD)` with the two constants from the test and write the result plus a newline.

## Clean up

```bash
kill %1; docker rm -f gameday-pg
```

`GET /incident/<id>` returns rows without column names. `replay.py` reads `incidents` columns by position (`INCIDENT_COLUMNS`), so a schema change needs the same edit there. `tests/test_game_day_replay.py` covers the step order, the strict status check and the timeline order.
