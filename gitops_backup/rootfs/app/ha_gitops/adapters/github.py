# SPDX-License-Identifier: Apache-2.0
"""The GitHub REST calls the app makes, in one place."""

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from ha_gitops.adapters.http import HttpError, request_json

GitHubError = HttpError
MAX_PAGES = 10


@dataclass(frozen=True, slots=True)
class PullRequest:
    branch: str
    url: str
    number: str


class GitHub:
    def __init__(self, api: str, repo: str, token: str, timeout: float = 20) -> None:
        self.repo = repo
        self._base = f"{api.rstrip('/')}/repos/{repo}"
        self._timeout = timeout
        self.actions_only = False  # check runs were refused, see all_checks
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ha-gitops",
        }

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        return request_json(
            method, self._base + path, headers=self._headers, body=body, timeout=self._timeout
        )

    def open_pulls(self, base: str) -> list[dict[str, Any]]:
        found = self._call("GET", f"/pulls?state=open&base={quote(base, safe='')}&per_page=100")
        return [p for p in found if isinstance(p, dict)] if isinstance(found, list) else []

    def create_pull(self, head: str, base: str, title: str, body: str) -> PullRequest:
        made = self._call(
            "POST", "/pulls", {"title": title, "body": body, "head": head, "base": base}
        )
        if not isinstance(made, dict) or not made.get("html_url") or not made.get("number"):
            raise GitHubError(0, "unexpected answer when opening the pull request")
        return PullRequest(head, str(made["html_url"]), str(made["number"]))

    def update_pull(self, number: str, title: str, body: str) -> None:
        self._call("PATCH", f"/pulls/{int(number)}", {"title": title, "body": body})

    def close_pull(self, number: str) -> None:
        self._call("PATCH", f"/pulls/{int(number)}", {"state": "closed"})

    def merge_pull(self, number: str, method: str) -> None:
        self._call("PUT", f"/pulls/{int(number)}/merge", {"merge_method": method})

    def pull_closed(self, number: str) -> bool:
        """True only when GitHub says so: merged, or closed without merging."""
        found = self._dict(f"/pulls/{int(number)}")
        return found is not None and found.get("state") == "closed"

    def check_runs(self, ref: str) -> dict[str, Any] | None:
        return self._dict(f"/commits/{quote(ref, safe='')}/check-runs")

    def combined_status(self, ref: str) -> dict[str, Any] | None:
        return self._dict(f"/commits/{quote(ref, safe='')}/status")

    # ---- for the require_checks gate: these raise instead of returning None,
    # so "not allowed to look" is never taken for "nothing there" ------------

    def merged_pull(self, sha: str, base: str) -> dict[str, Any] | None:
        """The pull request that brought a commit into the base branch."""
        found = self._call("GET", f"/commits/{quote(sha, safe='')}/pulls?per_page=100")
        if not isinstance(found, list):
            raise GitHubError(0, "unexpected answer when looking for the pull request")
        merged = [
            p
            for p in found
            if isinstance(p, dict)
            and p.get("merged_at")
            and (p.get("base") or {}).get("ref") == base
        ]
        exact = [p for p in merged if p.get("merge_commit_sha") == sha]
        return next(iter(exact or merged), None)

    def all_checks(self, ref: str) -> list[dict[str, Any]]:
        """Every check run of a commit, or its workflow runs.

        GitHub may refuse the check runs to a fine-grained token, whatever its
        permissions; the workflow runs only need "Actions: read".
        """
        try:
            return self._all(f"/commits/{quote(ref, safe='')}/check-runs?", "check_runs")
        except GitHubError as err:
            if err.status not in (403, 404):
                raise
        self.actions_only = True
        return self._all(f"/actions/runs?head_sha={quote(ref, safe='')}&", "workflow_runs")

    def all_statuses(self, ref: str) -> list[dict[str, Any]]:
        return self._all(f"/commits/{quote(ref, safe='')}/status?", "statuses")

    def _all(self, path: str, key: str) -> list[dict[str, Any]]:
        """Every page of a list that GitHub wraps in an object."""
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            found = self._call("GET", f"{path}per_page=100&page={page}")
            part = found.get(key) if isinstance(found, dict) else None
            if not isinstance(part, list):
                raise GitHubError(0, f"unexpected answer when reading {key}")
            items += part
            if len(part) < 100:
                return items
        raise GitHubError(0, f"too many {key}")

    def _dict(self, path: str) -> dict[str, Any] | None:
        try:
            found = self._call("GET", path)
        except GitHubError as err:
            if err.status:  # GitHub answered: no data for this ref
                return None
            raise
        return found if isinstance(found, dict) else None
