"""chat_api: retrieval helpers, /search, /ask (SSE), /index-status and the detective routes.

Ollama, Qdrant and Postgres are replaced at the module boundary (`_embed`,
`_qdrant_search`, `_stream_llm`, `_query`, `httpx.AsyncClient`, `psycopg`).
The routing, score floor, source weighting, SSE framing and fallback logic run for real.
"""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from vigil.chat_api import detective as det  # noqa: E402
from vigil.chat_api import main as api  # noqa: E402


def _hit(path: str, score: float, text: str = "chunk") -> dict:
    return {"score": score, "payload": {"path": path, "text": text}}


@pytest.fixture
def client() -> TestClient:
    return TestClient(api.app)


def _sse_events(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.strip().split("\n\n"):
        lines = block.split("\n")
        name = lines[0].removeprefix("event: ")
        data = json.loads(lines[1].removeprefix("data: "))
        events.append((name, data))
    return events


# --- helpers ---------------------------------------------------------------

@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("archive/jira/INC-1.md", "jira"),
        ("archive/confluence/page.md", "confluence"),
        ("docs/runbook.md", "docs"),
        ("knowledge/redis.md", "knowledge"),
        ("decisions/0001.md", "decisions"),
        ("README.md", "other"),
        ("docsy/x.md", "other"),  # prefix match needs the slash
    ],
)
def test_source_from_path(path, source):
    assert api._source_from_path(path) == source


def test_source_weights_rescore_and_resort():
    hits = [_hit("docs/a.md", 0.8), _hit("archive/jira/b.md", 0.7)]
    out = api._apply_source_weights(hits, {"jira": 2.0})
    assert [h["payload"]["path"] for h in out] == ["archive/jira/b.md", "docs/a.md"]
    assert out[0]["score"] == pytest.approx(1.4)
    assert out[1]["score"] == pytest.approx(0.8)  # source without a weight keeps weight 1.0


def test_source_weights_none_or_empty_leaves_order_and_scores():
    hits = [_hit("docs/a.md", 0.5), _hit("archive/jira/b.md", 0.9)]
    assert api._apply_source_weights(hits, None) is hits
    assert api._apply_source_weights(hits, {}) is hits
    assert [h["score"] for h in hits] == [0.5, 0.9]


def test_by_source_stats_counts_and_rounds_average():
    hits = [_hit("docs/a.md", 0.5), _hit("docs/b.md", 0.6), _hit("archive/jira/c.md", 0.9)]
    assert api._by_source_stats(hits) == {
        "docs": {"count": 2, "avg_score": 0.55},
        "jira": {"count": 1, "avg_score": 0.9},
    }
    assert api._by_source_stats([]) == {}


def test_build_prompt_cites_each_chunk_and_demands_grounding():
    prompt = api._build_prompt("why 5xx?", [_hit("docs/a.md", 0.9, "alpha"), _hit("docs/b.md", 0.8, "beta")])
    assert "[docs/a.md]\nalpha" in prompt
    assert "[docs/b.md]\nbeta" in prompt
    assert "I don't know" in prompt
    assert prompt.rstrip().endswith("QUESTION: why 5xx?\n\nANSWER:")


# --- routes ----------------------------------------------------------------

def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "version": api.app.version}


def _stub_retrieval(monkeypatch, hits, seen=None):
    async def fake_embed(text):
        if seen is not None:
            seen["embed"] = text
        return [0.1, 0.2]

    async def fake_search(vector, top_k, filters=None):
        if seen is not None:
            seen.update(vector=vector, top_k=top_k, filters=filters)
        return [dict(h, payload=dict(h["payload"])) for h in hits]

    monkeypatch.setattr(api, "_embed", fake_embed)
    monkeypatch.setattr(api, "_qdrant_search", fake_search)


def test_search_drops_hits_below_floor_and_reports_sources(client, monkeypatch):
    monkeypatch.setattr(api, "SCORE_FLOOR", 0.5)
    seen: dict = {}
    _stub_retrieval(
        monkeypatch,
        [_hit("docs/a.md", 0.9), _hit("archive/jira/b.md", 0.5), _hit("docs/c.md", 0.49)],
        seen,
    )
    r = client.post("/search", json={"query": "redis eviction"})
    assert r.status_code == 200
    body = r.json()
    assert [h["path"] for h in body["hits"]] == ["docs/a.md", "archive/jira/b.md"]  # 0.5 kept: floor is inclusive
    assert body["hits"][1]["source"] == "jira"
    assert set(body["by_source"]) == {"docs", "jira"}
    assert seen["embed"] == "redis eviction"
    assert seen["top_k"] == api.TOP_K


