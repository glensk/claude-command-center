"""Shared helpers of the code-root resolver tests: a fake resolver plus a temp registry.

:func:`install` points ccc's adapter (:mod:`command_center.repo_resolver`) at
``tests/fakes/fake_coderoot.py`` and a registry under *tmp_path* with two repos,
``alpha`` (``llms/alpha``) and ``beta`` (``infra/beta``), both ``legacy``; :func:`set_state`
flips one (``moved`` relocates nothing on disk: the tests create the dirs they need).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from command_center import repo_resolver

FAKE_MODULE = Path(__file__).parent / "fakes" / "fake_coderoot.py"


@dataclass
class Layout:
    """The temp tree (``legacy``), code root (``code``) and registry file."""

    legacy: Path
    code: Path
    registry: Path

    def old(self, repo: str, *tail: str) -> Path:
        """*repo*'s tree path (``<legacy>/<category>/<repo>``) plus *tail*."""
        category = "llms" if repo == "alpha" else "infra"
        return self.legacy.joinpath(category, repo, *tail)

    def new(self, repo: str, *tail: str) -> Path:
        """*repo*'s code-root path (``<code>/example.org/team/<repo>``) plus *tail*."""
        return self.code.joinpath("example.org", "team", repo, *tail)


def _entry(repo: str, category: str) -> dict[str, object]:
    return {
        "id": repo,
        "legacy": f"{category}/{repo}",
        "category": category,
        "host": "example.org",
        "owner": "team",
        "repo": repo,
        "state": "legacy",
        "aliases": [f"{repo}-alias"],
    }


def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    """Install the fake resolver and a two-repo registry; both checkouts exist on disk."""
    layout = Layout(tmp_path / "tree", tmp_path / "code", tmp_path / "repos" / "registry.json")
    data = {
        "root": str(layout.code),
        "legacyBase": str(layout.legacy),
        "repos": {"alpha": _entry("alpha", "llms"), "beta": _entry("beta", "infra")},
    }
    layout.registry.parent.mkdir(parents=True)
    layout.registry.write_text(json.dumps(data), encoding="utf-8")
    for repo in ("alpha", "beta"):
        layout.old(repo).mkdir(parents=True)
        layout.new(repo).mkdir(parents=True)
    monkeypatch.setenv(repo_resolver.MODULE_ENV, str(FAKE_MODULE))
    monkeypatch.setenv(repo_resolver.REGISTRY_ENV, str(layout.registry))
    monkeypatch.setenv("GIT_BASE", str(layout.legacy))
    repo_resolver.reset()
    return layout


def set_state(layout: Layout, repo: str, state: str) -> None:
    """Flip *repo*'s state on this host (``legacy``, ``moved`` or a bogus one)."""
    data = json.loads(layout.registry.read_text(encoding="utf-8"))
    data["repos"][repo]["state"] = state
    layout.registry.write_text(json.dumps(data), encoding="utf-8")
    repo_resolver.reset()


def fence(layout: Layout, repo: str) -> None:
    """Mark *repo* fenced (a cutover unit holds it)."""
    (layout.registry.parent / "fence").mkdir(exist_ok=True)
    (layout.registry.parent / "fence" / repo).write_text("", encoding="utf-8")
