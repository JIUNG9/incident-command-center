"""War-room participant selection: ranking, de-duplication, the cap, CODEOWNERS and git sources.

The Slack lookup is the only boundary replaced. CODEOWNERS parsing and the
committer count run against real files and a real git repository.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from vigil.war import participant_selector as ps


def _incident(service: str | None = "checkout") -> SimpleNamespace:
    return SimpleNamespace(affected_service=service)


def _commit(repo: Path, rel: str, author: str, when: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{author} {when}\n")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": f"{author}@example.com",
        "GIT_AUTHOR_DATE": when,
        "GIT_COMMITTER_NAME": author,
        "GIT_COMMITTER_EMAIL": f"{author}@example.com",
        "GIT_COMMITTER_DATE": when,
    }
    subprocess.run(["git", "-C", str(repo), "add", rel], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c"], check=True, env=env)


def _now_minus(days: int) -> str:
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+0000")


@pytest.fixture
def brain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("VIGIL_BRAIN_ROOT", str(tmp_path))
    return tmp_path


def test_codeowners_returns_handles_without_the_at_sign(brain: Path) -> None:
    (brain / "CODEOWNERS").write_text(
        "# platform\ndocs/ @docs-team\nservices/checkout/ @alice @bob  # trailing comment\n"
    )
    assert ps._codeowners_for("checkout") == ["alice", "bob"]


def test_codeowners_skips_tokens_that_are_not_handles(brain: Path) -> None:
    (brain / ".github").mkdir()
    (brain / ".github" / "CODEOWNERS").write_text("services/checkout/ ops@example.com @carol\n")
    assert ps._codeowners_for("checkout") == ["carol"]


def test_codeowners_missing_file_or_no_match_is_empty(brain: Path) -> None:
    assert ps._codeowners_for("checkout") == []
    (brain / "CODEOWNERS").write_text("services/billing/ @dave\n")
    assert ps._codeowners_for("checkout") == []


@pytest.mark.parametrize(
    ("codeowners", "expected"),
    [
        # a name that only contains the service is another service
        ("services/payments/ @payments-team\n", []),
        ("services/payments/ @payments-team\nservices/pay/ @pay-team\n", ["pay-team"]),
        ("services/pay-v2/ @v2\nservices/pay.py @file\n", []),
        # the last matching line wins
        ("services/pay/ @old\nservices/pay/ @new\n", ["new"]),
        ("services/pay/** @old\n/services/pay @new\n", ["new"]),
        ("**/pay/* @glob\n", ["glob"]),
        # a later line with no owners removes ownership
        ("services/pay/ @old\nservices/pay/\n", []),
        # a rule below the service does not take it over
        ("services/pay/ @pay-team\nservices/pay/docs/ @writers\n", ["pay-team"]),
        # but is used when nothing names the service itself
        ("services/pay/api/ @api\nservices/pay/vendor/\n", ["api"]),
        ("services/pay/ @acme-corp/pay-oncall\n", ["acme-corp/pay-oncall"]),
    ],
)
def test_codeowners_matches_whole_path_segments(
    brain: Path, codeowners: str, expected: list[str]
) -> None:
    (brain / "CODEOWNERS").write_text(codeowners)
    assert ps._codeowners_for("pay") == expected


def test_recent_committers_counts_and_ignores_old_commits(brain: Path) -> None:
    # Oldest first: `git log --since` stops at the first commit older than the cutoff.
    _commit(brain, "services/checkout/d.txt", "old-timer", _now_minus(40))
    _commit(brain, "services/checkout/c.txt", "bob", _now_minus(3))
    _commit(brain, "services/checkout/b.txt", "alice", _now_minus(2))
    _commit(brain, "services/checkout/a.txt", "alice", _now_minus(1))
    _commit(brain, "services/billing/e.txt", "carol", _now_minus(1))
    assert ps._recent_committers("checkout", days=14) == ["alice", "bob"]


def test_recent_committers_matches_whole_path_segments(brain: Path) -> None:
    _commit(brain, "services/checkout-v2/a.txt", "v2-dev", _now_minus(5))
    _commit(brain, "services/checkout-docs/a.txt", "writer", _now_minus(4))
    _commit(brain, "runbooks/checkout.md", "runbook-author", _now_minus(3))
    _commit(brain, "services/checkout/src/deep/a.txt", "alice", _now_minus(2))
    _commit(brain, "checkout/a.txt", "bob", _now_minus(1))
    _commit(brain, "owners/checkout", "carol", _now_minus(1))
    assert sorted(ps._recent_committers("checkout")) == ["alice", "bob", "carol", "runbook-author"]


@pytest.mark.parametrize("service", ["*", "check*", "checkou?", "[c]heckout", ".", "..", "services/.."])
def test_recent_committers_treats_the_service_name_literally(brain: Path, service: str) -> None:
    _commit(brain, "services/checkout/a.txt", "alice", _now_minus(1))
    assert ps._recent_committers(service) == []


def test_recent_committers_outside_a_git_repo_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIGIL_BRAIN_ROOT", str(tmp_path))
    assert ps._recent_committers("checkout") == []


def test_slack_lookup_without_a_token_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    assert ps._slack_usergroup_members("@oncall-devsecops") == []


def test_propose_ranks_oncall_then_codeowners_then_git(
    brain: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ps, "_slack_usergroup_members", lambda handle: ["zed"])
    (brain / "CODEOWNERS").write_text("services/checkout/ @alice\n")
    _commit(brain, "services/checkout/a.txt", "bob", _now_minus(1))

    got = ps.propose_participants(_incident())

    assert [(c["user"], c["source"], c["priority"]) for c in got] == [
        ("zed", "oncall", 1),
        ("alice", "codeowners", 2),
        ("bob", "git-blame", 3),
    ]
    assert got[1]["reason"] == "CODEOWNERS for checkout"


def test_propose_keeps_the_highest_priority_source_for_a_duplicate(
    brain: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ps, "_slack_usergroup_members", lambda handle: ["alice"])
    (brain / "CODEOWNERS").write_text("services/checkout/ @alice\n")
    _commit(brain, "services/checkout/a.txt", "alice", _now_minus(1))

    got = ps.propose_participants(_incident())

    assert [(c["user"], c["source"]) for c in got] == [("alice", "oncall")]


def test_propose_without_a_service_returns_only_oncall(
    brain: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ps, "_slack_usergroup_members", lambda handle: ["zed"])
    (brain / "CODEOWNERS").write_text("services/checkout/ @alice\n")

    got = ps.propose_participants(_incident(service=None))

    assert [c["user"] for c in got] == ["zed"]


def test_propose_caps_the_list_at_eight(brain: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ps, "_slack_usergroup_members", lambda handle: [f"oncall{i}" for i in range(6)]
    )
    (brain / "CODEOWNERS").write_text(
        "services/checkout/ " + " ".join(f"@owner{i}" for i in range(6)) + "\n"
    )

    got = ps.propose_participants(_incident())

    assert len(got) == 8
    assert [c["user"] for c in got[:6]] == [f"oncall{i}" for i in range(6)]
    assert [c["user"] for c in got[6:]] == ["owner0", "owner1"]


def test_propose_reads_the_oncall_group_from_the_environment(
    brain: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(ps, "_slack_usergroup_members", lambda handle: seen.append(handle) or [])
    monkeypatch.setenv("ONCALL_USER_GROUP", "@oncall-payments")

    ps.propose_participants(_incident(service=None))

    assert seen == ["@oncall-payments"]
