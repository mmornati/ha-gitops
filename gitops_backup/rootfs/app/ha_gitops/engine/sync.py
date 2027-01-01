# SPDX-License-Identifier: Apache-2.0
"""Brings merged changes down to /config and applies them, keeping local drift."""

from dataclasses import dataclass

from ha_gitops.adapters.git import GitError
from ha_gitops.engine import stash
from ha_gitops.engine.apply import apply_changes
from ha_gitops.engine.context import RunContext
from ha_gitops.engine.gate import held_upstream, report_waiting
from ha_gitops.engine.revert import revert_invalid_pull


@dataclass(frozen=True, slots=True)
class Synced:
    pre: str
    post: str
    conflict: bool = False
    conflict_detail: str = ""


def _pull_failed(ctx: RunContext) -> None:
    ctx.status("error", "pull_rebase_failed", f"resolve manually in {ctx.settings.config_dir}")
    ctx.hass.fire_event("error", {"reason": "pull_rebase_failed"})


def _fork_point(ctx: RunContext) -> str:
    """The last commit of HEAD that was on the base branch, rewritten or not."""
    base = f"refs/remotes/origin/{ctx.settings.base_branch}"
    return ctx.git.out("merge-base", "--fork-point", base, "HEAD", check=False)


def _up_to_date(ctx: RunContext, tip: str) -> bool:
    """HEAD has the tip, and not because a force-push took commits back."""
    fork = _fork_point(ctx)
    return ctx.git.ok("merge-base", "--is-ancestor", tip, "HEAD") and (
        not fork or ctx.git.ok("merge-base", "--is-ancestor", fork, tip)
    )


def _pull_command(ctx: RunContext, checked: str) -> list[str]:
    """Brings down exactly the commit whose checks were read, if there is one.

    A plain pull would fetch again, and could bring down a commit merged in
    the meantime. Like ``pull --rebase`` it starts at the fork point, so
    commits that a force-push took out of the base branch are not kept.
    """
    base = ctx.settings.base_branch
    if not checked:
        return ["pull", "-q", "--rebase", "origin", base]
    fork = _fork_point(ctx)
    return ["rebase", "-q", "--onto", checked, fork] if fork else ["rebase", "-q", checked]


def sync_upstream(ctx: RunContext) -> Synced | None:
    """Stash local drift, ``pull --rebase``, put the drift back.

    None when the pull failed: the status is already written and /config is
    as it was.
    """
    git, settings = ctx.git, ctx.settings
    checked = ""
    if settings.require_checks:
        if not git.ok("fetch", "-q", "origin", settings.base_branch):
            _pull_failed(ctx)
            return None
        ctx.report.looked = True
        checked = git.out("rev-parse", "FETCH_HEAD")
        pre = git.out("rev-parse", "HEAD")
        if _up_to_date(ctx, checked):
            return Synced(pre, pre)
        waiting = held_upstream(ctx, checked)
        if waiting is not None:
            # /config is not touched: a restart loads what ran before
            ctx.report.waiting = waiting
            report_waiting(ctx, waiting)
            return Synced(pre, pre)
    ctx.report.looked = True
    stash_sha = ""
    if git.out("status", "--porcelain"):
        git.run("stash", "-q", "--include-untracked")
        stash_sha = git.out("rev-parse", "refs/stash")
    pre = git.out("rev-parse", "HEAD")
    if not git.ok(*_pull_command(ctx, checked)):
        git.run("rebase", "--abort", check=False)
        if stash_sha:
            git.run("stash", "pop", "-q", check=False)
        _pull_failed(ctx)
        return None
    post = git.out("rev-parse", "HEAD")

    conflict, detail = False, "kept live config where conflicting"
    if stash_sha and not git.ok("stash", "pop", "-q"):
        try:
            diverged = stash.reconcile(git, stash_sha)
        except GitError, OSError:
            git.run("reset", "-q", check=False)
            conflict = True
            detail = "could not restore every live file, see git stash list"
            ctx.log(f"⚠ warning:stash_conflict — {detail} ({stash_sha[:7]})")
        else:
            # Unstage everything: an unmerged index blocks the next run's
            # stash, and the kept live files must be plain drift for the backup.
            git.run("reset", "-q")
            git.run("stash", "drop", "-q", check=False)
            if diverged:
                conflict = True
                ctx.log(f"⚠ warning:stash_conflict — {detail}")
            else:
                ctx.log("Stash pop failed, but no live file differs from upstream; no conflict")
    return Synced(pre, post, conflict, detail)


def apply_pulled(ctx: RunContext, synced: Synced) -> None:
    """Applies what came down to the running Home Assistant.

    The range starts at the last commit that was applied, not at this run's
    pull: a dry run (or a run that failed the config check) pulls without
    applying, and the next real run must still apply those changes.
    """
    state, settings = ctx.state, ctx.settings
    applied_from = state.applied_head()
    if not applied_from or not ctx.git.ok("merge-base", "--is-ancestor", applied_from, synced.post):
        # First run, or history was rewritten: start from this pull
        applied_from = synced.pre
        state.set_applied_head(synced.pre)
    if settings.dry_run or applied_from == synced.post:
        return
    ctx.log(
        f"Upstream sync: {applied_from[:7]} → {synced.post[:7]} — applying "
        f"({settings.apply_after_pull})"
    )
    if synced.pre != synced.post:
        ctx.hass.fire_event("pulled", {"from": synced.pre, "to": synced.post})
    if apply_changes(ctx, applied_from, synced.post):
        state.set_applied_head(synced.post)
        state.set_invalid_head(None)
    elif state.invalid_head() != synced.post:
        state.set_invalid_head(synced.post)
        if settings.on_invalid_config == "revert_pr":
            revert_invalid_pull(ctx, applied_from, synced.post)
