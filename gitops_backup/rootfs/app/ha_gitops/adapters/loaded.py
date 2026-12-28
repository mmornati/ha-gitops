# SPDX-License-Identifier: Apache-2.0
"""What the running Home Assistant loaded when it started.

A file that only loads on start needs a restart when it differs from what was
on disk at that moment, not whenever a commit touches it: a merged backup PR
brings back changes the box already had, often from before the last restart.

When in doubt a file counts as not loaded. Asking for a restart too many is a
nuisance; missing one leaves merged changes out without a word.
"""

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from ha_gitops.adapters.git import Git
from ha_gitops.rules.apply import needs_restart

ABSENT = ""
UNKNOWN = "?"
SAME_START = 10.0  # seconds; the start time is an estimate that may move a little


@dataclass(frozen=True, slots=True)
class Loaded:
    """``files`` is path -> fingerprint, or None when nobody looked in time."""

    started: float
    files: Mapping[str, str] | None = None

    def same_start(self, started: float) -> bool:
        return abs(self.started - started) <= SAME_START


def fingerprint(path: Path) -> str:
    try:
        if path.is_symlink():
            return f"link:{path.readlink()}"
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError, NotADirectoryError:
        return ABSENT
    except OSError:
        return UNKNOWN


def _changed_at(path: Path) -> float:
    """When ``path`` last changed; for a deleted one, its closest folder left.

    ctime, because an unpacked or moved file can carry any mtime.
    """
    while not path.exists(follow_symlinks=False):
        path = path.parent
    return path.lstat().st_ctime


def snapshot(git: Git, started: float) -> dict[str, str]:
    """The files that only load on start, as Home Assistant found them.

    One that changed, or went away, after ``started`` is recorded as unknown.
    """
    files: dict[str, str] = {}
    for rel in git.records("ls-files", "-z", "--cached", "--others", "--exclude-standard"):
        if not needs_restart(rel):
            continue
        path = git.repo / rel
        seen = fingerprint(path)
        if _changed_at(path) > started:
            seen = UNKNOWN
        if seen != ABSENT:
            files[rel] = seen
    return files


def not_loaded(repo: Path, files: Mapping[str, str], paths: Iterable[str]) -> list[str]:
    """Those of ``paths`` that are not on disk as they were at the start."""
    out: list[str] = []
    for rel in paths:
        now = fingerprint(repo / rel)
        if now == UNKNOWN or now != files.get(rel, ABSENT):
            out.append(rel)
    return out
