#!/usr/bin/env python3
"""ccc's one adapter to an installed code-root resolver (optional; absent = no change).

A host may move its repo checkouts from the ``<repo_root>/<category>/<name>`` tree to a
second layout (``<code_root>/<host>/<owner>/<repo>``), one repo at a time. A resolver
module installed at ``~/.local/lib/coderoot/coderoot.py`` reads that host's registry, where
every repo carries its state (``legacy``: the tree path, ``moved``: the code-root path). This
module only LOADS it; the routing rules live in the resolver. Without it (no file, another
API version, no or an unreadable registry) every answer is ``None`` and ccc keeps its
``repo_root`` behaviour exactly.

- :func:`lookup` names the repo owning a path in either layout (:class:`RepoRef`: its id,
  dashboard category and the path's tail below the checkout);
- :func:`exec_cwd` gives the directory a launch runs in now (the checkout the repo's state
  names, plus the tail); an ambiguous, retired or fenced repo raises :class:`RepoHeld`;
- :func:`entries` lists the operational repos (the future-job picker).

Stored paths (``sessions.cwd``, transcript paths) are never rewritten: callers resolve at
the call site. ``CCC_CODEROOT_MODULE`` names another resolver file and
``CCC_CODEROOT_REGISTRY`` another registry file (empty: none); tests set both and call
:func:`reset`.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

MODULE_ENV = "CCC_CODEROOT_MODULE"
REGISTRY_ENV = "CCC_CODEROOT_REGISTRY"
#: The resolver API this adapter was written against (``coderoot.__version__``).
API_VERSION = "1"

_MODULES: dict[str, ModuleType | None] = {}
_LOAD_ERRORS = (ImportError, OSError, SyntaxError, ValueError, AttributeError, NameError)
_LOOKUPS: dict[str, RepoRef | None] = {}
_LOOKUP_REG: list[Any] = []  # the registry object _LOOKUPS answers for
_LOOKUP_CAP = 4096


@dataclass(frozen=True)
class RepoRef:
    """The repo owning a path: manifest id, dashboard category and leaf, and the tail."""

    repo_id: str
    category: str  # "" when the entry names none
    name: str  # the leaf under the category (the legacy name, else the repo name)
    rel: str | None  # the path below its checkout ("" at the top); None: a detached worktree


class RepoHeld(Exception):
    """A launch into this repo must wait (``kind``: ambiguous, retired, fenced, paused)."""

    def __init__(self, kind: str, repo: str, detail: str = "") -> None:
        self.kind = kind
        self.repo_id = repo
        super().__init__(f"repo {repo} is {kind}" + (f": {detail}" if detail else ""))


def reset() -> None:
    """Forget the loaded resolver (tests switch it through the environment)."""
    _MODULES.clear()
    _LOOKUPS.clear()


def module_path() -> Path | None:
    """The resolver file: ``CCC_CODEROOT_MODULE`` (empty: none), else the installed one."""
    override = os.environ.get(MODULE_ENV)
    if override is not None:
        return Path(override).expanduser() if override else None
    return Path.home() / ".local" / "lib" / "coderoot" / "coderoot.py"


def module() -> ModuleType | None:
    """The resolver module, loaded once per file; None when absent, broken or of another
    API version."""
    path = module_path()
    if path is None:
        return None
    key = str(path)
    if key not in _MODULES:
        _MODULES[key] = _load(path)
    return _MODULES[key]


def _load(path: Path) -> ModuleType | None:
    if not path.is_file():
        return None
    name = f"_ccc_coderoot_{len(_MODULES)}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        return None
    found = importlib.util.module_from_spec(spec)
    sys.modules[name] = found  # dataclasses look their module up while the file runs
    try:
        spec.loader.exec_module(found)
    except _LOAD_ERRORS:
        sys.modules.pop(name, None)
        return None
    if str(getattr(found, "__version__", "")) != API_VERSION:
        return None
    return found


def registry() -> Any | None:
    """This host's registry (the resolver's cached object), or None."""
    cr = module()
    return None if cr is None else _registry(cr)


def _registry(cr: ModuleType) -> Any | None:
    override = os.environ.get(REGISTRY_ENV)
    if override is not None and not override:
        return None
    try:
        return cr.registry(Path(override).expanduser() if override else None)
    except cr.CodeRootError:
        return None


def _resolver() -> tuple[ModuleType, Any] | None:
    cr = module()
    reg = _registry(cr) if cr is not None else None
    return None if cr is None or reg is None else (cr, reg)


def _real(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _tail(path: Path, entry: dict[str, Any], cr: ModuleType, reg: Any) -> str | None:
    """`path` below the entry's legacy or code-root checkout, else None."""
    bases = []
    if entry.get("legacy"):
        bases.append(Path(reg.legacy_base) / str(entry["legacy"]))
    if all(entry.get(k) for k in ("host", "owner", "repo")):
        bases.append(Path(cr.code_dir(entry, Path(reg.root))))
    for base in bases:
        for spelled in (base, _real(base)):
            if path.is_relative_to(spelled):
                rel = path.relative_to(spelled).as_posix()
                return "" if rel == "." else rel
    return None


