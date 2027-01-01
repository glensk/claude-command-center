"""Rules of ccc that a second program follows too: a change here has to reach it.

Some calls of ccc (the two hooks at each file edit) can be answered by another program, on
the same store and by the same rules. ``core_rules.toml`` lists what was carried over, each
with a fingerprint and the commit of that program which holds it. A fingerprint sees neither
comments and docstrings nor the layout, and is the same on every Python version.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import tomllib
from pathlib import Path

import pytest

from command_center import config
from command_center.store import Store

_LIST = Path(__file__).with_name("core_rules.toml")
_PACKAGE = Path(__file__).resolve().parents[1] / "command_center"
_RULES: dict[str, dict[str, dict[str, str]]] = tomllib.loads(_LIST.read_text(encoding="utf-8"))
_DOCUMENTED = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _shape(node: object) -> object:
    """*node* as plain lists: no positions, no docstrings, no empty fields (their number
    differs between Python versions)."""
    if isinstance(node, list):
        return [_shape(item) for item in node]
    if not isinstance(node, ast.AST):
        return ascii(node)
    fields = {
        name: value
        for name, value in ast.iter_fields(node)
        if name != "kind" and (name == "value" or value not in (None, [], 0))
    }
    if isinstance(node, _DOCUMENTED) and ast.get_docstring(node, clean=False) is not None:
        fields["body"] = node.body[1:]
    return [type(node).__name__, *([name, _shape(value)] for name, value in fields.items())]


def _print(rule: object) -> str:
    return hashlib.sha256(json.dumps(rule).encode()).hexdigest()[:16]


def _names(node: ast.AST) -> list[str]:
    """What a statement defines: a function, a class or a constant."""
    if isinstance(node, _DOCUMENTED[1:]):
        return [node.name]
    targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
    return [target.id for target in targets if isinstance(target, ast.Name)]


def _source_print(source: str, path: str = "") -> str:
    """The fingerprint of *source*, or of the one definition at the dotted *path* in it."""
    node: ast.AST = ast.parse(source)
    for part in filter(None, path.split(".")):
        found = [item for item in getattr(node, "body", []) if part in _names(item)]
        if len(found) != 1:
            return f"defined {len(found)} times"
        node = found[0]
    return _print(_shape(node))


def _table_print(table: str) -> str:
    """The table as a new store has it, with its indexes and triggers."""
    with Store() as store:
        rows = store.conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = ? ORDER BY type, name",
            (table,),
        ).fetchall()
    return _print([[*row[:2], re.sub(r"--[^\n]*", "", row[2] or "").split()] for row in rows])


def _connection_print() -> str:
    with Store() as store:
        names = ("journal_mode", "foreign_keys", "busy_timeout")
        return _print([store.conn.execute(f"PRAGMA {name}").fetchone()[0] for name in names])


def _settings_print() -> str:
    """The lock settings without a file, with one that says no, and with a broken one."""
    path = config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    answers = []
    for text in ("", "file_lock_enabled = false\n", "file_lock_enabled = false\nbroken\n"):
        path.write_text(text, encoding="utf-8")
        found = vars(config.load_config()).items()
        answers.append(sorted((key, value) for key, value in found if key.startswith("file_lock_")))
    return _print(answers)


def _check(kind: str, name: str, now: str) -> None:
    known = _RULES[kind][name]
    assert not now.startswith("defined"), f"{name} is {now}: enter its rule where it is now"
    assert now == known["print"], (
        f"{name} is not what the second program has carried over (its commit "
        f"{known['commit']}). Bring the change into that program, then enter print = "
        f'"{now}" and its new commit in tests/{_LIST.name}. If no answer changes by it '
        "(a new name, another order), enter the print only."
    )


@pytest.mark.parametrize("name", _RULES["functions"])
def test_a_carried_function_is_unchanged(name: str) -> None:
    """A rule changed here alone makes the two programs give different answers."""
    module, _, path = name.partition(".")
    source = (_PACKAGE / f"{module}.py").read_text(encoding="utf-8")
    _check("functions", name, _source_print(source, path))


@pytest.mark.parametrize("name", _RULES["store"])
def test_the_carried_store_and_settings_are_unchanged(name: str) -> None:
    """Another column, index, wait or default is one the second program does not know."""
    prints = {"connection": _connection_print, "settings": _settings_print}
    _check("store", name, prints[name]() if name in prints else _table_print(name))


@pytest.mark.real_home  # the installed file is the subject; nothing is written
@pytest.mark.parametrize("name", _RULES["files"])
def test_a_carried_file_is_unchanged(name: str) -> None:
    """The resolver of repos can change its rules and keep its version number."""
    path = Path(name).expanduser()
    if not path.is_file():
        pytest.skip(f"{name} is not installed")
    _check("files", name, _source_print(path.read_text(encoding="utf-8")))


_RULE = 'LIMIT = 3\n\ndef f(a):\n    """Why."""\n    if a < LIMIT:  # low\n        return "x"\n'


@pytest.mark.parametrize(
    ("old", "new", "same"),
    [
        ("# low", "# another word", True),
        ("Why.", "Another reason.", True),
        ('"x"', '(\n            "x"\n        )', True),
        ("LIMIT = 3", "LIMIT = 4", True),  # a constant is an entry of its own
        ("a < LIMIT", "a <= LIMIT", False),
        ('"x"', '"y"', False),
        ('return "x"', "return None", False),
        ("def f(a)", "def f(a=0)", False),
        ("def f(a)", "def g(a)", False),
    ],
)
def test_a_fingerprint_sees_rules_only(old: str, new: str, same: bool) -> None:
    """A watch that fails for comments is switched off, one that misses a rule is none."""
    assert old in _RULE
    assert (_source_print(_RULE.replace(old, new), "f") == _source_print(_RULE, "f")) is same
