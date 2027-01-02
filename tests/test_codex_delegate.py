"""Tests for the codex-in-claude engine and the future-job codex launch wiring.

The engine now lives inside the package as ``command_center.codex_in_claude`` (the
``codex-in-claude`` console entry point; the repo-root ``codex-in-claude.py`` is a thin
PATH-compat shim). Tests avoid any live Codex call: subprocess and the model catalog are
monkeypatched.
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from delegatestub import _HEADROOM_NOW, _seat_auth
from seatfixture import rate_window, write_token_count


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
    # A weekly window seven hours after its reading: refused, and the reason says how old.
    snapshot = usage.Usage(
        captured_at=_HEADROOM_NOW - 7 * 3600,
        five_hour=None,
        seven_day=usage.Window(used_percentage=5.0, resets_at=_HEADROOM_NOW + 86400),
    )
    decision = cic.codex_headroom(now=_HEADROOM_NOW)
    assert decision["state"] == "unknown"
    assert decision["reason"].endswith("older than 6h (7h)")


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
def test_headroom_cli_json_and_exit_codes(  # pylint: disable=too-many-positional-arguments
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
    stamp = datetime.fromtimestamp(captured_at, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    write_token_count(
        home / "sessions/2033/05/18/rollout-cost.jsonl",
        rate_window(pct, resets_at, 300),
        None,
        timestamp=stamp,
    )


def _live_reading(home: Path, *, pct: float, captured_at: int, resets_at: int) -> None:
    from command_center import usage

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
