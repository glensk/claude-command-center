#!/usr/bin/env python3
"""Where a stored session resumes now, or why it cannot: the folder behind every resume link.

A session keeps the folder it was recorded in, also after its repo's checkout moved. A link
or a command built from that folder must go where ``ccc resume`` goes:

- the folder is :func:`command_center.repos.launch_cwd` of the stored one (the only mapping);
- ``claude --resume <id>`` reads ``projects/<folder's slug>/<id>.jsonl`` of its account and
  nothing else, so the transcript must be found THERE (a relocated or linked project folder
  is), not merely somewhere on disk.

:class:`ResumeTargets` answers both for one listing, asking once per folder and mapping once
per repo: a listing has thousands of sessions in hundreds of folders of a few dozen repos.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import os
from dataclasses import dataclass
from typing import Any

from . import repo_resolver, repos
from .models import Session

NO_FOLDER = "no folder recorded"
FOLDER_GONE = "folder gone"
NOT_STARTED = "not started yet"
NO_CONVERSATION = "no conversation"
OTHER_FOLDER = "conversation belongs to another folder"
_HELD = {
    "paused": "repo paused",
    "fenced": "repo is being moved",
    "retired": "repo retired",
    "ambiguous": "repo location unclear",
}


@dataclass(frozen=True)
class Target:
    """*folder* as it is now (the stored one while its repo is held); *problem* is why a
    resume there cannot work, in plain words (``""``: it can)."""

    folder: str
    exists: bool
    problem: str = ""


class ResumeTargets:
    """The resume targets of one listing (build one per listing, drop it afterwards).

    *adapter* finds the transcripts; one without ``resume_folders`` / ``transcript_path``
    (a stub) leaves the transcript unchecked."""

    def __init__(self, adapter: Any = None) -> None:
        self._adapter = adapter
        self._folders: dict[str, Target] = {}
        # What launch_cwd said, by recorded checkout path and by repo id.
        self._checkouts: dict[str, str | repo_resolver.RepoHeld] = {}
        self._repos: dict[str, str | repo_resolver.RepoHeld] = {}
        self._places: dict[tuple[str, str], list[str]] = {}  # (folder, account) → project folders

    def folder(self, cwd: str) -> Target:
        """The folder recorded as *cwd*, as it is now; memoized."""
        found = self._folders.get(cwd)
        if found is None:
            found = self._folders[cwd] = self._map(cwd)
        return found

    def _map(self, cwd: str) -> Target:
        if not cwd:
            return Target("", False, NO_FOLDER)
        try:
            now = self._launch_cwd(cwd)
        except repo_resolver.RepoHeld as exc:
            return Target(cwd, os.path.isdir(cwd), _HELD.get(exc.kind, "repo on hold"))
        exists = os.path.isdir(now)
        return Target(now, exists, "" if exists else FOLDER_GONE)

    def _launch_cwd(self, cwd: str) -> str:
        """:func:`repos.launch_cwd`, asked once per repo: its other folders (sub-folders,
        worktrees, the other spelling) take the same answer plus their own tail."""
        base = cwd
        while base.count("/") > 1:
            if (known := self._checkouts.get(base)) is not None:
                return _under(known, cwd[len(base) :])
            base = base.rpartition("/")[0]
        ref = repo_resolver.lookup(cwd)
        if ref is None:  # no repo owns it: launch_cwd leaves it alone
            return cwd
        tail = f"/{ref.rel}" if ref.rel else ""
        if ref.rel is None or not cwd.endswith(tail):  # not below its checkout as spelled
            return repos.launch_cwd(cwd)
        root = cwd.removesuffix(tail)
        known = self._repos.get(ref.repo_id)
        if known is None:
            try:
                known = repos.launch_cwd(root)
            except repo_resolver.RepoHeld as exc:
                known = exc
            self._repos[ref.repo_id] = known
        self._checkouts[root] = known
        return _under(known, tail)

    def resolve(self, session: Session) -> Target:
        """Where *session* resumes: its folder now, plus the transcript check."""
        target = self.folder(session.cwd or "")
        if session.draft:
            return Target(target.folder, target.exists, NOT_STARTED)
        if target.problem:
            return target
        problem = self._transcript_problem(session, target.folder)
        return Target(target.folder, True, problem) if problem else target

    def _transcript_problem(self, session: Session, folder: str) -> str:
        sid, config_dir = session.session_id, session.config_dir or ""
        exact = hasattr(self._adapter, "resume_folders")
        if exact:
            key = (folder, config_dir)
            places = self._places.get(key)
            if places is None:
                places = self._adapter.resume_folders(folder, config_dir or None)
                self._places[key] = places
            if any(os.path.isfile(f"{place}/{sid}.jsonl") for place in places):
                return ""
        if not hasattr(self._adapter, "transcript_path"):
            return ""
        if self._adapter.transcript_path(session.cwd or "", sid, config_dir or None) is None:
            return NO_CONVERSATION
        return OTHER_FOLDER if exact else ""


def _under(known: str | repo_resolver.RepoHeld, tail: str) -> str:
    """*tail* below a mapped checkout; a held repo raises its reason again."""
    if isinstance(known, repo_resolver.RepoHeld):
        raise known
    return known + tail


__all__ = [
    "FOLDER_GONE",
    "NOT_STARTED",
    "NO_CONVERSATION",
    "NO_FOLDER",
    "OTHER_FOLDER",
    "ResumeTargets",
    "Target",
]
