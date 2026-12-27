#!/usr/bin/env python3
"""Discover the category/repo tree on disk (for the future-job repo picker).

A *future job* is created against a repo's working directory. When the user opens
the picker on a category header (or off-grid), we need the list of repos that
actually exist under ``<repo_root>/<category>/`` — this module is that lookup, kept
dependency-light so it is trivial to unit-test against a temp tree.

The tree root (``repo_root``) is resolved from the ``repo_root`` config key, then an
environment fallback (:func:`repo_root`), then ``""`` (no tree). Its immediate children are
the categories (e.g. ``home``, ``infra``, ``llms``, ``sdsc``), and each category's
immediate children are the repos. With an empty root there is no category tree and
every session falls into the catch-all ``others`` bucket.

With a code-root resolver installed (:mod:`command_center.repo_resolver`), a repo moved out
of the tree still maps to its registry id and category (:func:`category_of`,
:func:`repo_id`), the picker lists it, and :func:`launch_cwd` gives the directory a stored
cwd starts in now; ``ccc quiesce`` pauses new starts per repo id (:func:`set_paused`).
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
import shlex
import subprocess
from pathlib import Path

from . import config, repo_resolver

# Hidden / tooling dirs that live alongside real categories & repos but aren't either.
_SKIP = {".git", ".vscode", ".mypy_cache", ".ruff_cache", ".pytest_cache", "__pycache__", ".venv"}

# A path guaranteed not to be an ancestor of any real cwd, used when no ``repo_root`` is
# configured so category detection degrades cleanly to the ``others`` bucket.
_NO_ROOT = Path("/") / ".ccc-no-repo-root"


def repo_root(cfg: config.Config | None = None) -> str:
    """Resolved root of the category/repo tree, or ``""`` when there is no tree.

    Resolution: the ``repo_root`` config key → the tree's environment variable → ``""``. Pass an
    already-loaded *cfg* to avoid a config read on hot paths.
    """
    root = getattr(cfg or config.load_config(), "repo_root", "") or ""
    if root:
        return os.path.expanduser(root)
    env = os.environ.get("GIT_BASE")
    if env:
        return os.path.expanduser(env)
    return ""


def git_base() -> Path:
    """The category/repo tree root as a :class:`Path` (see :func:`repo_root`).

    An empty ``repo_root`` yields a sentinel path that is not an ancestor of any real
    cwd, so on-disk discovery returns nothing and layout mapping degrades to the
    absolute-path fallback (the ``others`` bucket).
    """
    root = repo_root()
    return Path(root) if root else _NO_ROOT


def rel_under_root(path: str, root: str) -> str | None:
    """POSIX-relative path of *path* under *root*, or ``None`` when outside/at-root/empty.

    Pure string logic (no filesystem access): *root* and *path* are compared by prefix
    so callers never need the paths to exist on disk.
    """
    if not root or not path:
        return None
    base = os.path.expanduser(root).rstrip("/")
    target = path.rstrip("/")
    if not base or target == base:
        return None
    prefix = base + "/"
    if not target.startswith(prefix):
        return None
    return target[len(prefix) :]


def category_of(path: str, root: str) -> tuple[str, str] | None:
    """``(category, leaf)`` for *path* under *root*, or ``None`` when outside the tree.

    Layout is ``<root>/<category>/<repo…>``: the first segment beneath *root* is the
    category, the remainder is the leaf (``<root>/sdsc/runai-cscs`` →
    ``("sdsc", "runai-cscs")``; a sub-folder keeps its tail →
    ``("sdsc", "runai-cscs/tickets")``; a bare category dir → ``("sdsc", "sdsc")``).
    An empty *root* (no configured tree) always returns ``None`` — the shared helper
    behind core's category grouping, colors' folder split, and the repo picker.
    """
    rel = rel_under_root(path, root)
    if rel is None:
        return resolved_category(path)
    head, sep, tail = rel.partition("/")
    if not head:
        return None
    return (head, tail if (sep and tail) else head)


def resolved_category(path: str) -> tuple[str, str] | None:
    """``(category, leaf)`` of a path outside the tree whose repo an installed resolver
    knows (:mod:`command_center.repo_resolver`): the registry's category and the repo's
    tree name plus the path's tail, so a moved checkout groups exactly as before its move.
    ``None`` without a resolver, for an unowned path or an entry with no category."""
    ref = repo_resolver.lookup(path) if path else None
    if ref is None or not ref.category:
        return None
    return (ref.category, f"{ref.name}/{ref.rel}" if ref.rel else ref.name)


def repo_id(path: str) -> str | None:
    """The resolver's id of the repo owning *path* (either layout), else ``None``."""
    return repo_resolver.repo_id(path)


def pause_dir() -> Path:
    """One file per repo id whose new starts ``ccc quiesce`` paused."""
    return config.app_home() / "repo-pause"


def paused_repos() -> list[str]:
    """The repo ids paused now (sorted)."""
    try:
        return sorted(p.name for p in pause_dir().iterdir() if not p.name.startswith("."))
    except OSError:
        return []


def is_paused(repo: str) -> bool:
    """True while ``ccc quiesce`` holds new starts in *repo* (an id)."""
    return bool(repo) and (pause_dir() / repo).exists()


