"""Tests for the codex-in-claude engine and the future-job codex launch wiring.

The engine now lives inside the package as ``command_center.codex_in_claude`` (the
``codex-in-claude`` console entry point; the repo-root ``codex-in-claude.py`` is a thin
PATH-compat shim). Tests avoid any live Codex call: subprocess and the model catalog are
monkeypatched.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from conftest import SeatFixture

from command_center import codex_launch, codex_rollout
from command_center.models import job_launch_prefix
from command_center.store import Store

_FAKE_CATALOG = [
    {"slug": "gpt-5.6-sol", "visibility": "list", "default_reasoning_level": "medium"},
    {"slug": "gpt-5.5", "visibility": "list", "default_reasoning_level": "xhigh"},
    {"slug": "gpt-5.4", "visibility": "list", "default_reasoning_level": "medium"},
    {"slug": "codex-auto-review", "visibility": "hide", "default_reasoning_level": "medium"},
]


def _load_engine() -> ModuleType:
    import command_center.codex_in_claude as engine

    return engine


def _seat_auth(home: Path) -> None:
    """Give *home* the ``auth.json`` a seat needs to be MEASURABLE at all.

    ``quota._codex_seat_quota`` reports a home without one as UNKNOWN ("no auth.json"),
    and since the seat routing landed (tp#212) an UNKNOWN seat is skipped by a write run
    and by ``--headroom``. Every fixture home that stands in for a real login therefore
    needs one.
    """
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text("{}", encoding="utf-8")


def _healthy_rollout(home: Path, *, now: int | None = None) -> None:
    """Leave a fresh, half-empty 5h + weekly reading in *home*'s rollouts.

    A write ``delegate`` refuses a seat whose weekly window is unmeasured (plan D5), so
    the tests that exercise the LAUNCH policy need a seat that is measurably fine.
    """
    now = int(time.time()) if now is None else now
    day = home / "sessions" / "2026" / "09" / "09"
    day.mkdir(parents=True, exist_ok=True)
    (day / "rollout-2026-09-09T10-00-00-fixture.jsonl").write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": 10.0,
                            "resets_at": now + 3600,
                            "window_minutes": 300,
                        },
                        "secondary": {
                            "used_percent": 20.0,
                            "resets_at": now + 5 * 86400,
                            "window_minutes": 10080,
                        },
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _write_codex_config(home: Path, *, hardened_rw: bool) -> Path:
    """Write a minimal ``$CODEX_HOME/config.toml``; *hardened_rw* adds the write profile."""
    home.mkdir(parents=True, exist_ok=True)
    text = (
        'default_permissions = "hardened-ro"\n\n[permissions.hardened-ro]\nextends = ":read-only"\n'
    )
    if hardened_rw:
        text += '\n[permissions.hardened-rw]\nextends = ":workspace"\n'
    path = home / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture()
def cic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The engine module, with config + Claude home pointed at tmp and the catalog faked.

    ``CLAUDE_CONFIG_DIR`` matters: ``set-model``/``set-effort`` re-stamp the model marker
    into the codex skill/command descriptions, and tests must never touch the real ones.
    ``CODEX_HOME`` matters too: ``codex_refusal`` scans the real rollout files for a
    recorded refusal, so without this a genuinely blocked seat on the developer's machine
    turns every headroom test's verdict into ``blocked``.
    """
    mod = _load_engine()
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    # A LOGGED-IN, measurable seat: the seat routing skips an unmeasured home in write
    # mode, so a fixture home with no auth.json / no windows would make every launch
    # test fail on routing instead of on the behaviour it is testing.
    _seat_auth(tmp_path / "codex")
    _healthy_rollout(tmp_path / "codex")
    monkeypatch.setattr(mod, "list_models", lambda **_: list(_FAKE_CATALOG))
    return mod


# --------------------------- config / model resolution --------------------------- #
def test_resolve_model_defaults_to_newest(cic: ModuleType) -> None:
    """The default is the FAMILY ``sol``: the newest Sol of the (fake) catalog."""
    assert cic.DEFAULT_FAMILY == "sol"
    assert cic.load_config()["default"] == "sol"
    assert cic.resolve_model(None) == "gpt-5.6-sol"
    assert cic.resolve_model("delegate-review") == "gpt-5.6-sol"


_FAMILY_CATALOG = [
    {"slug": "gpt-6.2-sol", "visibility": "list", "description": "Fast, go-to model."},
    {"slug": "gpt-6.2-astra", "visibility": "list", "description": "Most capable."},
    {"slug": "gpt-6.1-sol", "visibility": "list", "description": "Previous generation model."},
    {"slug": "gpt-6-astra", "visibility": "list", "description": "Previous generation model."},
    {"slug": "gpt-7-sol", "visibility": "list", "description": "Legacy model, oddly numbered."},
    {"slug": "gpt-5.6-sol", "visibility": "list", "description": "Legacy model."},
]


def test_family_resolves_to_the_newest_non_legacy_slug(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``sol`` / ``astra`` follow the highest version not labelled Legacy / Previous."""
    monkeypatch.setattr(cic, "list_models", lambda **_: list(_FAMILY_CATALOG))
    assert cic.builtin_aliases()["sol"] == "gpt-6.2-sol"  # gpt-7-sol is Legacy
    assert cic.builtin_aliases()["astra"] == "gpt-6.2-astra"
    assert cic.resolve_model(None) == "gpt-6.2-sol"
    cic.save_config({"default": "gpt-5.6-sol", "debate": "astra"})  # a slug pins
    assert cic.resolve_model("delegate-review") == "gpt-5.6-sol"
    assert cic.resolve_model("debate") == "gpt-6.2-astra"  # a family follows
    assert json.loads(cic.model_family_cache_path().read_text())["sol"] == "gpt-6.2-sol"


def test_family_falls_back_to_the_cache_then_the_last_known_slug(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing fails (empty catalog): the cached resolution answers, else DEFAULT_MODEL."""
    monkeypatch.setattr(cic, "list_models", lambda **_: [])
    assert cic.resolve_model(None) == cic.DEFAULT_MODEL  # no cache yet
    cic.model_family_cache_path().write_text('{"sol": "gpt-6.1-sol"}', encoding="utf-8")
    assert cic.resolve_model(None) == "gpt-6.1-sol"
    assert cic.resolve_model_name("astra") == "astra"  # unknown family: left as given


def test_set_model_family_stays_dynamic(cic: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cic, "list_models", lambda **_: list(_FAMILY_CATALOG))
    assert cic.cmd_set_model(argparse.Namespace(slug="astra", for_command="debate")) == cic.EX_OK
    assert cic.load_config()["debate"] == "astra"
    assert cic.cmd_set_model(argparse.Namespace(slug="gpt-6-astra", for_command=None)) == 0
    assert cic.load_config()["default"] == "gpt-6-astra"  # an explicit slug pins


def test_resolve_model_precedence(cic: ModuleType) -> None:
    cic.save_config({"default": "gpt-5.4", "delegate-review": "gpt-5.5", "debate": None})
    assert cic.resolve_model("delegate-review") == "gpt-5.5"  # per-command wins
    assert cic.resolve_model("debate") == "gpt-5.4"  # falls back to default
    assert cic.resolve_model(None) == "gpt-5.4"


def test_config_roundtrip_and_corrupt(cic: ModuleType, tmp_path: Path) -> None:
    path = cic.save_config({"default": "gpt-5.4", "delegate-review": None, "debate": "gpt-5.5"})
    assert Path(path).exists()
    assert cic.load_config()["debate"] == "gpt-5.5"
    Path(path).write_text("{not json", encoding="utf-8")  # corrupt → defaults, no crash
    assert cic.load_config()["default"] == cic.DEFAULT_FAMILY


def test_set_model_for_all_clears_per_command_pins(cic: ModuleType) -> None:
    """--for all is a real reset: a stale per-command pin must not shadow the new default."""
    cic.save_config({"default": "gpt-5.4", "delegate-review": "gpt-5.5", "debate": "gpt-5.5"})
    assert cic.cmd_set_model(argparse.Namespace(slug="gpt-5.6-sol", for_command="all")) == cic.EX_OK
    assert cic.resolve_model("delegate-review") == "gpt-5.6-sol"
    assert cic.resolve_model("debate") == "gpt-5.6-sol"
    # a bare set-model (no --for) still only moves the default, leaving pins alone
    cic.save_config({"default": "gpt-5.4", "delegate-review": "gpt-5.5", "debate": None})
    assert cic.cmd_set_model(argparse.Namespace(slug="gpt-5.6-sol", for_command=None)) == cic.EX_OK
    assert cic.resolve_model("delegate-review") == "gpt-5.5"


def test_parse_models_list_and_dict(cic: ModuleType) -> None:
    assert cic._parse_models('[{"slug": "a"}]') == [{"slug": "a"}]
    assert cic._parse_models('{"models": [{"slug": "b"}]}') == [{"slug": "b"}]


def test_valid_slug_and_effort(cic: ModuleType) -> None:
    assert cic.valid_slug("gpt-5.5") is True
    assert cic.valid_slug("nope") is False
    assert cic.effort_of("gpt-5.5") == "xhigh"


# --------------------------- short model names (aliases) --------------------------- #
def test_codename_is_the_trailing_alphabetic_segment(cic: ModuleType) -> None:
    assert cic.codename_of("gpt-5.6-sol") == "sol"
    assert cic.codename_of("gpt-6-astra") == "astra"
    assert cic.codename_of("gpt-5.5") is None  # version-only slug: no codename
    assert cic.codename_of("sol") is None  # no dash at all
    assert cic.codename_of("gpt-5.6-Sol") == "sol"  # lowercased


def test_builtin_aliases_skip_hidden_and_ambiguous(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only VISIBLE models get a built-in name; a shared codename names its newest."""
    catalog = [
        {"slug": "gpt-5.6-sol", "visibility": "list"},
        {"slug": "gpt-6-astra", "visibility": "list"},
        {"slug": "gpt-6-astra-preview", "visibility": "hide"},  # hidden: no name
        {"slug": "gpt-7-nova", "visibility": "list"},
        {"slug": "gpt-8-nova", "visibility": "list"},  # 'nova': the newest wins
        {"slug": "gpt-8-vega", "visibility": "list"},
        {"slug": "o-8-vega", "visibility": "list"},  # tied top version: dropped
        {"slug": "gpt-5.5", "visibility": "list"},
    ]
    monkeypatch.setattr(
        cic,
        "list_models",
        lambda **kw: [m for m in catalog if kw.get("include_hidden") or m["visibility"] == "list"],
    )
    assert cic.builtin_aliases() == {
        "sol": "gpt-5.6-sol",
        "astra": "gpt-6-astra",
        "nova": "gpt-8-nova",
    }
    assert cic.resolve_alias("vega") is None
    assert cic.resolve_alias("gpt-7-nova") == "gpt-7-nova"  # the full slug still works
    assert cic.resolve_alias("gpt-6-astra-preview") == "gpt-6-astra-preview"  # hidden by slug


def test_resolve_alias_prefers_slug_then_config_then_codename(cic: ModuleType) -> None:
    assert cic.resolve_alias("gpt-5.5") == "gpt-5.5"
    assert cic.resolve_alias("sol") == "gpt-5.6-sol"
    assert cic.resolve_alias(" SOL ") == "gpt-5.6-sol"  # case/space-insensitive
    assert cic.resolve_alias("astra") is None  # not in _FAKE_CATALOG
    cic.save_config({"aliases": {"Astra": "gpt-5.5", "sol": "gpt-5.4"}})
    assert cic.resolve_alias("astra") == "gpt-5.5"  # config defines it
    assert cic.resolve_alias("sol") == "gpt-5.4"  # config wins over the codename
    assert cic.config_aliases() == {"astra": "gpt-5.5", "sol": "gpt-5.4"}


def test_load_config_tolerates_a_bad_aliases_value(cic: ModuleType) -> None:
    cic.save_config({"aliases": "gpt-5.5"})  # not a map
    assert cic.load_config()["aliases"] == {}
    assert cic.resolve_alias("sol") == "gpt-5.6-sol"


def test_set_model_accepts_a_short_name(cic: ModuleType) -> None:
    assert cic.cmd_set_model(argparse.Namespace(slug="sol", for_command="debate")) == cic.EX_OK
    assert cic.resolve_model("debate") == "gpt-5.6-sol"  # stored as the SLUG, never the name
    assert (
        cic.cmd_set_model(argparse.Namespace(slug="astra", for_command="debate"))
        == cic.EX_INVALID_MODEL
    )
    assert cic.resolve_model("debate") == "gpt-5.6-sol"  # unchanged on refusal


def test_get_model_resolves_a_name(cic: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    assert cic.cmd_get_model(argparse.Namespace(name="sol", for_command=None)) == cic.EX_OK
    assert capsys.readouterr().out.strip() == "gpt-5.6-sol"
    assert cic.cmd_get_model(argparse.Namespace(name="gpt-5.4", for_command=None)) == cic.EX_OK
    assert capsys.readouterr().out.strip() == "gpt-5.4"
    assert (
        cic.cmd_get_model(argparse.Namespace(name="astra", for_command=None))
        == cic.EX_INVALID_MODEL
    )
    err = capsys.readouterr().err
    assert "Unknown model 'astra'" in err and "sol=gpt-5.6-sol" in err
    # without a name it is the old contract: the resolution for --for
    cic.save_config({"default": "gpt-5.4"})
    assert cic.cmd_get_model(argparse.Namespace(name=None, for_command="debate")) == cic.EX_OK
    assert capsys.readouterr().out.strip() == "gpt-5.4"


def test_alias_define_list_delete(cic: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    ns = lambda **kw: argparse.Namespace(  # noqa: E731
        name=kw.get("name"), slug=kw.get("slug"), delete=kw.get("delete", False)
    )
    assert cic.cmd_alias(ns(name="Astra", slug="gpt-5.5")) == cic.EX_OK
    assert cic.load_config()["aliases"] == {"astra": "gpt-5.5"}
    assert cic.cmd_alias(ns(name="a2", slug="astra")) == cic.EX_OK  # via another name
    assert cic.load_config()["aliases"]["a2"] == "gpt-5.5"
    assert cic.cmd_alias(ns(name="bad", slug="gpt-9")) == cic.EX_INVALID_MODEL
    assert cic.cmd_alias(ns(name="gpt-5.4", slug="gpt-5.5")) == cic.EX_USAGE  # a slug is no name
    capsys.readouterr()
    assert cic.cmd_alias(ns()) == cic.EX_OK
    out = capsys.readouterr().out
    assert "astra            -> gpt-5.5  (config)" in out
    assert "sol              -> gpt-5.6-sol  (built-in)" in out
    assert cic.cmd_alias(ns(name="astra")) == cic.EX_OK
    assert capsys.readouterr().out.strip() == "gpt-5.5"
    assert cic.cmd_alias(ns(name="astra", delete=True)) == cic.EX_OK
    assert "astra" not in cic.load_config()["aliases"]
    assert cic.cmd_alias(ns(name="sol", delete=True)) == cic.EX_USAGE  # built-in: not deletable
    assert cic.cmd_alias(ns(name=None, delete=True)) == cic.EX_USAGE
    assert cic.cmd_alias(ns(name="nope")) == cic.EX_INVALID_MODEL


def test_models_lists_the_short_names(cic: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    cic.save_config({"aliases": {"astra": "gpt-5.5"}})
    assert cic.cmd_models(argparse.Namespace(refresh=False, include_hidden=False)) == cic.EX_OK
    out = capsys.readouterr().out
    assert "short names" in out
    assert "astra            -> gpt-5.5  (config)" in out
    assert "sol              -> gpt-5.6-sol  (newest of family)\n" in out
    assert "(default: gpt-5.6-sol (sol: newest))" in out


# --------------------------- quota parsing / headroom --------------------------- #
_HEADROOM_NOW = 2_000_000_000
_HEADROOM_FIXTURES = Path(__file__).parent / "fixtures" / "codex_headroom"


def _install_headroom_fixture(
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _seat_auth(tmp_path)
    rollout = tmp_path / "sessions" / "2033" / "05" / "18" / "rollout-fixture.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text((_HEADROOM_FIXTURES / name).read_text(encoding="utf-8"), encoding="utf-8")


def _install_cost_fixture(
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> Path:
    path = tmp_path / "cost-history.jsonl"
    monkeypatch.setenv("CODEX_IN_CLAUDE_COST_LOG", str(path))
    path.write_text((_HEADROOM_FIXTURES / name).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(cic.time, "time", lambda: float(_HEADROOM_NOW))
    return path


@pytest.mark.parametrize(
    ("fixture_name", "state", "allowed", "durations"),
    [
        ("one_window.jsonl", "allowed", True, [300]),
        ("two_windows.jsonl", "allowed", True, [300, 10080]),
        ("reordered_windows.jsonl", "reserve", False, [300, 10080]),
        ("missing_window_duration.jsonl", "unknown", False, [300]),
        ("stale.jsonl", "unknown", False, [300, 10080]),
        ("no_data.jsonl", "unknown", False, []),
    ],
)
def test_codex_headroom_jsonl_fixtures(
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fixture_name: str,
    state: str,
    allowed: bool,
    durations: list[int],
) -> None:
    _install_headroom_fixture(cic, tmp_path, monkeypatch, fixture_name)
    decision = cic.codex_headroom(now=_HEADROOM_NOW)
    assert decision["state"] == state
    assert decision["offload_allowed"] is allowed
    assert [row["window_minutes"] for row in decision["windows"]] == durations


def test_codex_windows_are_keyed_by_duration_not_position(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_headroom_fixture(cic, tmp_path, monkeypatch, "reordered_windows.jsonl")
    windows = cic._codex_usage_windows(now=_HEADROOM_NOW)
    assert windows["five_hour"] == (10.0, 2_000_007_200)
    assert windows["seven_day"] == (80.0, 2_000_500_000)


def test_headroom_reset_within_ten_minutes_counts_as_fresh(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window at 99% that resets in 10 minutes is not a reason to hold work back.

    Stubbed at ``usage.read_codex_usage`` — the seat's quota row is what the pool gate
    reads now (plan D4), not a second rollout scan.
    """
    from command_center import usage

    snapshot = usage.Usage(
        captured_at=_HEADROOM_NOW,
        five_hour=usage.Window(used_percentage=99.0, resets_at=_HEADROOM_NOW + 600),
        seven_day=None,
    )
    monkeypatch.setattr(usage, "read_codex_usage", lambda _n=None, _h=None: snapshot)
    decision = cic.codex_headroom(now=_HEADROOM_NOW)
    assert decision["state"] == "allowed"
    assert decision["windows"][0]["reset_fresh"] is True


@pytest.mark.parametrize(
    ("fixture_name", "expected_exit", "expected_state", "kill_switch"),
    [
        ("one_window.jsonl", 0, "allowed", False),
        ("reordered_windows.jsonl", 1, "reserve", False),
        ("stale.jsonl", 3, "unknown", False),
        # tp#2574: no usable seat at all is exit 8 (EX_QUOTA), no longer the reserve's 1.
        ("one_window.jsonl", 8, "blocked", True),
    ],
)
def test_headroom_cli_json_and_exit_codes(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fixture_name: str,
    expected_exit: int,
    expected_state: str,
    kill_switch: bool,
) -> None:
    _install_headroom_fixture(cic, tmp_path, monkeypatch, fixture_name)
    monkeypatch.setattr(cic.time, "time", lambda: float(_HEADROOM_NOW))
    if kill_switch:
        monkeypatch.setenv("CCC_NO_CODEX", "1")
    assert cic.main(["headroom", "--json"]) == expected_exit
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == expected_state
    assert payload["offload_allowed"] is (expected_exit == 0)
    # tp#2574 (owner decision R1=B): headroom carries no debate verdict; every older key stays.
    assert "debate" not in payload
    assert {"state", "reason", "seat", "seats", "windows", "blocked", "needs_login"} <= set(payload)


def test_usage_json_carries_window_duration(
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_headroom_fixture(cic, tmp_path, monkeypatch, "reordered_windows.jsonl")
    monkeypatch.setattr(cic.time, "time", lambda: float(_HEADROOM_NOW))
    assert cic.main(["usage", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["five_hour"]["window_minutes"] == 300
    assert payload["five_hour"]["used_percent"] == 10.0
    assert payload["seven_day"]["window_minutes"] == 10080
    assert payload["seven_day"]["used_percent"] == 80.0


def test_headroom_help_says_unknown_is_offload_only(cic: ModuleType) -> None:
    help_text = cic.build_parser()._subparsers._group_actions[0].choices["headroom"].format_help()
    normalized = " ".join(help_text.split())
    assert "Missing/stale data fails closed" in normalized
    assert "Gates OPTIONAL offload work only" in normalized
    assert "8 no usable seat" in normalized
    assert "Debates are gated by `debate-seat`" in normalized


def test_learned_reserve_p95_and_exact_ten_sample_switchover(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _install_cost_fixture(cic, tmp_path, monkeypatch, "learned_costs.jsonl")
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(lines[:9]) + "\n", encoding="utf-8")
    assert cic.headroom_reserve_percent(300) == 35.0

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # nearest-rank P95 of ten values is the maximum (4); 3 * 4 * 1.10 = 13.2
    assert cic.headroom_reserve_percent(300) == pytest.approx(13.2)
    assert cic._headroom_reserve(300)[1] == "learned"
    assert cic._headroom_reserve(10080) == (35.0, "bootstrap")


@pytest.mark.parametrize(("delta", "expected"), [(0.1, 5.0), (30.0, 60.0)])
def test_learned_reserve_clamps_both_ends(
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delta: float,
    expected: float,
) -> None:
    path = tmp_path / "cost-history.jsonl"
    monkeypatch.setenv("CODEX_IN_CLAUDE_COST_LOG", str(path))
    monkeypatch.setattr(cic.time, "time", lambda: float(_HEADROOM_NOW))
    rows = [
        {
            "ts": _HEADROOM_NOW - i,
            "purpose": "debate",
            "model": "m",
            "effort": "high",
            "before": {"300": {"used_percent": 10.0, "resets_at": _HEADROOM_NOW + 5000}},
            "after": {"300": {"used_percent": 10.0 + delta, "resets_at": _HEADROOM_NOW + 5000}},
        }
        for i in range(10)
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert cic.headroom_reserve_percent(300) == expected


def test_cost_history_ignores_corrupt_partial_non_debate_and_reset_samples(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_cost_fixture(cic, tmp_path, monkeypatch, "mixed_costs.jsonl")
    assert cic._debate_cost_deltas(300) == [1.5]
    assert cic.headroom_reserve_percent(300) == 35.0


def _debate_row(ts: int, before: object, after: object) -> dict[str, object]:
    return {
        "ts": ts,
        "purpose": "debate",
        "model": "m",
        "effort": "high",
        "before": before,
        "after": after,
    }


def test_cost_history_drops_unmeasured_identical_rows(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#227: an ephemeral run left no rollout, so before == after is not a real 0."""
    path = tmp_path / "cost-history.jsonl"
    monkeypatch.setenv("CODEX_IN_CLAUDE_COST_LOG", str(path))
    now = _HEADROOM_NOW
    same = {"300": {"used_percent": 10.0, "resets_at": now + 5000}}
    live_zero = [
        {**same, "_meta": {"source": "live", "captured_at": now - 50}},
        {**same, "_meta": {"source": "live", "captured_at": now - 10}},
    ]
    rows = [
        _debate_row(now - 60, same, same),
        _debate_row(now - 40, *live_zero),
        _debate_row(now - 20, same, {"300": {"used_percent": 12.0, "resets_at": now + 5000}}),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    # The identical row is gone; two distinct live readings keep a genuine 0.
    assert cic._debate_cost_deltas(300, now=now) == [0.0, 2.0]


def test_cost_history_drops_rows_whose_before_reading_predates_a_reset(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale 5h window dates the WHOLE reading: its 7d figure is old too (the 47 % row)."""
    path = tmp_path / "cost-history.jsonl"
    monkeypatch.setenv("CODEX_IN_CLAUDE_COST_LOG", str(path))
    now = _HEADROOM_NOW
    week = now + 400_000
    stale_before = {
        "300": {"used_percent": 10.0, "resets_at": now - 138_000},
        "10080": {"used_percent": 5.0, "resets_at": week},
    }
    fresh_after = {
        "300": {"used_percent": 80.0, "resets_at": now + 100},
        "10080": {"used_percent": 52.0, "resets_at": week},
    }
    fresh_before = {
        "300": {"used_percent": 70.0, "resets_at": now + 100},
        "10080": {"used_percent": 50.0, "resets_at": week},
    }
    rows = [
        _debate_row(now - 10, stale_before, fresh_after),
        _debate_row(now - 5, fresh_before, fresh_after),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert cic._debate_cost_deltas(10080, now=now) == [2.0]
    assert cic._debate_cost_deltas(300, now=now) == [10.0]


def _rollout_reading(home: Path, *, pct: float, captured_at: int, resets_at: int) -> None:
    day = home / "sessions" / "2033" / "05" / "18"
    day.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(captured_at, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    (day / "rollout-cost.jsonl").write_text(
        json.dumps(
            {
                "timestamp": stamp,
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": pct,
                            "resets_at": resets_at,
                            "window_minutes": 300,
                        },
                        "secondary": None,
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _live_reading(home: Path, *, pct: float, captured_at: int, resets_at: int) -> None:
    from command_center import usage  # pylint: disable=import-outside-toplevel

    usage._write_codex_usage(  # noqa: SLF001
        home,
        usage.Usage(
            captured_at=captured_at,
            five_hour=usage.Window(used_percentage=pct, resets_at=resets_at),
            seven_day=None,
            live=True,
        ),
        captured_at,
    )


@pytest.mark.parametrize(
    ("live_age", "rollout_age", "source", "pct"),
    [(10, 100, "live", 30.0), (100, 10, "rollout", 20.0), (50, 50, "live", 30.0)],
)
def test_cost_snapshot_takes_the_newer_of_live_and_rollout(
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_age: int,
    rollout_age: int,
    source: str,
    pct: float,
) -> None:
    home = tmp_path / "seat"
    home.mkdir()
    now = int(time.time())
    resets = now + 3600
    monkeypatch.setattr(cic, "_usage_feedback_on", lambda: True)
    _rollout_reading(home, pct=20.0, captured_at=now - rollout_age, resets_at=resets)
    _live_reading(home, pct=30.0, captured_at=now - live_age, resets_at=resets)
    snapshot = cic.codex_cost_snapshot(home)
    captured = now - (live_age if source == "live" else rollout_age)
    assert snapshot == {
        "300": {"used_percent": pct, "resets_at": resets},
        "_meta": {"source": source, "captured_at": captured},
    }


def test_cost_snapshot_ignores_the_live_cache_without_codex_usage(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rollout-only operation is unchanged: the live cache is not even consulted."""
    home = tmp_path / "seat"
    home.mkdir()
    now = int(time.time())
    monkeypatch.setattr(cic, "_usage_feedback_on", lambda: False)
    _rollout_reading(home, pct=20.0, captured_at=now - 100, resets_at=now + 3600)
    _live_reading(home, pct=30.0, captured_at=now - 10, resets_at=now + 3600)
    snapshot = cic.codex_cost_snapshot(home)
    assert snapshot["300"]["used_percent"] == 20.0
    assert snapshot["_meta"]["source"] == "rollout"
    assert cic.codex_cost_snapshot(tmp_path / "empty") == {}


def test_cost_history_prunes_rows_older_than_ninety_days_on_write(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _HEADROOM_NOW
    path = tmp_path / "cost-history.jsonl"
    monkeypatch.setenv("CODEX_IN_CLAUDE_COST_LOG", str(path))
    old = {"ts": now - cic._COST_HISTORY_SECONDS - 1, "purpose": "debate"}
    boundary = {"ts": now - cic._COST_HISTORY_SECONDS, "purpose": "debate"}
    path.write_text(
        json.dumps(old) + "\n" + "corrupt\n" + json.dumps(boundary) + "\n",
        encoding="utf-8",
    )
    assert cic.record_codex_run(
        purpose="delegate", model="m", effort="high", before={}, after={}, ts=now
    )
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [row["ts"] for row in rows] == [boundary["ts"], now]


def test_headroom_surfaces_reserve_source_in_json_and_human_output(
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_headroom_fixture(cic, tmp_path, monkeypatch, "one_window.jsonl")
    monkeypatch.setattr(cic.time, "time", lambda: float(_HEADROOM_NOW))
    decision = cic.codex_headroom(now=_HEADROOM_NOW)
    assert decision["windows"][0]["reserve_source"] == "bootstrap"
    cic.cmd_headroom(argparse.Namespace(json=False))
    assert "reserve_source bootstrap" in capsys.readouterr().out


# --------------------------- delegate prompt contract --------------------------- #
def test_patch_contract_demands_diff(cic: ModuleType) -> None:
    prompt = cic._build_delegate_prompt("add x", write=False, feedback=None, round_no=1)
    assert "READ-ONLY" in prompt and "### DIFF" in prompt and "add x" in prompt


def test_write_contract_allows_edits(cic: ModuleType) -> None:
    prompt = cic._build_delegate_prompt("add x", write=True, feedback="tests failed", round_no=2)
    assert "edit files" in prompt and "tests failed" in prompt and "REVISION (round 2)" in prompt


# --------------------------- delegate run (no live codex) --------------------------- #
def _ns(**kw: object) -> argparse.Namespace:
    base = dict(
        prompt="do x",
        write=False,
        scout=False,
        cwd=None,
        round=1,
        feedback=None,
        model=None,
        effort=None,
        timeout=600,
        idle_timeout=0,  # unit tests: no stall watchdog
        # 0 disables the flock concurrency gate (limit <= 0 short-circuits in
        # _concurrency_slot), so these unit tests never touch the real slot dir.
        max_concurrent=0,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def test_delegate_prints_model_first_and_assembles_cmd(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        out_path = cmd[cmd.index("-o") + 1]  # codex writes its final message here
        Path(out_path).write_text("### SELF-CHECK\nok\n### DIFF\n```diff\n```\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    rc = cic.cmd_delegate(_ns())
    out = capsys.readouterr().out
    cmd = captured["cmd"]
    assert rc == cic.EX_OK
    assert out.splitlines()[0] == "model: gpt-5.6-sol (effort xhigh)"  # guaranteed 1st line
    assert Path(cmd[0]).name == "codex" and cmd[1] == "exec"  # resolved binary, not bare argv0
    # Named permission profile, never the legacy sandbox flag (which drops its deny rules).
    assert 'default_permissions="hardened-ro"' in cmd
    assert "-s" not in cmd and "--sandbox" not in cmd
    # The workspace root is always explicit; this repo IS a git work tree, so no opt-out.
    assert cmd[cmd.index("-C") + 1] == str(Path.cwd().resolve())
    assert "--skip-git-repo-check" not in cmd
    assert "-m" in cmd and "gpt-5.6-sol" in cmd


def test_delegate_records_cost_snapshots_and_purpose_without_stdout_preamble(
    cic: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshots = iter(
        [
            {"300": {"used_percent": 10.0, "resets_at": 2_000_100_000}},
            {"300": {"used_percent": 11.5, "resets_at": 2_000_100_000}},
        ]
    )

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "codex_cost_snapshot", lambda *_a, **_k: next(snapshots))
    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    assert cic.cmd_delegate(_ns(purpose="debate")) == cic.EX_OK
    assert capsys.readouterr().out.splitlines()[0] == "model: gpt-5.6-sol (effort xhigh)"
    rows = [
        json.loads(line)
        for line in cic.codex_cost_history_path().read_text(encoding="utf-8").splitlines()
    ]
    assert rows == [
        {
            "ts": rows[0]["ts"],
            "purpose": "debate",
            "model": "gpt-5.6-sol",
            "effort": "xhigh",
            "before": {"300": {"used_percent": 10.0, "resets_at": 2_000_100_000}},
            "after": {"300": {"used_percent": 11.5, "resets_at": 2_000_100_000}},
            # The seat that billed the run: $CODEX_HOME here is a tmp dir ccc does not
            # know, so it is the "explicit" seat rather than a registered label.
            "seat": "explicit",
            # The ledger line's attempt identity (tp#2672 B3).
            "attempt_id": rows[0]["attempt_id"],
        }
    ]
    assert len(rows[0]["attempt_id"]) == 32


def test_delegate_parser_purpose_defaults_and_override(cic: ModuleType) -> None:
    parser = cic.build_parser()
    assert parser.parse_args(["delegate", "x"]).purpose == "delegate"
    assert parser.parse_args(["delegate", "--purpose", "review", "x"]).purpose == "review"


def test_delegate_write_mode_uses_the_hardened_rw_profile(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A write round runs under [permissions.hardened-rw] — never legacy workspace-write."""
    captured: dict[str, list[str]] = {}
    _write_codex_config(tmp_path / "codex", hardened_rw=True)

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        Path(cmd[cmd.index("-o") + 1]).write_text("done", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    monkeypatch.setattr(cic, "_git_status", lambda _cwd: [])
    assert cic.cmd_delegate(_ns(write=True)) == cic.EX_OK
    assert 'default_permissions="hardened-rw"' in captured["cmd"]
    assert "workspace-write" not in captured["cmd"]
    assert "-s" not in captured["cmd"] and "--sandbox" not in captured["cmd"]


def test_delegate_write_refuses_without_a_hardened_rw_profile(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No [permissions.hardened-rw] in the active CODEX_HOME ⇒ exit 2, codex never runs."""
    _write_codex_config(tmp_path / "codex", hardened_rw=False)

    def boom(*_: object, **__: object) -> None:
        raise AssertionError("codex must not launch without a write profile")

    monkeypatch.setattr(cic, "_exec_codex", boom)
    assert cic.cmd_delegate(_ns(write=True)) == cic.EX_USAGE


def test_delegate_scout_is_readonly_plan(cic: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """--scout forces read-only (even with --write) and uses the PLAN contract, no diff."""
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["stdin"] = [str(kwargs.get("stdin_text") or "")]
        Path(cmd[cmd.index("-o") + 1]).write_text("### PLAN\n1. ...", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    # scout wins over write → the read-only profile, and the prompt is the scout contract
    assert cic.cmd_delegate(_ns(scout=True, write=True)) == cic.EX_OK
    assert 'default_permissions="hardened-ro"' in captured["cmd"]
    assert 'default_permissions="hardened-rw"' not in captured["cmd"]
    # The prompt travels on stdin (argv ends with "-"), never in argv.
    assert captured["cmd"][-1] == "-"
    prompt = captured["stdin"][0]
    assert "SCOUTING" in prompt and "### PLAN" in prompt and "NOT write" in prompt


def test_delegate_effort(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    # no -e flag -> the config-default effort (xhigh) resolves, so the -c override IS
    # passed and the first line reflects it (shown_effort comes from config, not catalog).
    assert cic.cmd_delegate(_ns()) == cic.EX_OK
    assert "model_reasoning_effort=xhigh" in " ".join(captured["cmd"])
    assert capsys.readouterr().out.splitlines()[0] == "model: gpt-5.6-sol (effort xhigh)"
    # explicit -e high -> passed through and reflected in the first line
    assert cic.cmd_delegate(_ns(effort="high")) == cic.EX_OK
    assert "model_reasoning_effort=high" in " ".join(captured["cmd"])
    assert capsys.readouterr().out.splitlines()[0] == "model: gpt-5.6-sol (effort high)"


def test_set_get_effort(cic: ModuleType) -> None:
    """set-effort persists a valid level; a fresh config resolves to the xhigh base default.

    'default' clears the explicit key by writing an explicit ``"effort": null`` that
    overrides the xhigh base default in load_config's ``base.update(data)``, so
    resolve_effort then returns None (not xhigh).
    """
    assert cic.resolve_effort() == "xhigh"
    cic.cmd_set_effort(argparse.Namespace(level="high"))
    assert cic.resolve_effort() == "high"
    cic.cmd_set_effort(argparse.Namespace(level="default"))
    assert cic.resolve_effort() is None


def test_delegate_exit_codes(cic: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_notfound(*_: object, **__: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(cic, "_exec_codex", raise_notfound)
    assert cic.cmd_delegate(_ns()) == cic.EX_NO_CODEX

    def raise_timeout(*_: object, **__: object) -> None:
        raise subprocess.TimeoutExpired("codex", 1)

    monkeypatch.setattr(cic, "_exec_codex", raise_timeout)
    assert cic.cmd_delegate(_ns()) == cic.EX_TIMEOUT

    def raise_stalled(*_: object, **__: object) -> None:
        raise cic.CodexStalledError(120, "codex› last thing it said\n")

    monkeypatch.setattr(cic, "_exec_codex", raise_stalled)
    assert cic.cmd_delegate(_ns()) == cic.EX_TIMEOUT

    assert cic.cmd_delegate(_ns(model="bogus")) == cic.EX_INVALID_MODEL
    assert cic.cmd_delegate(_ns(prompt="   ")) == cic.EX_USAGE


# --------------------------- timeouts / budget / supervision --------------------------- #
def test_effective_timeout_scales_with_effort(cic: ModuleType) -> None:
    assert cic._effective_timeout(None, "low") == 600
    assert cic._effective_timeout(None, "medium") == 900
    assert cic._effective_timeout(None, "high") == 1500
    assert cic._effective_timeout(None, "xhigh") == 2700
    assert cic._effective_timeout(None, "unknown") == 900  # falls back to medium
    assert cic._effective_timeout(42, "xhigh") == 42  # explicit -t always wins
    assert cic._effective_timeout(0, "xhigh") == 0  # -t 0 = no wall limit


def test_prompt_unlimited_wall_note(cic: ModuleType) -> None:
    prompt = cic._build_delegate_prompt(
        "do x", write=True, feedback=None, round_no=1, budget_minutes=None, idle_minutes=15
    )
    assert "no hard wall-clock limit" in prompt
    assert "~15 minutes with NO output" in prompt


def test_prompt_repo_map_injected(cic: ModuleType) -> None:
    prompt = cic._build_delegate_prompt(
        "do x", write=True, feedback=None, round_no=1, repo_map="REPO MAP (test):\nbin/ (9 files)"
    )
    assert "REPO MAP (test):" in prompt
    assert prompt.index("REPO MAP") < prompt.index("TASK:")


def test_repo_map_prefers_repo_scope_short(cic: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "repo_scope_short.md").write_text("# myrepo\nDoes things.", encoding="utf-8")
    result = cic._repo_map(str(tmp_path))
    assert result is not None and "Does things." in result and "repo_scope_short" in result
    assert cic._repo_map(None) is None


def test_repo_map_git_fallback(cic: ModuleType, tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "top.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    result = cic._repo_map(str(tmp_path))
    assert result is not None and "pkg/ (1 files)" in result and "top.py" in result


def test_session_id_of(cic: ModuleType) -> None:
    banner = "model: gpt-5.6-sol\nsession id: 019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd\n----\n"
    assert cic._session_id_of(banner) == "019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd"
    assert cic._session_id_of("no session here") is None


def test_delegate_resume_assembles_resume_cmd(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, list[str]] = {}
    uuid = "019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd"

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        Path(cmd[cmd.index("-o") + 1]).write_text("resumed ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", f"session id: {uuid}\n")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    # Only a session THIS policy journalled may be resumed (same root, same mode).
    codex_launch.record_launch(uuid, str(Path.cwd().resolve()), write=False)
    assert cic.cmd_delegate(_ns(resume=uuid)) == cic.EX_OK
    cmd = captured["cmd"]
    assert Path(cmd[0]).name == "codex" and cmd[1:4] == ["exec", "resume", uuid]
    assert "-s" not in cmd  # permissions inherited from the resumed session
    out = capsys.readouterr().out
    assert "### SESSION" in out and uuid in out  # session id reported for the next round


def test_delegate_resume_refuses_unknown_and_mode_mismatch(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unjournalled id, and a read session asked to resume in write mode, both refuse."""

    def boom(*_: object, **__: object) -> None:
        raise AssertionError("codex must not launch on a refused resume")

    monkeypatch.setattr(cic, "_exec_codex", boom)
    _write_codex_config(tmp_path / "codex", hardened_rw=True)
    unknown = "019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd"
    assert cic.cmd_delegate(_ns(resume=unknown)) == cic.EX_USAGE
    codex_launch.record_launch(unknown, str(Path.cwd().resolve()), write=False)
    assert cic.cmd_delegate(_ns(resume=unknown, write=True)) == cic.EX_USAGE


def test_delegate_runs_lists_live_and_cleans_dead(
    cic: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CODEX_IN_CLAUDE_RUNS_DIR", str(tmp_path))
    import json as _json

    live = {
        "pid": os.getpid(),
        "model": "m",
        "effort": "e",
        "repo": "/r",
        "elapsed_s": 61,
        "idle_s": 2,
        "lines": 10,
        "last_line": "editing",
    }
    (tmp_path / "live.json").write_text(_json.dumps(live), encoding="utf-8")
    dead = dict(live, pid=99999999)
    (tmp_path / "dead.json").write_text(_json.dumps(dead), encoding="utf-8")
    assert cic.cmd_runs(argparse.Namespace(json=False)) == cic.EX_OK
    out = capsys.readouterr().out
    assert f"pid {os.getpid()}" in out and "1m01s" in out and "editing" in out
    assert "99999999" not in out
    assert not (tmp_path / "dead.json").exists()  # stale heartbeat cleaned


def test_repo_map_explicit_file_wins(cic: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "repo_scope_short.md").write_text("auto map", encoding="utf-8")
    curated = tmp_path / "curated.md"
    curated.write_text("curated context only", encoding="utf-8")
    result = cic._repo_map(str(tmp_path), explicit=str(curated))
    assert result is not None and "curated context only" in result and "auto map" not in result
    # unreadable explicit file -> warning path, no map, no crash
    assert cic._repo_map(str(tmp_path), explicit=str(tmp_path / "missing.md")) is None


def test_delegate_show_prompt_dry_run(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise AssertionError("codex must not launch on --show-prompt")

    monkeypatch.setattr(cic, "_exec_codex", boom)
    assert cic.cmd_delegate(_ns(show_prompt=True, prompt="do the thing")) == cic.EX_OK
    out = capsys.readouterr().out
    assert "### DRY RUN" in out and "do the thing" in out and " exec " in out


def test_delegate_show_prompt_without_a_seat_uses_the_effective_home(
    cic: ModuleType,  # pylint: disable=redefined-outer-name  # the pytest fixture
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No eligible seat: the dry run reads the profile from the runner's effective home.

    ``codex_launch`` is a leaf (tp#2527) whose own default is ``~/.codex``; the runner
    passes its seat-routed home (here the pin) so the ``--write`` preview still finds the
    write profile that only that home declares.
    """

    def boom(*_: object, **__: object) -> None:
        raise AssertionError("codex must not launch on --show-prompt")

    fake_home = tmp_path / "home"
    _write_codex_config(fake_home / ".codex", hardened_rw=False)  # ~/.codex: no rw profile
    effective = tmp_path / "pinned-seat"
    _write_codex_config(effective, hardened_rw=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setattr(cic, "codex_homes_in_order", lambda *_a, **_k: [])
    monkeypatch.setattr(cic, "pinned_codex_home", lambda: effective)
    monkeypatch.setattr(cic, "_exec_codex", boom)
    assert cic._effective_codex_home() == effective
    args = _ns(show_prompt=True, write=True, cwd=str(repo), prompt="do the thing")
    assert cic.cmd_delegate(args) == cic.EX_OK
    out = capsys.readouterr().out
    assert "seat: (no eligible seat)" in out
    assert "hardened-rw" in out and "do the thing" in out


def test_delegate_pointer_hint_for_xhigh(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    # config default resolves to xhigh, task has a file:line pointer -> hint
    assert cic.cmd_delegate(_ns(prompt="fix bin/tool.py:82 crash")) == cic.EX_OK
    assert "consider -e high" in capsys.readouterr().err
    # explicit effort chosen -> the caller decided; no second-guessing
    assert cic.cmd_delegate(_ns(prompt="fix bin/tool.py:82 crash", effort="xhigh")) == cic.EX_OK
    assert "consider -e high" not in capsys.readouterr().err


def test_exec_codex_writes_and_retains_final_heartbeat(cic: ModuleType, tmp_path: Path) -> None:
    """The heartbeat exists while codex runs and STAYS as a final ``ended`` record afterwards."""
    import threading

    fake = _fake_codex(tmp_path, "sleep 2\nexit 0\n")
    hb = tmp_path / "hb.json"
    seen: list[bool] = []

    def watch() -> None:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if hb.exists():
                seen.append(True)
                return
            time.sleep(0.05)

    watcher = threading.Thread(target=watch)
    watcher.start()
    result = cic._exec_codex(
        [fake],
        env=dict(os.environ),
        timeout=0,
        idle_timeout=0,
        heartbeat_path=hb,
        heartbeat_meta={"model": "m"},
    )
    watcher.join()
    assert result.returncode == 0
    assert seen == [True]  # heartbeat existed while running (also proves -t 0 works)
    final = json.loads(hb.read_text(encoding="utf-8"))  # retained: normal completion is visible
    assert final["ended"] and final["child_state"] == "gone"
    assert final["schema_version"] == 1 and final["tool"] == "codex"


def test_prompt_time_budget_note(cic: ModuleType) -> None:
    prompt = cic._build_delegate_prompt(
        "do x", write=True, feedback=None, round_no=1, budget_minutes=45, idle_minutes=15
    )
    assert "TIME BUDGET: ~45 minutes" in prompt
    assert "~15 minutes with NO output" in prompt
    assert "open those FIRST" in prompt
    # no budget -> no note (back-compat for direct callers)
    bare = cic._build_delegate_prompt("do x", write=True, feedback=None, round_no=1)
    assert "TIME BUDGET" not in bare


def _fake_codex(tmp_path: Path, body: str) -> str:
    """An executable stand-in for the codex CLI."""
    script = tmp_path / "fake-codex.sh"
    script.write_text("#!/bin/bash\n" + body)
    script.chmod(0o755)
    return str(script)


def _wait_gone(pids: list[int], timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except ProcessLookupError:
                pass
        if not alive:
            return True
        time.sleep(0.1)
    return False


def test_exec_codex_wall_timeout_kills_process_tree(cic: ModuleType, tmp_path: Path) -> None:
    """On wall timeout the WHOLE group dies — including the fixer's own children."""
    pidfile = tmp_path / "pids"
    fake = _fake_codex(tmp_path, f'sleep 300 &\necho "$$ $!" > "{pidfile}"\nsleep 300\n')
    with pytest.raises(subprocess.TimeoutExpired):
        cic._exec_codex([fake], env=dict(os.environ), timeout=2, idle_timeout=0)
    pids = [int(p) for p in pidfile.read_text().split()]
    assert len(pids) == 2 and _wait_gone(pids)


def test_exec_codex_idle_watchdog_kills_stalled_run(cic: ModuleType, tmp_path: Path) -> None:
    """A run that goes silent is killed by the idle watchdog, tree and all."""
    pidfile = tmp_path / "pids"
    fake = _fake_codex(
        tmp_path,
        f'sleep 300 &\necho "$$ $!" > "{pidfile}"\necho "one line then silence"\nsleep 300\n',
    )
    with pytest.raises(cic.CodexStalledError):
        cic._exec_codex([fake], env=dict(os.environ), timeout=60, idle_timeout=1)
    pids = [int(p) for p in pidfile.read_text().split()]
    assert len(pids) == 2 and _wait_gone(pids)


def test_exec_codex_happy_path_captures_output(cic: ModuleType, tmp_path: Path) -> None:
    fake = _fake_codex(tmp_path, 'echo "reply on stdout"\necho "progress" >&2\nexit 0\n')
    result = cic._exec_codex([fake], env=dict(os.environ), timeout=30, idle_timeout=0)
    assert result.returncode == 0
    assert "reply on stdout" in result.stdout
    assert "progress" in result.stderr


# --------------------------- skill/command description markers --------------------------- #
_BLOCK_SKILL = """---
name: codex-debate
description: >-
  Run a bounded debate. Use in mode=plan to stress-test a plan (hooks: a PLAN*.md
  write) and in mode=diagnose otherwise.
---

# body
"""

_INLINE_CMD = """---
description: Delegate a task to Codex (Codex implements; Claude reviews) — saves tokens.
argument-hint: "[--write] <task>"
---

body
"""


def _surfaces(cic: ModuleType, tmp_path: Path) -> tuple[Path, Path]:
    """Create fake skill + command surfaces under the tmp CLAUDE_CONFIG_DIR."""
    home = cic.claude_home()
    skill = home / "skills" / "codex-debate" / "SKILL.md"
    cmd = home / "commands" / "codex-implement-task-and-claude-review.md"
    for path, text in ((skill, _BLOCK_SKILL), (cmd, _INLINE_CMD)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return skill, cmd


def test_marker_prefixes_block_and_inline_descriptions(cic: ModuleType, tmp_path: Path) -> None:
    """Both YAML shapes get the marker as a *prefix*; the inline one is quoted (YAML-safe)."""
    skill, cmd = _surfaces(cic, tmp_path)
    cic.save_config({"default": "gpt-5.6-sol", "effort": "xhigh"})
    rows = cic.sync_markers()
    assert {status for status, _, _ in rows if status != "missing"} == {"updated"}
    assert "  [codex gpt-5.6-sol effort=xhigh] Run a bounded debate." in skill.read_text()
    # inline value must be double-quoted, else a leading '[' reads as a YAML flow sequence
    line = next(ln for ln in cmd.read_text().splitlines() if ln.startswith("description:"))
    assert line == (
        'description: "[codex gpt-5.6-sol effort=xhigh] Delegate a task to Codex '
        '(Codex implements; Claude reviews) — saves tokens."'
    )


def test_marker_is_idempotent_and_replaces_stale(cic: ModuleType, tmp_path: Path) -> None:
    """Re-syncing never stacks markers; a model change rewrites the existing one in place."""
    skill, cmd = _surfaces(cic, tmp_path)
    cic.save_config({"default": "gpt-5.6-sol", "effort": "xhigh"})
    cic.sync_markers()
    first = (skill.read_text(), cmd.read_text())
    assert {s for s, _, _ in cic.sync_markers() if s != "missing"} == {"ok"}  # no-op re-run
    assert (skill.read_text(), cmd.read_text()) == first

    cic.save_config({"default": "gpt-5.4", "effort": "low"})
    assert {s for s, _, _ in cic.sync_markers() if s != "missing"} == {"updated"}
    for text in (skill.read_text(), cmd.read_text()):
        assert text.count("[codex ") == 1
        assert "[codex gpt-5.4 effort=low]" in text
        assert "gpt-5.6-sol" not in text


def test_set_model_syncs_descriptions(cic: ModuleType, tmp_path: Path) -> None:
    """The whole point: changing the model updates what /codex… help will show."""
    skill, _cmd = _surfaces(cic, tmp_path)
    assert cic.cmd_set_model(argparse.Namespace(slug="gpt-5.4", for_command="all")) == cic.EX_OK
    assert "[codex gpt-5.4 effort=xhigh]" in skill.read_text()
    assert cic.cmd_set_effort(argparse.Namespace(level="medium")) == cic.EX_OK
    assert "[codex gpt-5.4 effort=medium]" in skill.read_text()


def test_sync_check_reports_drift_without_writing(cic: ModuleType, tmp_path: Path) -> None:
    skill, _cmd = _surfaces(cic, tmp_path)
    before = skill.read_text()
    assert cic.cmd_sync_skills(argparse.Namespace(check=True)) == 1  # stale
    assert skill.read_text() == before  # --check never writes
    assert cic.cmd_sync_skills(argparse.Namespace(check=False)) == cic.EX_OK
    assert cic.cmd_sync_skills(argparse.Namespace(check=True)) == cic.EX_OK  # now current


def test_sync_tolerates_missing_and_unparsable_surfaces(cic: ModuleType, tmp_path: Path) -> None:
    """A file with no frontmatter is an error row, not a traceback; absent files are 'missing'."""
    skill, _cmd = _surfaces(cic, tmp_path)
    skill.write_text("no frontmatter here\n", encoding="utf-8")
    rows = dict((path, status) for status, path, _ in cic.sync_markers())
    assert rows[skill] == "error"
    assert cic.cmd_sync_skills(argparse.Namespace(check=True)) == cic.EX_USAGE
    missing = cic.claude_home() / "commands" / "codex-debate.md"
    assert rows[missing] == "missing"


def test_marker_falls_back_when_effort_unknown(cic: ModuleType) -> None:
    """An unknown slug has no catalog effort — the marker drops the effort= part, no '?'."""
    cic.save_config({"default": "mystery-model", "effort": None})
    assert cic.marker_for("debate") == "[codex mystery-model]"


def test_pick_refuses_without_a_tty(cic: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cic.sys.stdin, "isatty", lambda: False, raising=False)
    ns = argparse.Namespace(for_command=None, refresh=False)
    assert cic.cmd_pick(ns) == cic.EX_USAGE


def test_pick_sets_the_chosen_model(cic: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cic.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda *_: "3")  # gpt-5.4 in _FAKE_CATALOG order
    assert cic.cmd_pick(argparse.Namespace(for_command="debate", refresh=False)) == cic.EX_OK
    assert cic.resolve_model("debate") == "gpt-5.4"
    # empty input keeps the current model
    monkeypatch.setattr("builtins.input", lambda *_: "")
    assert cic.cmd_pick(argparse.Namespace(for_command="debate", refresh=False)) == cic.EX_OK
    assert cic.resolve_model("debate") == "gpt-5.4"
    # out-of-range is a usage error, not a crash
    monkeypatch.setattr("builtins.input", lambda *_: "99")
    assert cic.cmd_pick(argparse.Namespace(for_command="debate", refresh=False)) == cic.EX_USAGE


# --------------------------- future-job launch wiring --------------------------- #
def test_job_launch_prefix() -> None:
    """A codex job prefixes its launch prompt with the slash command (claude job = no prefix)."""
    assert job_launch_prefix("claude") == ""
    assert job_launch_prefix("codex") == "/codex-implement-task-and-claude-review "
    assert job_launch_prefix("codex-write") == "/codex-implement-task-and-claude-review --write "


def test_create_draft_job_type_roundtrip_and_coercion(tmp_path: Path) -> None:
    """A draft stores its job_type, defaults to 'claude', and coerces unknown values."""
    store = Store(tmp_path / "s.db")
    assert store.create_draft("a", "/r", "aim", job_type="codex").job_type == "codex"
    assert store.create_draft("b", "/r", "aim").job_type == "claude"  # default
    assert store.create_draft("c", "/r", "aim", job_type="garbage").job_type == "claude"  # coerced
    got = store.get("a")
    assert got is not None and got.job_type == "codex"  # persisted across read


# --------------------------- refusal (credit) gate --------------------------- #
def _write_rollout(root: Path, name: str, ts: int, body: str) -> Path:
    """One rollout JSONL under a tmp CODEX_HOME, carrying a single rate_limits event."""
    sessions = root / "sessions" / "2026" / "08" / "29"
    sessions.mkdir(parents=True, exist_ok=True)
    path = sessions / f"rollout-{name}.jsonl"
    path.write_text(
        f'{{"type":"event_msg","timestamp":{ts},"payload":{{"type":"token_count",'
        f'"rate_limits":{body}}}}}\n',
        encoding="utf-8",
    )
    return path


_HEALTHY_BLOCK = (
    '{"limit_id":"codex","primary":{"used_percent":81.0,"window_minutes":300,'
    '"resets_at":2000007200},"secondary":null,'
    '"credits":{"has_credits":false,"unlimited":false,"balance":null},'
    '"rate_limit_reached_type":null}'
)
_REFUSED_BLOCK = (
    '{"limit_id":"premium","primary":null,"secondary":null,'
    '"credits":{"has_credits":false,"unlimited":false,"balance":null},'
    '"rate_limit_reached_type":"workspace_owner_credits_depleted"}'
)


def test_has_credits_false_alone_is_not_a_refusal(cic: ModuleType, tmp_path: Path) -> None:
    """A plan-covered seat reports has_credits:false while working perfectly."""
    _write_rollout(tmp_path / "codex", "healthy", 2000000000, _HEALTHY_BLOCK)
    assert cic.codex_refusal() is None


def test_refusal_detected_from_windowless_premium_block(cic: ModuleType, tmp_path: Path) -> None:
    """The refusal lives in exactly the block the window reader skips."""
    home = tmp_path / "codex"
    _write_rollout(home, "healthy", 2000000000, _HEALTHY_BLOCK)
    _write_rollout(home, "refused", 2000000100, _REFUSED_BLOCK)
    refusal = cic.codex_refusal()
    assert refusal is not None
    assert refusal.reached_type == "workspace_owner_credits_depleted"
    assert cic.refusal_label(refusal.reached_type) == (
        "included usage limit reached (no credit overflow)"
    )


def test_later_success_supersedes_an_earlier_refusal(cic: ModuleType, tmp_path: Path) -> None:
    """Only the NEWEST block decides — a topped-up seat must not stay marked blocked."""
    home = tmp_path / "codex"
    _write_rollout(home, "refused", 2000000000, _REFUSED_BLOCK)
    _write_rollout(home, "healthy", 2000000100, _HEALTHY_BLOCK)
    assert cic.codex_refusal() is None


def test_headroom_blocked_by_refusal_despite_window_headroom(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ample window headroom must not produce ALLOWED while Codex refuses calls."""
    snapshot = cic._CodexRateSnapshot(
        captured_at=_HEADROOM_NOW,
        windows={
            300: codex_rollout._CodexRateWindow(
                used_percent=5.0, resets_at=_HEADROOM_NOW + 9000, window_minutes=300
            )
        },
    )
    monkeypatch.setattr(cic, "_codex_rate_snapshot", lambda: snapshot)
    _write_rollout(tmp_path / "codex", "refused", 2000000100, _REFUSED_BLOCK)
    decision = cic.codex_headroom(now=_HEADROOM_NOW)
    assert decision["state"] == "blocked"
    assert decision["offload_allowed"] is False
    assert decision["refused_by"] == "workspace_owner_credits_depleted"
    args = argparse.Namespace(json=False)
    assert cic.cmd_headroom(args) == cic.EX_QUOTA  # blocked = 8 since tp#2574


# ---- account pin (`codex-in-claude.py home`) -----------------------------------


def test_pinned_codex_home_honours_inclusive_expiry(tmp_path: Path) -> None:
    from datetime import date

    from command_center import codex_in_claude as cic

    cfg = {"codex_home": str(tmp_path), "codex_home_until": "2026-09-07"}
    assert cic.pinned_codex_home(cfg, today=date(2026, 9, 7)) == tmp_path  # inclusive
    assert cic.pinned_codex_home(cfg, today=date(2026, 9, 8)) is None  # lapsed
    assert cic.pinned_codex_home({"codex_home": str(tmp_path)}, today=date(2030, 1, 1)) == tmp_path
    assert cic.pinned_codex_home({"codex_home": None}) is None
    assert cic.pinned_codex_home({"codex_home": str(tmp_path), "codex_home_until": "soon"}) is None


def test_codex_home_resolution_order(
    three_seats: SeatFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """env $CODEX_HOME > an active pin > the ranking, on REGISTERED seats only.

    On the ``three_seats`` fixture rather than bare ``tmp_path`` (tp#212): a pin at an
    unregistered path governs nothing since plan D3, and the old test also ranked the
    developer's REAL ``~/.codex`` ahead of its own pin, so it failed on any machine with
    a real Codex login.
    """
    from command_center import codex_in_claude as cic

    three_seats.reorder()  # canonical order: default -> private -> de
    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(cfg_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert cic._codex_home() == Path.home() / ".codex"  # pylint: disable=protected-access
    pinned = three_seats.seats["de"]
    cfg_path.write_text(json.dumps({"codex_home": str(pinned)}), encoding="utf-8")
    assert cic._codex_home() == pinned  # pylint: disable=protected-access
    assert cic.codex_exec_env({})["CODEX_HOME"] == str(pinned)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "explicit"))
    assert cic._codex_home() == tmp_path / "explicit"  # pylint: disable=protected-access
    assert cic.codex_exec_env()["CODEX_HOME"] == str(tmp_path / "explicit")


def test_cmd_home_sets_and_clears_pin(
    three_seats: SeatFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The pin round-trip, on a REGISTERED seat (tp#212 / plan D3).

    ``de`` is one of the fixture's configured logins; an unregistered path is refused
    outright now (see ``test_cmd_home_refuses_an_unregistered_path``), so this test can
    no longer use a bare ``tmp_path`` directory — and it no longer competes with the
    developer's real ``~/.codex`` for the top of the ranking.
    """
    import argparse

    from command_center import codex_in_claude as cic

    three_seats.reorder()
    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(cfg_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    home = three_seats.seats["de"]
    auth = home / "auth.json"
    saved_auth = auth.read_text(encoding="utf-8")
    auth.unlink()
    # A pin in the PAST reads back as "expired", so the date must stay in the future: the
    # literal "2026-09-07" this test used went stale the day after it was written.
    until = (date.today() + timedelta(days=30)).isoformat()
    ns = argparse.Namespace(path=str(home), until=until, clear=False, json=False)
    assert cic.cmd_home(ns) == cic.EX_USAGE  # no auth.json yet
    auth.write_text(saved_auth, encoding="utf-8")
    assert cic.cmd_home(ns) == cic.EX_OK
    out = capsys.readouterr().out
    assert str(home) in out and f"until {until}" in out
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["codex_home"] == str(home) and saved["codex_home_until"] == until
    bad = argparse.Namespace(path=str(home), until="next monday", clear=False, json=False)
    assert cic.cmd_home(bad) == cic.EX_USAGE
    assert (
        cic.cmd_home(argparse.Namespace(path=None, until=None, clear=True, json=False)) == cic.EX_OK
    )
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["codex_home"] is None


def test_cmd_home_refuses_an_unregistered_path(
    three_seats: SeatFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pin outside the seat registry is refused, with the enrollment hint (plan D3)."""
    import argparse

    from command_center import codex_in_claude as cic

    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(cfg_path))
    stray = tmp_path / "codex-stray"
    stray.mkdir()
    (stray / "auth.json").write_text("{}", encoding="utf-8")
    ns = argparse.Namespace(path=str(stray), until=None, clear=False, json=False)
    assert cic.cmd_home(ns) == cic.EX_USAGE
    err = capsys.readouterr().err
    assert "is not a registered seat" in err
    assert 'codex_homes_extra = ["stray=' in err
    assert not cfg_path.exists()  # nothing was written
    _ = three_seats


def test_home_ignores_a_preexisting_unregistered_pin(
    three_seats: SeatFixture, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pin written before the enrollment rule is REPORTED and ignored, never obeyed."""
    import argparse

    from command_center import codex_in_claude as cic

    stray = tmp_path / "codex-legacy"
    stray.mkdir()
    (stray / "auth.json").write_text("{}", encoding="utf-8")
    cic.save_config({"codex_home": str(stray), "codex_home_until": None})
    assert cic.pin_active() is False
    assert (
        cic.cmd_home(argparse.Namespace(path=None, until=None, clear=False, json=False))
        == cic.EX_OK
    )
    captured = capsys.readouterr()
    assert "(pin ignored: not a registered seat)" in captured.out
    assert "is not a registered seat — ignored (clear with -c)" in captured.err
    # the effective home is a real seat, never the stray path
    assert str(stray) not in captured.out.splitlines()[0].split("[")[0]
    _ = three_seats


def test_cmd_home_json_labels_a_codex_homes_extra_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`home -j` names a pin at a `codex_homes_extra` login by ITS label, not "default".

    The label is the seat's vocabulary everywhere (`codex:de` quota row, `codex-usage
    -a de`); before `codex_homes_extra` existed such a home was unknown to
    `_canonical_codex_homes`, so the pin reported the default seat's label.
    """
    import argparse

    from command_center import codex_in_claude as cic
    from command_center import config, usage

    extra = tmp_path / "codex-de"
    extra.mkdir()
    (extra / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setattr(config, "codex_home_private", lambda: None)
    monkeypatch.setattr(config, "codex_homes_extra", lambda: {"de": extra})
    monkeypatch.setattr(usage, "codex_account_email", lambda _h: "")
    monkeypatch.setattr(usage, "read_codex_usage", lambda _n=None, _h=None: None)

    assert cic.cmd_home(argparse.Namespace(path=str(extra), until="2099-09-07", clear=False)) == (
        cic.EX_OK
    )
    capsys.readouterr()
    assert cic.cmd_home(argparse.Namespace(path=None, until=None, clear=False, json=True)) == (
        cic.EX_OK
    )
    reported = json.loads(capsys.readouterr().out)
    assert reported["home"] == str(extra)
    assert reported["label"] == "de"
    assert reported["source"].startswith("config pin")


def test_codex_home_fails_over_when_default_seat_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No pin + a hold on the team seat ⇒ delegation bills the private seat.

    The selector (quota.select_codex_account) is the ONE decider: holds/blocks exclude
    a seat before the pin or the default order get a say.
    """
    from command_center import config, quota, usage

    engine = _load_engine()
    private = tmp_path / "codex-private"
    private.mkdir()
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(tmp_path / "config.json"))  # no pin
    monkeypatch.setattr(config, "codex_home_private", lambda: private)
    monkeypatch.setattr(usage, "codex_account_email", lambda _h: "")
    monkeypatch.setattr(usage, "read_codex_usage", lambda _n=None, _h=None: None)
    quota.record_block(
        "codex",
        blocked_until=int(time.time()) + 3600,
        kind=quota.KIND_HOLD,
        reason="team seat reserved",
    )
    assert engine._codex_home() == private


# ---- tp#2672 B3: the debate START reserve is the measured cost of one whole DEBATE ----
_WEEK = "10080"


def _week_cost_row(
    ts: int, seat: str, delta: float, *, debate_id: str = "", rnd: int | None = None
) -> dict[str, object]:
    """One measured debate attempt costing *delta* % of *seat*'s week."""
    resets = _HEADROOM_NOW + 5 * 86_400
    row: dict[str, object] = {
        "ts": ts,
        "purpose": "debate",
        "model": "m",
        "effort": "high",
        "seat": seat,
        "before": {
            _WEEK: {"used_percent": 10.0, "resets_at": resets},
            "_meta": {"n": 0},
        },
        "after": {
            _WEEK: {"used_percent": 10.0 + delta, "resets_at": resets},
            "_meta": {"n": 1},
        },
    }
    if debate_id:
        row["debate_id"] = debate_id
        if rnd is not None:
            row["debate_round"] = rnd
    return row


def _write_costs(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict]
) -> None:
    path = tmp_path / "cost-history.jsonl"
    monkeypatch.setenv("CODEX_IN_CLAUDE_COST_LOG", str(path))
    monkeypatch.setattr(cic.time, "time", lambda: float(_HEADROOM_NOW))
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _close(debate_id: str, rounds: list[int], start: str, final: str = "") -> None:
    """Append the ``debate_closed`` marker the debate driver writes via ``record-run``."""
    from command_center import codex_ledger  # pylint: disable=import-outside-toplevel

    codex_ledger.append_rows(
        [
            codex_ledger.validate_row(
                {
                    "provider": "codex",
                    "seat": start,
                    "purpose": "marker",
                    "outcome": "debate_closed",
                    "ok": True,
                    "ms": 0,
                    "debate_id": debate_id,
                    "round_numbers": rounds,
                    "start_seat": start,
                    "final_seat": final or start,
                }
            )
        ]
    )


def _ledger_attempt(ts: int, seat: str, session: str, debate_id: str = "") -> dict[str, object]:
    from command_center import codex_ledger  # pylint: disable=import-outside-toplevel

    row: dict[str, object] = {
        "ts": codex_ledger._iso(ts),  # noqa: SLF001
        "provider": "codex",
        "seat": seat,
        "id": f"codex:{seat}",
        "attempt_id": codex_ledger.new_attempt_id(),
        "purpose": "debate",
        "outcome": "ok",
        "ok": True,
        "ms": 1000,
        "session": session,
    }
    if debate_id:
        row["debate_id"] = debate_id
    return row


def _one_round_debates(seat: str, costs: list[float], *, start_ts: int) -> list[dict]:
    """One closed, one-round (``[1]``) debate per cost, ``debate_id`` ``<seat>-<i>``."""
    rows = []
    for index, cost in enumerate(costs):
        debate_id = f"{seat}-{index}"
        rows.append(_week_cost_row(start_ts + index * 60, seat, cost, debate_id=debate_id, rnd=1))
        _close(debate_id, [1], seat)
    return rows


def test_debate_reserve_from_debate_sums(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """25 closed debates of one seat costing 1..25: 1.1 x nearest-rank P95 (24)."""
    rows = _one_round_debates("de", [float(n) for n in range(1, 26)], start_ts=_HEADROOM_NOW - 9000)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    reserve, source = cic._debate_weekly_reserve("de")  # noqa: SLF001
    assert (reserve, source) == (pytest.approx(1.1 * 24), "learned-seat")
    # pooled (no seat) is the same 25 debates here
    assert cic._debate_weekly_reserve() == (pytest.approx(1.1 * 24), "learned")  # noqa: SLF001


@pytest.mark.parametrize(
    ("own", "expected"), [(19, (33.0, "learned")), (20, (11.0, "learned-seat"))]
)
def test_debate_reserve_per_seat_threshold(
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    own: int,
    expected: tuple[float, str],
) -> None:
    """de's own debates count from 20 on; below that the pool (default's 30 % debates)."""
    rows = _one_round_debates("de", [10.0] * own, start_ts=_HEADROOM_NOW - 9000)
    rows += _one_round_debates("default", [30.0] * 10, start_ts=_HEADROOM_NOW - 4000)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    reserve, source = cic._debate_weekly_reserve("de")  # noqa: SLF001
    assert (reserve, source) == (pytest.approx(expected[0]), expected[1])


def test_debate_reserve_bootstrap_and_bounds(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Below 10 pooled debates the bootstrap 35 %; the learned value is bounded 5..60."""
    rows = _one_round_debates("de", [3.0] * 9, start_ts=_HEADROOM_NOW - 9000)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    assert cic._debate_weekly_reserve("de") == (35.0, "bootstrap")  # noqa: SLF001
    rows += _one_round_debates("default", [3.0], start_ts=_HEADROOM_NOW - 100)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    assert cic._debate_weekly_reserve("de") == (5.0, "learned")  # noqa: SLF001  # 3.3 -> 5
    hist = cic.DebateHistory(debates={"de": [80.0] * 20})
    assert cic._debate_weekly_reserve("de", history=hist) == (60.0, "learned-seat")  # noqa: SLF001


def test_failover_debate_attributed_to_start_seat(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rounds on de then default: ONE sum (every seat's attempts), counted for de only."""
    t0 = _HEADROOM_NOW - 7200
    rows = [
        _week_cost_row(t0, "de", 3.0, debate_id="d1", rnd=0),
        _week_cost_row(t0 + 600, "de", 1.0, debate_id="d1", rnd=1),
        _week_cost_row(t0 + 650, "default", 2.0, debate_id="d1", rnd=1),  # the failover hop
        _week_cost_row(t0 + 1200, "default", 1.5, debate_id="d1", rnd=2),
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("d1", [0, 1, 2], "de", "default")
    hist = cic.load_debate_history()
    assert hist.debates == {"de": [pytest.approx(7.5)]}
    assert hist.debate_costs("default") == []


def test_gapped_round_numbers_not_counted(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``[0, 2]`` (round 1 unrecorded) and a round without a measured delta are dropped."""
    t0 = _HEADROOM_NOW - 7200
    unmeasured = _week_cost_row(t0 + 900, "de", 2.0, debate_id="d2", rnd=2)
    unmeasured["after"] = unmeasured["before"]  # no new reading: no delta
    rows = [
        _week_cost_row(t0, "de", 3.0, debate_id="d1", rnd=0),
        _week_cost_row(t0 + 600, "de", 2.0, debate_id="d1", rnd=2),
        _week_cost_row(t0 + 700, "de", 2.0, debate_id="d2", rnd=1),
        unmeasured,
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("d1", [0, 2], "de")
    _close("d2", [1, 2], "de")
    assert cic.load_debate_history().debates == {}


def test_blind_and_non_blind_debates_both_counted(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A debate with a blind round 0 (``[0, 1, 2]``) and one without (``[1, 2]``)."""
    t0 = _HEADROOM_NOW - 7200
    rows = [
        _week_cost_row(t0, "de", 2.0, debate_id="blind", rnd=0),
        _week_cost_row(t0 + 60, "de", 1.0, debate_id="blind", rnd=1),
        _week_cost_row(t0 + 120, "de", 2.0, debate_id="blind", rnd=2),
        _week_cost_row(t0 + 180, "de", 1.0, debate_id="plain", rnd=1),
        _week_cost_row(t0 + 240, "de", 1.0, debate_id="plain", rnd=2),
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("blind", [0, 1, 2], "de")
    _close("plain", [1, 2], "de")
    assert sorted(cic.load_debate_history().debate_costs("de")) == [2.0, 5.0]


def test_open_debate_not_counted(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rounds with a ``debate_id`` but no ``debate_closed`` marker never count."""
    t0 = _HEADROOM_NOW - 7200
    rows = [
        _week_cost_row(t0, "de", 2.0, debate_id="open", rnd=1),
        _week_cost_row(t0 + 60, "de", 2.0, debate_id="open", rnd=2),
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    hist = cic.load_debate_history()
    assert hist.debates == {}
    assert hist.round_costs("de") == [2.0, 2.0]  # still per-round evidence


def test_two_debates_same_session_and_dir_stay_separate(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two interleaved debates of one session: the ``debate_id`` keeps them apart."""
    t0 = _HEADROOM_NOW - 7200
    rows = [
        _week_cost_row(t0, "de", 1.0, debate_id="a", rnd=1),
        _week_cost_row(t0 + 30, "de", 4.0, debate_id="b", rnd=1),
        _week_cost_row(t0 + 60, "de", 1.0, debate_id="a", rnd=2),
        _week_cost_row(t0 + 90, "de", 4.0, debate_id="b", rnd=2),
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("a", [1, 2], "de")
    _close("b", [1, 2], "de")
    assert sorted(cic.load_debate_history().debate_costs("de")) == [2.0, 8.0]


def test_legacy_association_rejects_collisions(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy rows join exactly ONE same-seat ledger attempt within 90 s, then group by
    session with a 3 h gap; two candidates (or one attempt claimed twice) drop the row."""
    from command_center import codex_ledger  # pylint: disable=import-outside-toplevel

    t0 = _HEADROOM_NOW - 80_000
    later = t0 + 4 * 3600  # > 3 h after the first group: a second debate
    rows = [
        _week_cost_row(t0, "de", 2.0),  # joins s1 alone
        _week_cost_row(t0 + 600, "de", 3.0),  # joins s1 alone, same debate
        _week_cost_row(later, "de", 4.0),  # joins s1 again, a NEW debate (gap)
        _week_cost_row(t0 + 20_000, "de", 50.0),  # two ledger candidates: dropped
        _week_cost_row(t0 + 30_000, "default", 60.0),  # claims one attempt ...
        _week_cost_row(t0 + 30_030, "default", 70.0),  # ... with this row: both dropped
        _week_cost_row(t0 + 40_000, "default", 80.0),  # the only attempt is another seat's
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    ledger = [
        _ledger_attempt(t0 + 5, "de", "s1"),
        _ledger_attempt(t0 + 605, "de", "s1"),
        _ledger_attempt(later + 5, "de", "s1"),
        _ledger_attempt(t0 + 20_010, "de", "s2"),
        _ledger_attempt(t0 + 20_050, "de", "s2"),
        _ledger_attempt(t0 + 30_015, "default", "s3"),
        _ledger_attempt(t0 + 40_005, "de", "s4"),
    ]
    codex_ledger.append_rows(ledger)
    hist = cic.load_debate_history()
    assert hist.debates == {"de": [5.0, 4.0]}


def test_debate_history_unreadable_is_bootstrap(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_IN_CLAUDE_COST_LOG", str(tmp_path))  # a directory: unreadable
    assert cic._debate_weekly_reserve("de") == (35.0, "bootstrap")  # noqa: SLF001
    assert cic._round_reserve("de") == (10.0, "bootstrap")  # noqa: SLF001


def _ten_round_rows() -> list[dict]:
    """Ten measured per-attempt 7d deltas, nearest-rank P95 = 4."""
    deltas = [1.0, 1.0, 2.0, 2.0, 2.0, 3.0, 3.0, 3.0, 3.0, 4.0]
    return [_week_cost_row(_HEADROOM_NOW - 50_000 + i * 60, "de", d) for i, d in enumerate(deltas)]


def test_write_floor_unchanged_by_debate_reserve(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write floor is the pooled one-round reserve, 1.1 x the per-attempt P95 —
    closing the same rounds into debates (big debate sums) moves it not at all;
    bootstrap 10 % below ten rounds."""
    rows = _ten_round_rows()
    _write_costs(cic, tmp_path, monkeypatch, rows[:9])
    assert cic.write_floor_percent() == 10.0
    _write_costs(cic, tmp_path, monkeypatch, rows)
    assert cic.write_floor_percent() == pytest.approx(4.4)
    for index, row in enumerate(rows):  # the same ten rounds as two closed debates
        row["debate_id"], row["debate_round"] = f"d{index // 5}", index % 5
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("d0", [0, 1, 2, 3, 4], "de")
    _close("d1", [0, 1, 2, 3, 4], "de")
    assert sorted(cic.load_debate_history().debate_costs("de")) == [8.0, 16.0]
    assert cic.write_floor_percent() == pytest.approx(4.4)


def test_headroom_reserve_formula_unchanged(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The OFFLOAD reserve keeps 3 x P95 of a round x 1.10; the debate reserve differs."""
    rows = _ten_round_rows()
    _write_costs(cic, tmp_path, monkeypatch, rows)
    assert cic._headroom_reserve(10080) == (pytest.approx(13.2), "learned")  # noqa: SLF001
    assert cic.headroom_reserve_percent(10080) == pytest.approx(13.2)
    rows += _one_round_debates("de", [4.0] * 10, start_ts=_HEADROOM_NOW - 9000)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    # ten closed one-round 4 % debates: the round P95 is still 4 → 13.2 for the offload
    # reserve, while the debate START reserve is 1.1 x 4 = 4.4 → its 5 % floor
    assert cic._headroom_reserve(10080) == (pytest.approx(13.2), "learned")  # noqa: SLF001
    assert cic._debate_weekly_reserve("de") == (5.0, "learned")  # noqa: SLF001


def test_round_reserve_per_seat_from_twenty_rounds(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The continue gate's one-round reserve: the seat's own from 20 rounds, else pooled."""
    hist = cic.DebateHistory(rounds={"de": [1.0] * 19, "default": [9.0] * 10})
    assert cic._round_reserve("de", history=hist) == (pytest.approx(9.9), "learned")  # noqa: SLF001
    hist.rounds["de"].append(1.0)
    assert cic._round_reserve("de", history=hist) == (
        pytest.approx(1.1),
        "learned-seat",
    )  # noqa: SLF001
    _ = (tmp_path, monkeypatch)