def test_search_applies_weights_before_the_floor(client, monkeypatch):
    monkeypatch.setattr(api, "SCORE_FLOOR", 0.5)
    _stub_retrieval(monkeypatch, [_hit("docs/a.md", 0.4), _hit("archive/jira/b.md", 0.6)])
    r = client.post("/search", json={"query": "q", "source_weights": {"docs": 2.0, "jira": 0.5}})
    hits = r.json()["hits"]
    assert [h["path"] for h in hits] == ["docs/a.md"]  # docs 0.8 passes, jira 0.3 falls under the floor
    assert hits[0]["score"] == pytest.approx(0.8)


def test_search_passes_top_k_and_filters(client, monkeypatch):
    seen: dict = {}
    _stub_retrieval(monkeypatch, [], seen)
    flt = {"must": [{"key": "team", "match": {"value": "sre"}}]}
    r = client.post("/search", json={"query": "q", "top_k": 3, "filters": flt})
    assert r.json() == {"hits": [], "by_source": {}}
    assert seen["top_k"] == 3
    assert seen["filters"] == flt


def test_search_requires_query(client):
    assert client.post("/search", json={}).status_code == 422


def test_ask_streams_meta_tokens_then_done(client, monkeypatch):
    monkeypatch.setattr(api, "SCORE_FLOOR", 0.5)
    _stub_retrieval(monkeypatch, [_hit("docs/a.md", 0.91234), _hit("docs/low.md", 0.2)])
    prompts: list[str] = []

    async def fake_llm(prompt):
        prompts.append(prompt)
        for t in ("Restart ", "the pod [docs/a.md]"):
            yield t

    monkeypatch.setattr(api, "_stream_llm", fake_llm)
    r = client.get("/ask", params={"q": "how to recover"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = _sse_events(r.text)
    assert [e for e, _ in events] == ["meta", "token", "token", "done"]
    meta = events[0][1]
    assert meta["citations"] == [{"path": "docs/a.md", "score": 0.912}]
    assert meta["by_source"] == {"docs": {"count": 1, "avg_score": 0.912}}
    assert "".join(d["t"] for e, d in events if e == "token") == "Restart the pod [docs/a.md]"
    assert "docs/low.md" not in prompts[0]  # the below-floor chunk never reaches the LLM


def test_ask_without_chunks_above_floor_errors_and_skips_the_llm(client, monkeypatch):
    monkeypatch.setattr(api, "SCORE_FLOOR", 0.5)
    _stub_retrieval(monkeypatch, [_hit("docs/a.md", 0.1)])
    called = []

    async def fake_llm(prompt):
        called.append(prompt)
        yield "x"

    monkeypatch.setattr(api, "_stream_llm", fake_llm)
    events = _sse_events(client.get("/ask", params={"q": "q"}).text)
    assert events == [("error", {"msg": "No matching chunks above score floor."})]
    assert called == []


def test_ask_rejects_empty_question(client):
    assert client.get("/ask", params={"q": ""}).status_code == 422


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, lines=()):
        self.status_code = status_code
        self._payload = payload or {}
        self._lines = lines

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeAsyncClient:
    """Stands in for httpx.AsyncClient; records the last GET and replays one response."""

    response: _FakeResponse

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kw):
        return type(self).response

    def stream(self, method, url, **kw):
        outer = self

        class _Ctx:
            async def __aenter__(self_inner):
                return type(outer).response

            async def __aexit__(self_inner, *exc):
                return False

        return _Ctx()


def test_index_status_maps_qdrant_fields(client, monkeypatch):
    _FakeAsyncClient.response = _FakeResponse(
        payload={"result": {"vectors_count": 10, "points_count": 9, "indexed_vectors_count": 8, "status": "green"}}
    )
    monkeypatch.setattr(api.httpx, "AsyncClient", _FakeAsyncClient)
    body = client.get("/index-status").json()
    assert body["points_count"] == 9
    assert body["status"] == "green"
    assert body["config"] == {"vector_size": 768, "distance": "Cosine"}


def test_index_status_503_when_qdrant_is_not_200(client, monkeypatch):
    _FakeAsyncClient.response = _FakeResponse(status_code=500)
    monkeypatch.setattr(api.httpx, "AsyncClient", _FakeAsyncClient)
    r = client.get("/index-status")
    assert r.status_code == 503
    assert r.json()["detail"] == "qdrant unreachable"


async def _collect(agen):
    return [t async for t in agen]


def test_stream_llm_yields_tokens_skips_noise_and_stops_at_done(monkeypatch):
    import asyncio

    lines = [
        "",
        "not json",
        json.dumps({"response": "a"}),
        json.dumps({"other": 1}),
        json.dumps({"response": "b", "done": True}),
        json.dumps({"response": "never"}),
    ]
    _FakeAsyncClient.response = _FakeResponse(lines=lines)
    monkeypatch.setattr(api.httpx, "AsyncClient", _FakeAsyncClient)
    assert asyncio.run(_collect(api._stream_llm("p"))) == ["a", "b"]


