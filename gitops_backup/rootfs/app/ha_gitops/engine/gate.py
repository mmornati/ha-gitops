# SPDX-License-Identifier: Apache-2.0
"""``require_checks``: merged changes come down only once their CI passed."""

from typing import Any

from ha_gitops.adapters.github import GitHubError
from ha_gitops.engine.context import RunContext, Waiting
from ha_gitops.rules.checks import summarize_checks

# GitHub needs a moment to register the checks of a commit that was just
# pushed: until then, "no checks" means "not yet".
SETTLE_SECONDS = 600
REASONS = {
    "failure": "its checks failed",
    "pending": "its checks are still running",
    "none": "it has no checks",
}


def held_upstream(ctx: RunContext, commit: str) -> Waiting | None:
    """Why ``commit``, the tip of the base branch, must not come down yet.

    Only the tip is looked at: it is what the box would run, and a fix merged
    on top of a broken commit has to be able to get through. CI often runs on
    pull requests only, so the checks are those of the commit itself plus
    those of the pull request that brought it in. Anything but a clear pass
    holds the commit back.
    """
    url = f"https://github.com/{ctx.settings.github_repo}/commit/{commit}"
    try:
        pull = ctx.github.merged_pull(commit, ctx.settings.base_branch)
        refs = [commit]
        if pull is not None:
            url = str(pull.get("html_url") or url)
            head = (pull.get("head") or {}).get("sha")
            if not head:
                raise GitHubError(0, "the pull request has no head commit")
            if head != commit:
                refs.append(str(head))
        runs: list[dict[str, Any]] = []
        statuses: list[dict[str, Any]] = []
        for ref in refs:
            runs += ctx.github.all_checks(ref)
            statuses += ctx.github.all_statuses(ref)
    except GitHubError as err:
        reason = f"its checks could not be read ({err})"
        if err.status in (401, 403, 404):
            reason += "; the token needs Actions and Commit statuses: read-only"
        return Waiting(commit, "unknown", reason, url)
    if ctx.github.actions_only:
        ctx.log(
            "GitHub refused the check runs to this token: only GitHub Actions runs and commit "
            "statuses were looked at"
        )
    checks = summarize_checks({"check_runs": runs}, {"statuses": statuses})
    if checks == "success":
        ctx.log(f"Checks passed for {commit[:7]}")
        return None
    if checks == "none":
        age = ctx.now().timestamp() - int(ctx.git.out("log", "-1", "--format=%ct", commit))
        if age < SETTLE_SECONDS:
            checks = "pending"
    return Waiting(commit, checks, REASONS[checks], url)


def report_waiting(ctx: RunContext, waiting: Waiting) -> None:
    """Logs it, and tells the user once per commit and result."""
    short = waiting.commit[:7]
    ctx.log(f"⏸ Not pulling {short}: {waiting.reason}")
    told = f"{waiting.commit} {waiting.checks}"
    if waiting.checks == "pending" or ctx.state.held_head() == told:
        return
    ctx.state.set_held_head(told)
    ctx.hass.notify(
        "HA GitOps: merged changes held back",
        f"Commit {short} was merged but NOT pulled to the box: {waiting.reason}. "
        "Home Assistant keeps running the previous configuration. Fix it in another PR, or "
        f"run the checks again; the app keeps looking.\n\n{waiting.url}",
    )
    ctx.hass.fire_event(
        "error",
        {
            "reason": "checks_not_passed",
            "checks": waiting.checks,
            "commit": waiting.commit,
            "url": waiting.url,
        },
    )


def waiting_status(ctx: RunContext, waiting: Waiting) -> None:
    """Checks that are running are the normal course of things, not a warning."""
    state = "success" if waiting.checks == "pending" else "warning"
    ctx.status(state, f"checks_{waiting.checks}", waiting.commit[:7])