def lookup(path: str | Path | None) -> RepoRef | None:
    """The repo owning `path` (``~`` expanded) in either layout, else None (also when no
    resolver or registry is installed). Pure path logic: no git call; memoised per
    registry version, so the dashboard's per-row grouping stays cheap."""
    found = _resolver()
    if not path or found is None:
        return None
    if _LOOKUP_REG and _LOOKUP_REG[0] is not found[1] or len(_LOOKUPS) > _LOOKUP_CAP:
        _LOOKUPS.clear()  # another registry version (or a full memo): start over
    _LOOKUP_REG[:] = [found[1]]
    key = str(path)
    if key not in _LOOKUPS:
        _LOOKUPS[key] = _lookup(found[0], found[1], Path(path).expanduser().absolute())
    return _LOOKUPS[key]


def _lookup(cr: ModuleType, reg: Any, p: Path) -> RepoRef | None:
    try:
        entry = cr.entry_for_path(reg, p, follow_git=False)
    except (cr.CodeRootError, OSError, ValueError):
        return None
    if not isinstance(entry, dict):
        return None
    legacy = str(entry.get("legacy") or "")
    category = str(entry.get("category") or legacy.partition("/")[0])
    name = legacy.partition("/")[2] or str(entry.get("repo") or entry["id"])
    rel = _tail(p, entry, cr, reg)
    if rel is None:
        rel = _tail(_real(p), entry, cr, reg)
    return RepoRef(str(entry["id"]), category, name, rel)


def repo_id(path: str | Path | None) -> str | None:
    """The id of the repo owning `path`, else None."""
    ref = lookup(path)
    return ref.repo_id if ref else None


def canonical_id(key: str) -> str | None:
    """The manifest id a name (id, alias, legacy key) or path stands for, else None."""
    found = _resolver()
    if found is None or not key:
        return None
    cr, reg = found
    try:
        return str(cr.canonical_id(key, reg))
    except (cr.CodeRootError, OSError, ValueError):
        return None


def fenced(repo: str) -> bool:
    """True while a cutover unit holds the repo's fence (never without a resolver)."""
    found = _resolver()
    if found is None:
        return False
    cr, reg = found
    try:
        return bool(cr.fenced(repo, reg))
    except (cr.CodeRootError, OSError, ValueError):
        return False


def exec_cwd(cwd: str) -> str:
    """The directory a launch recorded at `cwd` runs in now: the checkout the repo's state
    names on this host plus `cwd`'s tail below it; `cwd` itself for a path no repo owns.

    Raises :class:`RepoHeld` for an ambiguous or retired repo, or one under a cutover fence.
    """
    ref = lookup(cwd)
    found = _resolver()
    if ref is None or found is None:
        return cwd
    cr, reg = found
    if fenced(ref.repo_id):
        raise RepoHeld("fenced", ref.repo_id, "a cutover holds it")
    try:
        target = Path(cr.repo_dir(ref.repo_id, reg, check=False))
    except cr.CodeRootError as exc:
        raise RepoHeld(str(getattr(exc, "kind", "error")), ref.repo_id, str(exc)) from exc
    if ref.rel is None:  # a worktree outside both checkouts stays where it is
        return cwd
    return str(target / ref.rel) if ref.rel else str(target)


def entries() -> list[RepoRef]:
    """Every operational repo of the registry (no retired ones), sorted by id."""
    found = _resolver()
    if found is None:
        return []
    out = []
    for entry in found[1].repos.values():
        legacy = str(entry.get("legacy") or "")
        out.append(
            RepoRef(
                str(entry["id"]),
                str(entry.get("category") or legacy.partition("/")[0]),
                legacy.partition("/")[2] or str(entry.get("repo") or entry["id"]),
                "",
            )
        )
    return sorted(out, key=lambda ref: ref.repo_id)


def repo_dir(repo: str) -> Path | None:
    """The checkout the repo's state names (not checked on disk), else None."""
    found = _resolver()
    if found is None:
        return None
    cr, reg = found
    try:
        return Path(cr.repo_dir(repo, reg, check=False))
    except (cr.CodeRootError, OSError, ValueError):
        return None


def uses_code_root() -> bool:
    """True when at least one repo of this host's registry has moved to the code root; a
    host whose repos are all still in the tree (or without a resolver) is a plain tree."""
    found = _resolver()
    return found is not None and any(
        entry.get("state", "moved") == "moved" for entry in found[1].repos.values()
    )


def new_repo_dir(host: str, owner: str, repo: str) -> Path | None:
    """Where the resolver puts the checkout of a repo it does not list yet, else None."""
    found = _resolver()
    if found is None:
        return None
    cr, reg = found
    try:
        return Path(cr.code_dir({"host": host, "owner": owner, "repo": repo}, Path(reg.root)))
    except (cr.CodeRootError, OSError, ValueError):
        return None


__all__ = [
    "API_VERSION",
    "MODULE_ENV",
    "REGISTRY_ENV",
    "RepoHeld",
    "RepoRef",
    "canonical_id",
    "entries",
    "exec_cwd",
    "fenced",
    "lookup",
    "module",
    "new_repo_dir",
    "registry",
    "repo_dir",
    "repo_id",
    "reset",
    "uses_code_root",
]