def test_feed_degrades_to_empty_list_with_error_when_kubernetes_is_unavailable(client, monkeypatch):
    # No cluster in tests: load_incluster_config and load_kube_config both raise,
    # or the kubernetes package is missing. Either way /feed must not 500.
    body = client.get("/feed").json()
    assert body["recent_jobs"] == []
    assert body["error"]


# --- detective -------------------------------------------------------------

def test_detective_without_dsn_returns_synthetic_marked_as_such(client, monkeypatch):
    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    body = client.get("/mttd/detective").json()
    assert body["source"] == "synthetic"
    assert body["watch_now"]
    assert body["recovery"]
    assert body["new_candidates"]


def test_detective_window_days_is_bounded(client):
    assert client.get("/mttd/detective", params={"window_days": 0}).status_code == 422
    assert client.get("/mttd/detective", params={"window_days": 181}).status_code == 422


def test_detective_real_rows_are_shaped_and_flagged_real(client, monkeypatch):
    seen: list[list] = []
    last = datetime(2026, 11, 1, 12, 0, 0)

    def fake_query(sql, params):
        seen.append(params)
        if "FROM {schema}incidents" in sql and "COUNT(*) FILTER" in sql:
            return [("checkout", 4, last, 2, 1, 1, 3), ("auth", 1, None, 0, 0, 1, 0)]
        if "PERCENTILE_CONT" in sql:
            return [("checkout", "P1", 3, 61.26), ("auth", "P2", 1, None)]
        return [("recurring-5xx", "desc", 0.456, 3, last)]

    monkeypatch.setattr(det, "_query", fake_query)
    body = client.get("/mttd/detective", params={"window_days": 7}).json()
    assert body["source"] == "real"
    assert body["watch_now"][0] == {
        "service": "checkout", "incidents": 4, "last_seen": "2026-11-01T12:00:00",
        "auto": 2, "peer": 1, "customer": 1, "critical": 3,
    }
    assert body["watch_now"][1]["last_seen"] is None
    assert body["recovery"][0]["median_min"] == 61.3
    assert body["recovery"][1]["median_min"] is None
    assert body["new_candidates"] == [
        {"name": "recurring-5xx", "description": "desc", "confidence": 0.46, "hits": 3}
    ]
    assert seen == [["7"], ["7"], []]  # window applies to incidents, not to the 60-day pattern query


def test_detective_one_section_failing_keeps_real_and_empties_only_that_section(client, monkeypatch):
    def fake_query(sql, params):
        return [("checkout", 1, None, 1, 0, 0, 0)] if "COUNT(*) FILTER" in sql else None

    monkeypatch.setattr(det, "_query", fake_query)
    body = client.get("/mttd/detective").json()
    assert body["source"] == "real"
    assert len(body["watch_now"]) == 1
    assert body["recovery"] == []
    assert body["new_candidates"] == []


def test_query_returns_none_without_dsn(monkeypatch):
    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    assert det._query("SELECT 1", []) is None


def _fake_psycopg(monkeypatch, *, fail_first_n=0, rows=None):
    """Install a fake `psycopg` module; the first `fail_first_n` connects raise."""
    calls = {"connect": 0, "sql": []}

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            calls["sql"].append(sql)

        def fetchall(self):
            return rows

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return _Cur()

    def connect(dsn, connect_timeout):
        calls["connect"] += 1
        if calls["connect"] <= fail_first_n:
            raise RuntimeError("connection refused")
        return _Conn()

    mod = types.ModuleType("psycopg")
    mod.connect = connect
    monkeypatch.setitem(sys.modules, "psycopg", mod)
    return calls


def test_query_prefixes_the_configured_schema_and_falls_back_to_public(monkeypatch):
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://acme-corp@db01.prod.internal/inc")
    monkeypatch.setattr(det, "_SCHEMAS", ["ops", ""])
    calls = _fake_psycopg(monkeypatch, fail_first_n=1, rows=[("row",)])
    assert det._query("SELECT * FROM {schema}incidents", []) == [("row",)]
    assert calls["connect"] == 2
    assert calls["sql"] == ["SELECT * FROM incidents"]  # first schema failed, public schema used


def test_query_returns_none_when_every_schema_fails(monkeypatch):
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://acme-corp@db01.prod.internal/inc")
    monkeypatch.setattr(det, "_SCHEMAS", ["ops", ""])
    calls = _fake_psycopg(monkeypatch, fail_first_n=2)
    assert det._query("SELECT 1", []) is None
    assert calls["connect"] == 2


def test_query_returns_none_when_psycopg_is_not_installed(monkeypatch):
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://acme-corp@db01.prod.internal/inc")
    monkeypatch.setitem(sys.modules, "psycopg", None)  # import raises ImportError
    assert det._query("SELECT 1", []) is None
