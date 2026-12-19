#!/usr/bin/env python3
"""``ccc quiesce`` — hold new starts in one repo and list what still runs there.

A repo whose checkout is about to move (a code-root cutover) must be quiet first: no live
session or worker with its cwd in it, no file lock on a file in it, no queued start. With
an installed code-root resolver (:mod:`command_center.repo_resolver`) every one of those is
mapped to a repo id, whichever path spelling it carries:

- ``ccc quiesce <repo>`` pauses new starts there (``start-job``, ``resume-job``, the TUI
  resume, the auto-resume queue; :func:`command_center.repos.launch_cwd` refuses) and lists
  the holders; exit 0 = quiet, 1 = holders remain (re-run until 0);
- ``-l`` lists without pausing, ``-r`` releases the pause, no repo lists the paused ones.

A lock counts by the FILE's repo, so a session working from another repo that holds a lock
in this one blocks it too. Nothing here stops a running session: it only reports it.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from typing import Any

from . import config, repo_resolver, repos

EXIT_QUIET = 0
EXIT_HELD = 1
EXIT_USAGE = 2


@dataclass
class Holders:
    """What still runs in one repo (each item a small dict for the text and JSON views)."""

    repo: str
    paused: bool = False
    sessions: list[dict[str, Any]] = field(default_factory=list)
    workers: list[dict[str, Any]] = field(default_factory=list)
    locks: list[dict[str, Any]] = field(default_factory=list)
    queued: list[dict[str, Any]] = field(default_factory=list)

    def busy(self) -> bool:
        """True while anything is listed."""
        return bool(self.sessions or self.workers or self.locks or self.queued)


def _in_repo(path: str, repo: str) -> bool:
    return bool(path) and repos.repo_id(path) == repo


def collect(repo: str, adapter: Any, store: Any, queue: Any, now: int) -> Holders:
    """The holders of *repo*: live sessions and workers (by cwd), file locks (by the
    file's repo identity), queued auto-resumes and armed future jobs (by cwd)."""
    from .store import lock_identity  # pylint: disable=import-outside-toplevel

    out = Holders(repo, paused=repos.is_paused(repo))
    live = [ls for ls in adapter.discover() if ls.alive]
    cwd_of = {ls.session_id: ls.cwd for ls in live}
    for ls in live:
        if not _in_repo(ls.cwd, repo):
            continue
        item = {"session_id": ls.session_id, "pid": ls.pid, "cwd": ls.cwd, "kind": ls.kind}
        interactive = ls.kind == "interactive" and ls.entrypoint == "cli"
        (out.sessions if interactive else out.workers).append(item)
    ttl_ms = config.load_config().file_lock_ttl_sec * 1000
    for lock in store.list_file_locks(set(cwd_of), ttl_ms, now):
        if lock_identity(lock.file_path)[0] != repo and not _in_repo(lock.file_path, repo):
            continue
        holder_cwd = cwd_of.get(lock.session_id, "")
        if not holder_cwd:
            row = store.get(lock.session_id)
            holder_cwd = row.cwd if row is not None else ""
        out.locks.append(
            {
                "file": lock.file_path,
                "session_id": lock.session_id,
                "holder_cwd": holder_cwd,
                "foreign": not _in_repo(holder_cwd, repo),
            }
        )
    for sid, entry in sorted(queue.entries.items()):
        if entry.state not in ("done", "failed") and _in_repo(entry.cwd, repo):
            out.queued.append({"session_id": sid, "cwd": entry.cwd, "state": entry.state})
    for row in store.list_sessions():
        if row.draft and row.fire_at and _in_repo(row.cwd, repo):
            out.queued.append({"session_id": row.session_id, "cwd": row.cwd, "state": "armed"})
    return out


def _print(h: Holders) -> None:
    state = "paused" if h.paused else "not paused"
    print(f"repo {h.repo}: {state}, {'busy' if h.busy() else 'quiet'}")
    for title, items in (("session", h.sessions), ("worker", h.workers)):
        for item in items:
            print(f"  {title:8} {item['session_id']}  pid {item['pid']}  {item['cwd']}")
    for lock in h.locks:
        where = f"  (held from {lock['holder_cwd'] or '?'})" if lock["foreign"] else ""
        print(f"  lock     {lock['session_id']}  {lock['file']}{where}")
    for item in h.queued:
        print(f"  queued   {item['session_id']}  {item['state']}  {item['cwd']}")


def cmd_quiesce(args: argparse.Namespace) -> int:
    """``ccc quiesce [REPO] [-l] [-r] [-j]``; exit 0 quiet, 1 held, 2 usage."""
    if not args.repo:
        for paused in repos.paused_repos():
            print(paused)
        return EXIT_QUIET
    if repo_resolver.registry() is None:
        print("error: no code-root resolver/registry installed — no repo ids", file=sys.stderr)
        return EXIT_USAGE
    repo = repo_resolver.canonical_id(args.repo)
    if repo is None:
        print(f"error: unknown repo {args.repo!r}", file=sys.stderr)
        return EXIT_USAGE
    if args.release:
        changed = repos.set_paused(repo, False)
        print(f"repo {repo}: {'released' if changed else 'was not paused'}")
        return EXIT_QUIET
    if not args.list:
        repos.set_paused(repo, True)
    from . import resume  # pylint: disable=import-outside-toplevel  # startup cost
    from .adapters import ClaudeAdapter  # pylint: disable=import-outside-toplevel
    from .models import now_ms  # pylint: disable=import-outside-toplevel
    from .store import Store  # pylint: disable=import-outside-toplevel

    with Store() as store:
        holders = collect(repo, ClaudeAdapter(), store, resume.load_state(), now_ms())
    if args.json:
        print(json.dumps({**asdict(holders), "busy": holders.busy()}, indent=2))
    else:
        _print(holders)
    return EXIT_HELD if holders.busy() else EXIT_QUIET


def add_parser(sub: Any) -> None:
    """Register ``ccc quiesce``."""
    p = sub.add_parser(
        "quiesce",
        help="pause new starts in one repo and list its live sessions, locks and queued jobs",
        description=(
            "Pause new starts in REPO (a code-root registry id or alias) and list what still "
            "runs there: live sessions and workers by cwd, file locks by the file's repo, "
            "queued auto-resumes and armed future jobs. Exit 0 = quiet, 1 = holders remain, "
            "2 = unknown repo or no resolver. Without REPO: list the paused repos."
        ),
    )
    p.add_argument("repo", nargs="?", default="", help="repo id or alias")
    p.add_argument("-l", "--list", action="store_true", help="list only; do not pause")
    p.add_argument("-r", "--release", action="store_true", help="release the pause")
    p.add_argument("-j", "--json", action="store_true", help="print the holders as JSON")
    p.set_defaults(func=cmd_quiesce)
