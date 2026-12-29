# incident-command-center  *(formerly **Vigil**, formerly **teammate**)*

> A self-hosted incident API with a war-room state machine, a git-backed incident corpus that humans ratify, and a postmortem drafter. It runs inside your network and needs no SaaS account.

[![CI](https://github.com/JIUNG9/incident-command-center/actions/workflows/ci.yml/badge.svg)](https://github.com/JIUNG9/incident-command-center/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/vigil-devsecops.svg)](https://pypi.org/project/vigil-devsecops/)
[![Python](https://img.shields.io/pypi/pyversions/vigil-devsecops.svg)](https://pypi.org/project/vigil-devsecops/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

## What it does

The project has three parts. Each part keeps a person in the decision.

| Part | What it does | Code |
|---|---|---|
| War-room state machine | Tracks an incident through `triage`, `open`, `active`, `resolved` and `dismissed`. A move that the table below does not allow returns HTTP 409. | `src/vigil/war/` |
| Incident corpus | A private git repo of markdown. Importers copy Jira, Confluence, GitHub and Slack content into `archive/<source>/` with secrets redacted. Engineers search it with `vigil ask`, and Claude Code reads it as files. | `src/vigil/importers/`, `src/vigil/rag/` |
| Postmortem drafter | When an incident reaches `resolved`, it builds a markdown draft from the timeline and the pre-loaded panels. It creates a Confluence page with status `draft`. It never publishes. | `src/vigil/war/postmortem.py` |

The model may propose and may not decide. Embeddings and postmortem drafts are the only jobs the self-hosted LLM does. Anomaly prediction is off by default. Autonomous remediation does not exist. The job-by-job gates are in [`docs/llm-role-tiers.md`](docs/llm-role-tiers.md).

## War-room state machine

An incident is created from one of three sources. `auto` comes from the MTTD detector. `eng` comes from an engineer's `/war` Slack command. `cs` comes from a `/war-report` Slack command by customer support. A `cs` incident starts in `triage` and waits for on-call to confirm it. The other two start in `open`.

| From | Allowed next states |
|---|---|
| `triage` | `open`, `dismissed` |
| `open` | `active`, `resolved`, `dismissed` |
| `active` | `resolved` |
| `resolved` | none |
| `dismissed` | none |

`resolved` and `dismissed` are final. A recurrence is a new incident, so `resolved_at` and the postmortem are written once.

`POST /incident/<id>/transition` checks the table inside a single SQL `UPDATE ... WHERE state = ANY(...)`. Two racing requests cannot both pass a stale read. The responses are:

| Case | HTTP status |
|---|---|
| Unknown `target_state` | 400 |
| Unknown incident id | 404 |
| Move not in the table | 409 |
| No `POSTGRES_DSN` or no `psycopg` | 503 |

Every accepted move writes a `state_change` row to `incident_events`. The same table holds chat and client-agent events, and `GET /incident/<id>` returns the latest 200 of them. The routes are listed at the top of [`src/vigil/war/api.py`](src/vigil/war/api.py). The Postgres schema is in [`examples/k8s/war-api/postgres-schema.sql`](examples/k8s/war-api/postgres-schema.sql).

### Slack commands

`POST /slack/command` serves `/war`, `/war-report`, `/war-list` and `/war-join`. Set `SLACK_SIGNING_SECRET` to the app's Signing Secret (Slack app settings, **Basic Information**). The route checks `X-Slack-Signature` and `X-Slack-Request-Timestamp` as Slack's [request verification](https://docs.slack.dev/authentication/verifying-requests-from-slack/) describes.

| Case | Result |
|---|---|
| `SLACK_SIGNING_SECRET` not set | 503 |
| Missing or wrong signature, or a timestamp more than 5 minutes from the server clock | 401 |

The check covers this route only. `POST /incident`, `GET /incident` and the other `/incident` routes have no authentication, so keep the API on a private network and expose only the webhook paths you need.

### Alertmanager intake

`POST /alertmanager/webhook` accepts an Alertmanager webhook body and opens an `auto` incident for each `firing` alert. Set `ALERTMANAGER_WEBHOOK_TOKEN` and send it as `Authorization: Bearer <token>` (Alertmanager: `http_config.authorization.credentials`).

| Case | Result |
|---|---|
| `ALERTMANAGER_WEBHOOK_TOKEN` not set | 503 |
| Missing or wrong token | 401 |
| Alert with the same `fingerprint` as a `triage`, `open` or `active` incident | No new incident. The id of the existing one is in `duplicates`. |
| Alert with `status` other than `firing`, or no `fingerprint` | Skipped, counted in `ignored`. A resolved alert never closes an incident. |

### Slack post for new alert incidents

Set `SLACK_INCIDENT_WEBHOOK_URL` to a Slack incoming-webhook URL (https only) and each incident the webhook creates is posted to that channel with its id, severity and service. When the alert has an `annotations.runbook_url` that starts with `http://` or `https://`, the message carries a **Runbook** button that opens it. Without the variable nothing is posted. A duplicate alert posts nothing. If Slack is down or rejects the post, the failure is logged without the URL and the intake still answers 200, so Alertmanager does not resend the group.

The incident title is `alertname: summary`, the summary is the `description` annotation, and `affected_service` is the `service` label, else `app`. The `severity` label maps `critical` to `critical`, `page` and `high` to `high`, `warning` and `medium` to `medium`, `info` and `low` to `low`. Any other value becomes `medium`. A database that already exists needs the new `alert_fingerprint` column and unique index: re-run `examples/k8s/war-api/postgres-schema.sql`.

## Incident corpus

The corpus is a private git repo, called the brain. Layout and rules:

- `vigil import jira|confluence|github|slack|all` writes markdown with a standard frontmatter to `archive/<source>/`. Each run is incremental and uses a per-source watermark. Content is redacted before it is written. See [`docs/IMPORT.md`](docs/IMPORT.md).
- Runbooks, decisions and notes are plain markdown in `docs/`, `knowledge/` and `.claude/`. People change them through normal pull requests.
- `vigil ask` retrieves from the brain with `sqlite-vec` and Ollama, and cites the source file for each claim. It answers "I don't know" below a score threshold. See [`docs/CONFIDENCE.md`](docs/CONFIDENCE.md).
- `vigil sync` and the agent routines stage drafts under `pending-imports/`. A person turns a draft into a pull request. Nothing changes the brain on its own.

Engineers can also clone the brain to `~/.vigil/brain` with the shell scripts in [`clients/local-agent/`](clients/local-agent/README.md). Claude Code then reads it as local files and needs no API call.

## Postmortem drafter

`resolve` and a `transition` to `resolved` both start `draft_postmortem` in the background. It does four things:

1. Reads the timeline from `incident_events` and the panels from `incident_preload` (candidate causes, actions, similar incidents).
2. Writes a markdown draft titled `POSTMORTEM (DRAFT)`, with Summary, Timeline, Candidate root causes, Action items, Lessons and Related sections.
3. Creates a Confluence page with `status: draft` under the parent page you configure.
4. Skips step 3 and only logs a warning if `CONFLUENCE_BASE_URL`, `ATLASSIAN_EMAIL`, `ATLASSIAN_API_TOKEN`, `POSTMORTEM_SPACE_ID` or `POSTMORTEM_PARENT_ID` is missing.

An engineer edits and publishes the page. The Lessons section is left as a placeholder for the engineer to fill in.

## Quickstart

```
pip install vigil-devsecops
vigil scaffold ~/team-brain --team-name "<your-team>"   # team lead, once
cd ~/team-brain && vigil init                             # each engineer, once per laptop
vigil ask "How do I rotate the auth-server EKS node group safely?"
```

`vigil init` indexes the brain into `.vigil-cache/vault.sqlite`. `vigil ask` needs Ollama running locally (see Flow B below). The war-room API needs the `war` extra, a Postgres database and `POSTGRES_DSN`.

> **About the rename**: the project was **teammate** (up to v4.0.0), **Vigil** from 5.0.0, and is **incident-command-center** since 2026-08. Earlier repo names: `JIUNG9/teammate`, `JIUNG9/vigil`, `JIUNG9/devsecops-command-center`. GitHub redirects the old URLs. The CLI is still `vigil`, the package name in `pyproject.toml` is still `vigil-devsecops`, and the legacy `TEAMMATE_*` environment variables still work (see Configuration). The teammate to Vigil rename is described in [docs/series-7/08-rename-and-cutover.md](docs/series-7/08-rename-and-cutover.md).

## Design notes

### Layers

```
            ┌──────────────────────────────────────────┐
            │  Layer 0 — Brain (private git repo)      │
            │  archive/{jira,confluence,github,slack}/ │
            │  docs/runbooks/ knowledge/ decisions/    │
            │  watchlist/*.yaml (MTTD rules)           │
            └─────┬─────────────────────────────┬──────┘
                  │ git pull (cluster)           │ git pull (laptop)
                  ▼                              ▼
   ┌──────────────────────────────┐   ┌────────────────────────────┐
   │  Layer 1 — Cluster (in-VPC)  │   │  Layer 2 — Engineer laptop │
   │  Qdrant + Ollama             │   │  ~/.vigil/brain (markdown) │
   │  Indexer (single writer)     │   │  Claude Code reads it      │
   │  Incident API                │   │  via ~/.claude/CLAUDE.md   │
   │  war-api (MTTR)              │   │  Optional: client-agent    │
   │  Postgres (incident state)   │   │  (off by default)          │
   └──────────────────────────────┘   └────────────────────────────┘
```

Trust flows one way: Layer 2 to 1 to 0. A compromised laptop can add events to one war-room timeline. It cannot change the corpus or the index.

### Why there is no chat panel

Version 4 (then named *teammate*) had a browser chat panel. Engineers did not use it, because they already had Claude Code open. Version 5 removed it:

- Shared views (on-call, severity, SLO burn) belong to the incident API.
- One engineer's question ("which runbook covers this") is answered by local Claude Code reading `~/.vigil/brain`.

The brain repo is the same for both. Only the access path differs.

### What the self-hosted LLM does not do

- It is not a central chat UI (see above).
- It does not predict anomalies. That layer stays behind a disabled flag, because its false positives cost on-call trust. See [`docs/llm-role-tiers.md`](docs/llm-role-tiers.md).
- It does not remediate on its own. Any remediation needs an SLO budget check and a human approval.

[`docs/domain-routing.md`](docs/domain-routing.md) applies the same rule to retrieval: the domain of a document comes from its provenance, not from the model.

---

## Initial setup

Two flows. The team lead runs `scaffold` once. Each engineer runs `init` once per laptop.

### Flow A — TEAM LEAD: create the team-brain repo (one-time)

You're setting up the brain for your team. You'll do this once for the org.

**1. Install Vigil.**

```bash
pip install vigil-devsecops
# or, if your team already uses Claude Code's plugin marketplace:
claude plugin install JIUNG9/incident-command-center
```

**2. Scaffold an empty team-brain directory.**

```bash
vigil scaffold ~/team-brain --team-name "<your-team-name>"
cd ~/team-brain
```

You now have a templated repo with:

```
team-brain/
├── CLAUDE.md                              ← global team rules
├── .claude/
│   ├── skills/example-skill/SKILL.md      ← seed skill (replace)
│   └── rules/{commit,test}.md             ← split rules
├── docs/
│   ├── architecture/                      ← decision records
│   ├── runbooks/README.md                 ← on-call playbooks
│   └── onboarding/README.md               ← new-hire walkthrough
├── knowledge/
│   ├── people.md                          ← who owns what
│   ├── services.md                        ← what runs where
│   └── decisions/0001-use-team-brain.md   ← seed ADR
└── .github/workflows/brain-ci.yml         ← markdown lint + index build
```

The `TEAM-NAME` placeholder in every seed file is substituted with the value you passed to `--team-name`.

**3. Make it a git repo and push.**

```bash
git init -b main
git add -A
git commit -m "init: team-brain for <your-team>"
git remote add origin git@github.com:<your-org>/team-brain.git    # private repo
git push -u origin main
```

Done. The brain is now live. Anyone on the team can clone it.

**4. (Optional) Wire up the GitHub Actions pipeline.**

The bundled `.github/workflows/brain-ci.yml` does three things on every push to `main`:

- Lints all markdown files (markdownlint).
- Verifies internal markdown links resolve.
- Builds a keyword-only sqlite-vec index (no embeddings, CI has no Ollama) and attaches it to the GitHub Release on tags and on a weekly schedule. There is no `vigil` command that downloads it; download the file from the Release page.

If you tag your first release:

```bash
git tag v0.1.0
git push --tags
```

The workflow runs, builds `team-brain-index.sqlite` and attaches it to the GitHub Release. The file holds keyword search data only, so `vigil init` still builds embeddings locally.

**5. Tell your team to clone it.**

That's it on your side. Send the team-brain repo URL to the team. They each follow Flow B.

### Flow B — ENGINEER: set up Vigil locally (per-laptop, one-time)

You're an engineer joining a team that already has a brain. Do this once per laptop.

**1. Install Claude Code if you don't already have it.**

```bash
# Mac/Linux
curl -fsSL https://claude.ai/install.sh | sh
```

**2. Install Vigil.**

```bash
pip install vigil-devsecops
# or via the Claude Code plugin marketplace:
claude plugin install JIUNG9/incident-command-center
```

**3. Clone the team-brain repo.**

```bash
git clone git@github.com:<your-org>/team-brain.git ~/team-brain
cd ~/team-brain
```

**4. Run `vigil init` from inside the brain.**

```bash
vigil init
```

This:

- Confirms `CLAUDE.md` is present (i.e., this is a team-brain repo).
- Detects whether Ollama is running. If not, prints the install hint.
- Detects whether `gbrain` is installed (auto-detected; optional).
- Indexes every markdown file in the brain into `.vigil-cache/vault.sqlite`. ~10 seconds for a typical brain (dozens to hundreds of markdown files).

**5. (Strongly recommended) Install Ollama for the local LLM.**

```bash
# Mac
brew install ollama
ollama serve &
ollama pull llama3.2:3b
ollama pull nomic-embed-text
```

Now `vigil ask` works:

```bash
vigil ask "what's our deploy procedure?"
vigil ask "who owns the auth service?"
vigil ask "why did we choose Postgres?"
```

You'll get streamed answers grounded in the team's own markdown, with citations to the source files. Everything happens on your laptop.

**6. (Optional) Set up Obsidian.**

```bash
# Open Obsidian, choose "Open folder as vault", point at ~/team-brain
```

Obsidian's graph view and backlinks work natively because the brain is plain markdown. No Vigil-specific Obsidian plugin required.

**7. (Optional) Wire up the Claude Code MCP server.**

If you want Claude Code to be able to query the brain via MCP (recommended), add to your `.claude/settings.json`:

```json
{
  "mcpServers": {
    "vigil-brain": {
      "command": "python",
      "args": ["-m", "vigil.mcp_server"],
      "env": {
        "VIGIL_BRAIN_ROOT": "/Users/<you>/team-brain"
      }
    }
  }
}
```

Now Claude Code can read `brain://CLAUDE.md`, `brain://skills/<name>`, `brain://docs/<path>`, etc., as MCP resources, and call the `brain.search(query, k)` tool when it needs to retrieve context.

---

## Daily use

```bash
# Whenever you're unsure
vigil ask "what's the on-call rotation?"
vigil ask "summarize ADRs from this quarter"

# When the team-brain repo has updates from teammates
cd ~/team-brain && git pull
vigil init    # re-runs the index (incremental — only re-embeds changed files)

# When YOU update something
echo "..." >> docs/runbooks/new-procedure.md
git commit -am "runbook: new procedure"
git push
# CI re-builds the index, your vigils get it on their next pull
```

### Event-driven invalidation

The brain is correct on Tuesday. Production changes on Wednesday. The
brain is now wrong, and nobody knows. v0.9 closes the loop with a
brain-invalidations event log: a sibling git repo of structured JSON
events, fed by CloudTrail (or terraform hooks, or `vigil impact emit`),
read by `vigil ask` at query time.

```bash
# Pre-apply hook — block if a recent HIGH event already touched these resources
vigil impact preview \
    --resource aws_vpc.shared \
    --resource aws_iam_role.deploy-bot \
    --severity high

# Post-apply hook — write an event the rest of the team will see
vigil impact emit \
    --resource aws_vpc.shared --action detach --severity high

# Read recent events
vigil impact list --since 24h
```

`vigil ask` prepends a banner when retrieved chunks reference a
recently-invalidated resource. Default: HIGH and above. Tunable via
`[invalidations] show_severity` in `.vigil/config.toml`. See
[`docs/IMPACT.md`](docs/IMPACT.md) for the full thesis, the no-daemon
argument, and the CloudTrail Lambda module shipped under
[`examples/infra/aws-cloudtrail-hook/`](examples/infra/aws-cloudtrail-hook).

### Mid-project adoption

Already have markdown scattered across `docs/`, `wiki/`, `runbooks/`?

```bash
vigil adopt              # dry-run, writes MIGRATION-PLAN.md
vigil adopt --apply      # fills template gaps; refuses dirty git tree
```

See [`docs/ADOPT.md`](docs/ADOPT.md) for discovery rules, plan format, and
the rationale behind the git-cleanliness gate.

### Shape-checking the brain

```bash
vigil validate           # exit 0 PASS, 1 FAIL, 2 WARN
vigil validate --json    # machine-readable for CI
```

Catches missing CLAUDE.md, dangling links, orphan files, binary blobs, and
unparseable frontmatter. See [`docs/VALIDATE.md`](docs/VALIDATE.md).

### Naming convention

Configure your team's repo / service naming via `.vigil-naming.toml`:

```bash
vigil naming init --template hub-style    # write starter config
vigil naming check acme-infra-core-billing-tfmod
vigil validate --include-naming             # check brain dirs against the rules
```

See [`docs/NAMING.md`](docs/NAMING.md) for the full spec, the structural
pattern, and how to migrate from an unmanaged namespace.

### When something doesn't work

```bash
vigil doctor          # quick diagnostic — reachability, config, models, index, proxy
vigil doctor --json   # same, machine-readable for CI
```

For deployment behind a corporate proxy or with an internal Ollama mirror,
see [`docs/CORPORATE.md`](docs/CORPORATE.md).

### Colleague agent

CI shape-checks the brain on every push. The agent does the judgment
work — orphan triage, weekly digests, PR-time migration plans — that
CI can't.

```bash
vigil agent run weekly_digest --out-dir .vigil-agent
vigil agent run orphan_triage --out-dir .vigil-agent
vigil agent run pr_migration_plan --pr-number 42 --pr-files docs/runbooks/x.md
```

Routines stage markdown reports; a `/schedule` runner (Anthropic cloud
or self-hosted) is what posts them to Slack / opens issues / drops PR
comments. The agent itself never mutates the brain. See
[`docs/AGENT.md`](docs/AGENT.md).

### Personal-vs-team layout: the adapter

Your personal markdown lives somewhere idiosyncratic — `~/notes/runbooks/`,
`~/wiki/`, whatever. The team brain has a fixed canonical shape. The
adapter is the per-engineer translation layer:

```bash
vigil adapter init             # writes ~/.vigil-adapter.toml
vigil adapter show             # see the effective config
vigil adapter validate         # check that path globs still match files
```

MVP scope: path translation (personal globs → canonical brain paths) and
CLAUDE.md section precedence. Skill collisions and vocabulary aliases
land in v0.7. See [`docs/ADAPTER.md`](docs/ADAPTER.md).

### Confidence guards

`vigil ask` won't bluff. Four guards, all configurable in
`.vigil/config.toml`:

- **Score threshold** — below 0.5, we say "I don't know" instead of
  synthesising. Closest match is surfaced so you can decide whether to
  reword or re-index.
- **Citation guard** — every paragraph in the LLM's reply must cite a
  file path in `[brackets]`. Uncited paragraphs are stripped.
- **Audit JSONL** — every retrieval logs to
  `.vigil-cache/audit.jsonl`. Rotates weekly.
- **Per-action floor** — `ask` (0.5), agent routines (0.5–0.65),
  reserved `execute` (0.85). Tunable.

```bash
vigil audit --since 2026-05-01            # read recent retrievals
vigil audit --query-grep deploy           # regex filter
```

See [`docs/CONFIDENCE.md`](docs/CONFIDENCE.md).

### When sources disagree: contradiction detection

When two retrieved chunks contradict each other, `vigil ask` surfaces
the conflict instead of blending them into a half-truth:

```
**Two sources disagree on this:**
- `[runbooks/auth-pg.md]` says: "Auth runs on PostgreSQL 13."
- `[runbooks/db-policy.md]` says: "All services migrated to PostgreSQL 16."
Resolve manually before acting.
```

Phase 1 (heuristic) runs by default; Phase 2 (LLM judge) is opt-in via
`[contradiction] use_llm_judge`. See
[`docs/CONTRADICTION.md`](docs/CONTRADICTION.md).

### MCP integrations — Confluence, Jira, Slack, Web

Sources of truth that aren't git stay where they are. Vigil syncs
them into the brain on a slow loop, with PR review:

```bash
vigil sync confluence    # pulls Confluence pages → markdown
vigil sync jira          # pulls Jira issues → decision-record drafts
vigil sync slack         # pulls pinned messages from declared channels
vigil sync web           # generic HTTPS → markdown, with domain allowlist
```

Each routine reads `[sync.<name>]` from `.vigil/config.toml` and
stages markdown drafts under `pending-imports/<routine>-<date>/`.
The agent never auto-merges; a human turns drafts into real
`docs/runbooks/...` content via a normal PR. `web_pull` is
default-deny — an empty `allowlist_domains` refuses every URL. See
[`docs/MCP-INTEGRATIONS.md`](docs/MCP-INTEGRATIONS.md).

### Phase B — Ollama on EKS (opt-in)

Phase A (every engineer runs Ollama on their laptop) is the OSS
default. Once a team grows past five-ish engineers and laptop drift
becomes painful, the team-shared deployment in
`examples/infra/aws-eks-ollama/` graduates the inference plane onto
EKS:

- Terraform module for the durable primitives (namespace, PVC, SA)
- ArgoCD Application + raw k8s manifests for the workload
- Init Job pre-pulls `llama3.2:3b` + `nomic-embed-text` on first sync

See [`docs/PHASE-B-OLLAMA.md`](docs/PHASE-B-OLLAMA.md) for when to
graduate, the architecture rationale, and a step-by-step deployment
guide.

### Scale automation

The team-brain product wins at 3 AM by saying "I don't know" — and
v0.10 closes the loop by telling the right engineer when there's now
something to know. Four agent routines (`invalidation_digest`,
`targeted_radar`, `pr_review_assist`, `auto_pr_drafter`) scale with
**events**, not **engineers**: workload stays flat as the team grows
to 100+. None of them is a daemon — each is a finite cron job that
exits. None of them auto-mutates the brain — every PR is staged for
human review.

Plus a new morning-ritual CLI:

```bash
vigil brain-pulse              # what changed in YOUR scope last 24h
vigil brain-pulse --since 7d   # widen to a week
vigil brain-pulse --json       # machine-readable for scripts
```

`brain-pulse` aggregates targeted invalidations, brain page changes,
and pending PR-staged drafts into one screen. See
[`docs/SCALE-AUTOMATION.md`](docs/SCALE-AUTOMATION.md) for the full
architecture, the k8s-controller analogy, and the trust split between
the agent and the runner.

### Real-time event listener (Slack Socket Mode)

v0.11 adds a persistent WebSocket that replaces polling for Slack events.
The listener runs as a single-replica Deployment and triggers K8s Jobs
**in real time** — no public URL, no ALB, no ingress rule needed.

```
Slack workspace ──WebSocket (outbound)──▶ vigil-event-listener
                                                   │
                      ┌────────────────────────────┼─────────────────┐
                      ▼                            ▼                 ▼
               K8s Job: weekly_digest   K8s Job: brain_pulse   K8s Job: jira_sync
```

```bash
# Install with Socket Mode dependencies
pip install 'vigil-devsecops[listen]'

# Set tokens once (see docs/SOCKET-MODE.md for Slack app setup)
export SLACK_APP_TOKEN="xapp-..."
export SLACK_BOT_TOKEN="xoxb-..."
export VIGIL_SLACK_CHANNELS="ops-alerts"

# Start listening (Ctrl-C to stop)
vigil agent listen --no-fail-on-disconnect

# Say "brain pulse" in #ops-alerts → Job created instantly
```

Trigger keywords out of the box: `weekly digest`, `orphan triage`, `confluence sync`,
`jira sync`, `pr draft`, `brain pulse` / `reindex`. Edit `socket_listener.KEYWORD_ROUTES`
to add your own.

**What is — and is not — real-time:**

| Source | Latency | Mechanism |
|---|---|---|
| Slack messages | <1s | Socket Mode WebSocket |
| Brain docs `git push` | ~30-60s | GitHub Actions webhook (separate workflow) |
| Jira issue updates | ~60s | HTTP polling thread |
| Confluence page edits | ~60s | HTTP polling thread |
| Polling fallback | 15 min | `brain_pulse` CronJob |

**Fail-fast on disconnect.** The listener writes `/tmp/vigil-heartbeat` every 30s.
The K8s liveness probe restarts the pod if the heartbeat is more than 90s stale.
After 5 reconnect failures, the process exits — Kubernetes restarts it.

For K8s deployment: `examples/k8s/event-listener/`. For full setup: [`docs/SOCKET-MODE.md`](docs/SOCKET-MODE.md).

### Memory import / export

Personal `~/.claude/` memory accumulates facts the team could use —
service ownership, why we picked X, on-call quirks. Two flows:

```bash
# Active engineer — pull team-relevant facts into a review draft.
# Default for every entry is SKIP — opt-in per entry to import.
vigil memory-import --memory-root ~/.claude

# Departing engineer — dump team-relevant memory as a handover.
vigil memory-export --memory-root ~/.claude --user alice
```

Both commands are read-only on `~/.claude/`. The import flow has a
**reversed safety bias**: every checkbox in the draft starts unchecked,
even when the heuristic is confident an entry is team-relevant. See
[`docs/MEMORY-IMPORT.md`](docs/MEMORY-IMPORT.md) and
[`docs/MEMORY-EXPORT.md`](docs/MEMORY-EXPORT.md).

---

## Architecture

```
┌────────────────────────────────────────────────────────────────────────┐
│                          VIGIL PLUGIN                                  │
│                                                                        │
│  ┌──────────────────────────────────────────────────────────────────┐  │
│  │  Brain (read-only)                                               │  │
│  │   - iter_markdown(): yields every .md with frontmatter + body    │  │
│  │   - section(name): claude/skills/rules/docs/knowledge/other      │  │
│  │   - stats(): counts per section                                  │  │
│  └──────────────────────────────────────────────────────────────────┘  │
│         ▲                                  ▲                           │
│         │ reads                            │ reads                     │
│         │                                  │                           │
│  ┌──────┴──────────────┐         ┌─────────┴────────────────────┐     │
│  │  RAG layer          │         │  MCP server                  │     │
│  │   - Ollama HTTP     │         │   - resources/list, read     │     │
│  │   - sqlite-vec      │         │   - tools/call brain.search  │     │
│  │   - embeddings or   │         │   - stdio JSON-RPC           │     │
│  │     keyword fallback│         │                              │     │
│  └─────────────────────┘         └──────────────────────────────┘     │
│         ▲                                  ▲                           │
│         │ vigil ask                     │ Claude Code               │
│         │                                  │ (MCP client)              │
│         │                                                              │
│  ┌──────┴───────────────────────────────────────────────────────────┐  │
│  │  CLI                                                             │  │
│  │   vigil scaffold <dir>   — team lead, one-time per org        │  │
│  │   vigil init             — engineer, one-time per laptop      │  │
│  │   vigil ask "<query>"    — local-LLM Q&A with citations       │  │
│  │   vigil index [--rebuild] — refresh the local sqlite-vec      │  │
│  │   vigil stats            — show what's in the brain           │  │
│  └──────────────────────────────────────────────────────────────────┘  │
│                                                                        │
└────────────────────────────────────────────────────────────────────────┘
```

### Why this architecture

| Choice | Why |
|---|---|
| **sqlite-vec** for the vector store | Single-file, ~1MB extension, polyglot, mature. The index is one `.sqlite` file — git-LFS-friendly, fits a GitHub Release artifact. |
| **Ollama** for the local LLM | Universal in 2026, no API key, runs offline, integrates without custom adapters. Default models: `llama3.2:3b`, `nomic-embed-text`. |
| **Claude Code itself as the agent layer** | We don't bring LangChain or LlamaIndex. Claude Code does the reasoning; vigil just exposes the brain as MCP resources + a search tool. Tiny dependency footprint. |
| **git as the federation layer** | The team already has private git. No new infrastructure. `git log` is the audit trail. `git blame` tells you who wrote what, when. |
| **Markdown as the format** | Obsidian opens it natively. Diff-friendly. Code-review-friendly. Lasts forever. |

### What we explicitly chose NOT to use

- **PGlite + pgvector** — heavier (~3MB + Node runtime), Python integration is weaker than sqlite-vec. Reconsider for v0.3 if the brain ever grows into a structured knowledge graph.
- **LangChain / LlamaIndex** — over-engineered when Claude Code is the agent. Adds ~50MB of deps for no value.
- **Cloud vector DBs** (Pinecone, Weaviate Cloud) — defeats the local-sovereign premise.
- **A vigil cloud service** — there isn't one. There never will be. The team's brain stays on the team's git host.

---

## Configuration

Settings that used to start with `TEAMMATE_` now start with `VIGIL_` (for example `VIGIL_BRAIN_ROOT`, `VIGIL_LLM_MODEL`, `VIGIL_TOP_K`). The old `TEAMMATE_` names still work for one more release and print a `DeprecationWarning`. When both are set, `VIGIL_` wins. The shell hooks read `VIGIL_OVERRIDE` and `VIGIL_PROTECTED_BRANCHES` first and fall back to the `TEAMMATE_` names for the same release.

| Variable | Default | What it does |
|---|---|---|
| `VIGIL_BRAIN_ROOT` | `cwd` | Override the brain root (useful when running the MCP server from a fixed path). |
| `VIGIL_OVERRIDE` | `0` | Bypass guardrail hooks for one push (use sparingly). |
| `SLACK_APP_TOKEN` | — | `xapp-…` App-Level Token for Socket Mode. Required for `vigil agent listen`. |
| `SLACK_BOT_TOKEN` | — | `xoxb-…` Bot Token. Required for `vigil agent listen`. |
| `VIGIL_SLACK_CHANNELS` | all | Comma-separated channel names to watch. Empty = watch all channels. |
| `VIGIL_NAMESPACE` | `vigil-agent` | K8s namespace for Job creation (event-listener Deployment). |
| `ATLASSIAN_API_TOKEN` | — | Enables Jira/Confluence polling in the event listener. |
| `JIRA_BASE_URL` | — | e.g. `https://your-org.atlassian.net` |
| `CONFLUENCE_BASE_URL` | — | e.g. `https://your-org.atlassian.net/wiki` |
| `JIRA_WATCHER_JQL` | `labels = "architecture-decision" AND updated > -2m` | JQL filter for `jira_sync` triggers. |
| `CONFLUENCE_WATCHER_SPACES` | — | Comma-separated Confluence space keys (e.g. `DOCS,ENG`). |

---

## Project structure

```
incident-command-center/
  src/vigil/
    cli.py                   ← `vigil` entry point
    brain.py                 ← read-only Brain over a team-brain repo
    init.py                  ← scaffold + init orchestrators
    mcp_server.py            ← JSON-RPC MCP server
    socket_listener.py       ← Slack Socket Mode WebSocket (vigil agent listen)
    war/                     ← incident API, state machine, postmortem drafter
    importers/               ← Jira, Confluence, GitHub, Slack → markdown, redacted
    rag/                     ← Ollama client, sqlite-vec index, ask, gbrain shim
    mttd/                    ← rule and similarity detection
    agent/                   ← scheduled routines (digests, syncs, PR drafts)
    chat_api/                ← FastAPI app: /search, /ask, /feed, /healthz
    indexer/                 ← cluster-side indexer
    client_agent/            ← war-room join, leave and status client
    providers/               ← LLM provider interface
  templates/team-brain-skeleton/   ← bundled team-brain template
  clients/local-agent/       ← shell scripts that sync the brain to a laptop
  hooks/                     ← pre-push and Claude Code PreToolUse guardrail
  skills/                    ← `init-vigil` and `ask-vault` skills
  .claude-plugin/plugin.json
  .github/workflows/         ← ci, oss-hygiene, publish, release
  tests/                     ← pytest suite
  docs/                      ← guides; `series-7/` is the write-up series
  examples/                  ← k8s and infra samples, game day, web app
```

The tree lists the main directories and only some of the top-level modules in `src/vigil/`.

---

## Contributing

This is OSS for any team to adopt. The OSS hygiene workflow blocks any commit that hardcodes employer names, personal emails, or non-placeholder AWS account IDs in source code. See `docs/OSS_HYGIENE.md` for the policy.

Issues and PRs welcome.

## License

MIT — see [LICENSE](LICENSE).
