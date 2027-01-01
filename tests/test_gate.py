# SPDX-License-Identifier: Apache-2.0
"""``require_checks``: what comes down to the box, and what does not."""

from datetime import datetime, timedelta
from typing import Any

import pytest
from ha_gitops.adapters.github import GitHub, GitHubError

from tests.conftest import REPO, Box, FakeApi

OLD, NEW = "[]\n", "[{alias: new}]\n"


def check(conclusion: str | None) -> dict[str, Any]:
    return {"status": "completed" if conclusion else "in_progress", "conclusion": conclusion}


PASSED, FAILED, RUNNING = check("success"), check("failure"), check(None)


@pytest.fixture
def gated(abox: Box) -> Box:
    abox.options["require_checks"] = True
    return abox


def merged(api: FakeApi, sha: str, head: str = "f" * 40, **extra: Any) -> dict[str, Any]:
    pull = {
        "html_url": "https://example/pr/7",
        "merged_at": "2026-01-01T00:00:00Z",
        "merge_commit_sha": sha,
        "head": {"sha": head},
        "base": {"ref": "main"},
        **extra,
    }
    api.commit_pulls = [pull]
    return pull


def merge_pr(box: Box, api: FakeApi, content: str = NEW) -> tuple[str, str]:
    """A PR merged with a merge commit; returns (merge commit, PR head)."""
    box.dgit("pull", "-q", "origin", "main")
    box.dgit("checkout", "-q", "-B", "feature")
    (box.dev / "automations.yaml").write_text(content)
    box.dgit("commit", "-qam", "feature")
    head = box.dgit("rev-parse", "HEAD")
    box.dgit("checkout", "-q", "main")
    box.dgit("merge", "-q", "--no-ff", "-m", "Merge pull request", "feature")
    box.dgit("push", "-q", "origin", "main")
    sha = box.dgit("rev-parse", "HEAD")
    merged(api, sha, head)
    return sha, head


def held(box: Box) -> None:
    """Nothing reached the disk, and nothing was applied."""
    assert box.read("automations.yaml") == OLD
    assert box.git("rev-parse", "HEAD") != box.ogit("rev-parse", "main")
    assert box.api is not None
    assert box.api.count("POST", "services/automation/reload") == 0


def pulled(box: Box) -> None:
    assert box.read("automations.yaml") == NEW
    assert box.git("rev-parse", "HEAD") == box.ogit("rev-parse", "main")
    assert box.api is not None
    assert box.api.count("POST", "services/automation/reload") == 1
    assert box.status()["waiting"] is None


def test_off_by_default_and_github_is_not_asked(abox: Box, api: FakeApi) -> None:
    sha, head = merge_pr(abox, api)
    api.runs_of[head] = [FAILED]
    abox.run("sync")
    pulled(abox)
    assert api.count("GET", sha) == 0


def test_green_pull_request_checks_let_the_merge_commit_through(gated: Box, api: FakeApi) -> None:
    """CI ran on the pull request only: the merge commit itself has no check."""
    _, head = merge_pr(gated, api)
    api.runs_of[head] = [PASSED, check("skipped")]
    gated.run("sync")
    pulled(gated)
    assert gated.line().startswith("success:synced")


def test_running_checks_wait_quietly_then_the_change_comes_down(gated: Box, api: FakeApi) -> None:
    sha, head = merge_pr(gated, api)
    api.runs_of[head] = [PASSED, RUNNING]
    assert gated.run("sync") == 0
    held(gated)
    assert gated.line() == f"success:checks_pending:{sha[:7]}"
    assert gated.status()["waiting"]["checks"] == "pending"
    assert api.count("POST", "persistent_notification") == 0
    api.runs_of[head] = [PASSED, PASSED]
    gated.run("sync")
    pulled(gated)