def set_paused(repo: str, on: bool) -> bool:
    """Pause (*on*) or release new starts in *repo*; whether the state changed."""
    if not repo or "/" in repo or repo in (".", ".."):
        raise ValueError(f"bad repo id {repo!r}")
    marker = pause_dir() / repo
    if on:
        if marker.exists():
            return False
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("paused by ccc quiesce\n", encoding="utf-8")
        return True
    if not marker.exists():
        return False
    marker.unlink()
    return True


def launch_cwd(cwd: str) -> str:
    """The directory a start recorded at *cwd* runs in now (the stored *cwd* is never
    rewritten): the repo's checkout on this host through the resolver, else *cwd*.

    Raises :class:`repo_resolver.RepoHeld` while the repo is paused (``ccc quiesce``),
    fenced by a cutover, retired or ambiguous — a held start never falls back to the
    stored path."""
    ref = repo_resolver.lookup(cwd) if cwd else None
    if ref is not None and is_paused(ref.repo_id):
        raise repo_resolver.RepoHeld("paused", ref.repo_id, "`ccc quiesce -r` releases it")
    return repo_resolver.exec_cwd(cwd) if cwd else cwd


def _subdirs(path: Path) -> list[str]:
    """Sorted names of real sub-directories of *path* (skipping tooling/hidden dirs)."""
    try:
        entries = list(path.iterdir())
    except OSError:
        return []
    names = [p.name for p in entries if p.is_dir() and p.name not in _SKIP]
    return sorted(names)


def categories() -> list[str]:
    """The category folders on disk (``home``, ``infra``, …) plus the categories of the
    resolver's repos (a moved repo keeps its category); empty with neither."""
    found = set(_subdirs(git_base()))
    found.update(ref.category for ref in repo_resolver.entries() if ref.category)
    return sorted(found)


def repos_in(category: str) -> list[str]:
    """Repo folder names directly under ``<repo_root>/<category>/`` plus the resolver's
    repos of that category, wherever their checkout is now (sorted)."""
    found = set(_subdirs(git_base() / category))
    found.update(r.name for r in repo_resolver.entries() if r.category == category)
    return sorted(found)


def repo_path(category: str, repo: str) -> Path:
    """Absolute working directory for ``<category>/<repo>``: the checkout the resolver's
    entry names on this host, else ``<repo_root>/<category>/<repo>``."""
    for ref in repo_resolver.entries():
        if (ref.category, ref.name) == (category, repo):
            found = repo_resolver.repo_dir(ref.repo_id)
            if found is not None:
                return found
    return git_base() / category / repo


class NewRepoRefused(ValueError):
    """The checkout of a new repo cannot be named; the message says what is missing."""


def parse_repo_path(arg_string: str, cfg: config.Config | None = None) -> Path | None:
    """The repo working directory implied by ``<category> <name> …`` create args.

    The create command takes ``<category> <repo_name>`` as its first two positional
    arguments. A repo that exists already is where :func:`repo_path` says. A new one lands
    at ``<repo_root>/<category>/<name>``, or, on a host whose repos moved to a code root
    (:func:`repo_resolver.uses_code_root`), at the resolver's
    ``<code_root>/<new_repo_owner>/<name>``. Returns ``None`` when fewer than two
    positionals are present; raises :class:`NewRepoRefused` when the code-root place is
    not known (``new_repo_owner`` unset or malformed, a bad name).
    """
    positional = [token for token in shlex.split(arg_string) if not token.startswith("-")]
    if len(positional) < 2:
        return None
    category, name = positional[:2]
    path = repo_path(category, name)
    if (
        not repo_resolver.uses_code_root()
        or any((r.category, r.name) == (category, name) for r in repo_resolver.entries())
        or path.is_dir()
    ):
        return path
    owner = (cfg or config.load_config()).new_repo_owner.strip()
    if not owner:
        raise NewRepoRefused(
            f"no host and owner known for the new repo {name!r}: "
            'set new_repo_owner = "<host>/<owner>" in the config'
        )
    parts = owner.split("/")
    if len(parts) != 2 or any(part in ("", ".", "..") for part in parts):
        raise NewRepoRefused(f"new_repo_owner must be <host>/<owner>, not {owner!r}")
    if "/" in name or name in (".", ".."):
        raise NewRepoRefused(f"{name!r} is not a repo name")
    found = repo_resolver.new_repo_dir(parts[0], parts[1], name)
    if found is None:
        raise NewRepoRefused(f"the code-root resolver names no place for {owner}/{name}")
    return found


def create_repo(arg_string: str, cfg: config.Config | None = None) -> tuple[bool, str]:
    """Scaffold a repo via the ``create_repo_command`` template; return ``(ok, output)``.

    The template's ``{category}`` and ``{name}`` placeholders are filled from the first
    two positional tokens of *arg_string* and the whole command is run via the shell.
    An empty template disables the feature (``ok=False`` with an explanatory message).
    Synchronous and blocking (it may hit the network), so callers that must stay
    responsive should run it off the UI thread. ``output`` is the combined
    stdout+stderr (trimmed) for a toast.
    """
    cfg = cfg or config.load_config()
    template = cfg.create_repo_command.strip()
    if not template:
        return (False, "creating repos is disabled — set create_repo_command in the config")
    positional = [token for token in shlex.split(arg_string) if not token.startswith("-")]
    if len(positional) < 2:
        return (False, "need '<category> <name>' to create a repo")
    command = template.format(category=positional[0], name=positional[1])
    try:
        proc = subprocess.run(  # noqa: S602
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return (False, str(exc))
    return (proc.returncode == 0, (proc.stdout + proc.stderr).strip())
