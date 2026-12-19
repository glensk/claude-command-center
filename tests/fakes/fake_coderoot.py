"""A stand-in for an installed code-root resolver (API version 1), the subset ccc loads.

Loaded by path through ``CCC_CODEROOT_MODULE`` (:mod:`tests.coderootstub`); it reads a
registry JSON (``root``, ``legacyBase``, ``repos``: id -> host/owner/repo, legacy key,
category, state) and routes by the entry's state, like the real one: ``legacy`` = the
tree path, ``moved`` = ``<root>/<host>/<owner>/<repo>``; ``fence/<id>`` beside the
registry marks a fenced repo.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__version__ = "1"


class CodeRootError(LookupError):
    """A key or path the registry cannot route."""

    kind = "error"

    def __init__(self, key: object, detail: str = "") -> None:
        self.key = str(key)
        super().__init__(f"{self.kind}: {key}" + (f": {detail}" if detail else ""))


class RegistryError(CodeRootError):
    kind = "registry"


class UnknownRepo(CodeRootError):
    kind = "unknown"


class AmbiguousRepo(CodeRootError):
    kind = "ambiguous"


@dataclass
class Registry:
    path: Path
    root: Path
    legacy_base: Path
    repos: dict[str, dict[str, Any]]


def registry(path: Path | None = None) -> Registry:
    if path is None or not path.is_file():
        raise RegistryError(path, "no registry")
    data = json.loads(path.read_text(encoding="utf-8"))
    return Registry(path, Path(data["root"]), Path(data["legacyBase"]), data["repos"])


def code_dir(entry: dict[str, Any], root: Path) -> Path:
    return root / entry["host"] / entry["owner"] / entry["repo"]


def _real(path: Path) -> Path:
    return Path(os.path.realpath(path))


def entry_for_path(reg: Registry, path: Path, *, follow_git: bool = True) -> dict[str, Any] | None:
    del follow_git  # the fake never asks git
    p = _real(path)
    found = []
    for entry in reg.repos.values():
        for base in (reg.legacy_base / entry["legacy"], code_dir(entry, reg.root)):
            if p.is_relative_to(_real(base)):
                found.append(entry)
                break
    if len(found) > 1:
        raise AmbiguousRepo(path, "several entries")
    return found[0] if found else None


def _entry(key: str, reg: Registry) -> dict[str, Any]:
    for entry in reg.repos.values():
        if key in (entry["id"], entry["legacy"], *entry.get("aliases", [])):
            return entry
    hit = entry_for_path(reg, Path(key)) if key.startswith("/") else None
    if hit is None:
        raise UnknownRepo(key, "no manifest entry")
    return hit


def canonical_id(key: str, reg: Registry) -> str:
    return str(_entry(key, reg)["id"])


def repo_dir(key: str, reg: Registry, *, check: bool = True) -> Path:
    del check
    entry = _entry(key, reg)
    state = entry.get("state", "moved")
    if state == "moved":
        return code_dir(entry, reg.root)
    if state == "legacy":
        return reg.legacy_base / entry["legacy"]
    raise AmbiguousRepo(key, f"state {state!r} names no checkout")


def fenced(key: str, reg: Registry) -> bool:
    return (reg.path.parent / "fence" / canonical_id(key, reg)).exists()