def test_failed_checks_hold_the_change_back_and_are_told_once(gated: Box, api: FakeApi) -> None:
    sha, head = merge_pr(gated, api)
    api.runs_of[head] = [PASSED, FAILED]
    for _ in range(3):
        assert gated.run("sync") == 0
        held(gated)
    assert gated.line() == f"warning:checks_failure:{sha[:7]}"
    assert gated.status()["waiting"]["url"] == "https://example/pr/7"
    notes = api.bodies("POST", "persistent_notification")
    assert len(notes) == 1
    assert "checks failed" in notes[0]["message"]
    events = api.bodies("POST", "events/ha_gitops_error")
    assert [e["checks"] for e in events] == ["failure"]
    # Somebody runs them again on GitHub
    api.runs_of[head] = [PASSED, PASSED]
    gated.run("sync")
    pulled(gated)


def test_a_fix_on_top_of_a_broken_commit_gets_both_through(gated: Box, api: FakeApi) -> None:
    _, bad = merge_pr(gated, api, "broken\n")
    api.runs_of[bad] = [FAILED]
    gated.run("sync")
    held(gated)
    _, good = merge_pr(gated, api)
    api.runs_of[good] = [PASSED]
    gated.run("sync")
    pulled(gated)


def test_a_failure_on_the_commit_itself_counts_too(gated: Box, api: FakeApi) -> None:
    sha, head = merge_pr(gated, api)
    api.runs_of = {sha: [FAILED], head: [PASSED]}
    gated.run("sync")
    held(gated)
    # ...and an unrelated green run on it does not stand in for the PR's
    api.runs_of = {sha: [PASSED], head: [FAILED]}
    gated.run("sync")
    held(gated)


def test_a_red_commit_status_counts(gated: Box, api: FakeApi) -> None:
    _, head = merge_pr(gated, api)
    api.runs_of[head] = [PASSED]
    api.statuses = {"statuses": [{"state": "error"}]}
    gated.run("sync")
    held(gated)


def test_a_direct_push_is_judged_on_its_own_checks(gated: Box, api: FakeApi) -> None:
    sha = gated.dev_push("automations.yaml", NEW)
    # Neither an open PR nor one into another branch brought it in
    merged(api, sha, merged_at=None)
    api.commit_pulls.append({**merged(api, sha), "base": {"ref": "other"}})
    api.commit_pulls[0]["merged_at"] = None
    api.runs_of = {"f" * 40: [PASSED]}
    gated.run("sync")
    held(gated)
    api.runs_of[sha] = [PASSED]
    gated.run("sync")
    pulled(gated)


def test_no_checks_waits_a_little_and_then_says_so(gated: Box, api: FakeApi) -> None:
    sha = gated.dev_push("automations.yaml", NEW)
    gated.clock = datetime.now()
    gated.run("sync")
    held(gated)
    assert gated.line() == f"success:checks_pending:{sha[:7]}"
    gated.clock += timedelta(minutes=15)
    gated.run("sync")
    held(gated)
    assert gated.line() == f"warning:checks_none:{sha[:7]}"
    assert api.count("POST", "persistent_notification") == 1


@pytest.mark.parametrize("refused", ["/check-runs", "/status", "/pulls?per_page"])
def test_github_down_is_not_a_pass(gated: Box, api: FakeApi, refused: str) -> None:
    sha, head = merge_pr(gated, api)
    api.runs_of[head] = [PASSED]
    api.fail = {refused}
    gated.run("sync")
    held(gated)
    assert gated.line() == f"warning:checks_unknown:{sha[:7]}"
    assert "token" not in gated.status()["waiting"]["reason"]
    api.fail = set()
    gated.run("sync")
    pulled(gated)


def test_a_token_that_may_not_read_check_runs_uses_the_workflow_runs(
    gated: Box, api: FakeApi
) -> None:
    _, head = merge_pr(gated, api)
    api.deny = {"/check-runs"}
    api.workflow_runs = [{**FAILED, "head_sha": head}]
    gated.run("sync")
    held(gated)
    api.workflow_runs = [{**PASSED, "head_sha": head}]
    gated.run("sync")
    pulled(gated)
    assert "only GitHub Actions runs" in gated.log()


@pytest.mark.parametrize("denied", [{"/check-runs", "/actions/"}, {"/status"}])
def test_a_token_without_the_permission_is_told_what_it_needs(
    gated: Box, api: FakeApi, denied: set[str]
) -> None:
    _, head = merge_pr(gated, api)
    api.runs_of[head] = [PASSED]
    api.deny = denied
    gated.run("sync")
    held(gated)
    assert "Actions and Commit statuses" in gated.status()["waiting"]["reason"]


def test_local_edits_are_still_backed_up_while_a_change_waits(gated: Box, api: FakeApi) -> None:
    sha, head = merge_pr(gated, api)
    api.runs_of[head] = [FAILED]
    gated.run()
    assert gated.line() == f"warning:checks_failure:{sha[:7]}"
    gated.write("scripts.yaml", "a: 1\n")
    api.pulls = []
    gated.run()
    held(gated)
    assert gated.line().startswith("success:pr_created")
    assert gated.status()["waiting"]["commit"] == sha
    assert len(gated.remote_branches()) == 1
    # A run that does not look keeps what is known
    gated.run("revert", REVERT_SHA="nope")
    assert gated.status()["waiting"]["commit"] == sha
    api.runs_of[head] = [PASSED]
    gated.run()
    pulled(gated)
    assert gated.read("scripts.yaml") == "a: 1\n"
    gated.settled()


def test_a_commit_merged_after_the_look_is_not_pulled(
    gated: Box, api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha, head = merge_pr(gated, api)
    api.runs_of[head] = [PASSED]
    look = GitHub.all_statuses

    def merge_meanwhile(self: GitHub, ref: str) -> list[dict[str, Any]]:
        monkeypatch.undo()
        gated.dev_push("automations.yaml", "unchecked\n")
        return look(self, ref)

    monkeypatch.setattr(GitHub, "all_statuses", merge_meanwhile)
    gated.run("sync")
    assert gated.git("rev-parse", "HEAD") == sha
    assert gated.read("automations.yaml") == NEW


def test_a_remote_that_cannot_be_fetched_is_an_error(gated: Box) -> None:
    gated.origin.rename(gated.root / "gone.git")
    assert gated.run("sync") == 1
    assert gated.status()["detail"] == "pull_rebase_failed"


def test_up_to_date_asks_github_nothing(gated: Box, api: FakeApi) -> None:
    gated.run("sync")
    assert gated.line().startswith("success:up_to_date")
    assert api.count("GET", "/commits/") == 0


@pytest.mark.parametrize("required", [False, True])
def test_a_base_branch_that_was_rolled_back_is_followed(
    abox: Box, api: FakeApi, required: bool
) -> None:
    abox.options["require_checks"] = required
    good = abox.dgit("rev-parse", "HEAD")
    bad = abox.dev_push("automations.yaml", NEW)
    api.runs_of = {good: [FAILED], bad: [PASSED]}
    abox.run("sync")
    pulled(abox)
    abox.dgit("reset", "-q", "--hard", good)
    abox.dgit("push", "-q", "--force", "origin", "main")
    if required:
        abox.run("sync")
        assert abox.git("rev-parse", "HEAD") == bad
        assert abox.status()["waiting"]["commit"] == good
        api.runs_of[good] = [PASSED]
    abox.run("sync")
    assert abox.git("rev-parse", "HEAD") == good
    assert abox.read("automations.yaml") == OLD


def test_every_page_is_read_and_odd_answers_are_errors(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = GitHub(f"{api.url}/gh", REPO, "t")
    pages = [[PASSED] * 100, [FAILED]]
    monkeypatch.setattr(hub, "_call", lambda *_a: {"check_runs": pages.pop(0)})
    assert FAILED in hub.all_checks("abc")
    monkeypatch.setattr(hub, "_call", lambda *_a: {"check_runs": [PASSED] * 100})
    with pytest.raises(GitHubError, match="too many"):
        hub.all_checks("abc")
    monkeypatch.setattr(hub, "_call", lambda *_a: {})
    with pytest.raises(GitHubError, match="unexpected"):
        hub.all_checks("abc")
    with pytest.raises(GitHubError, match="unexpected"):
        hub.merged_pull("abc", "main")


def test_a_pull_request_without_a_head_is_not_a_pass(gated: Box, api: FakeApi) -> None:
    sha = gated.dev_push("automations.yaml", NEW)
    merged(api, sha, head="")
    api.runs_of[sha] = [PASSED]
    gated.run("sync")
    held(gated)
