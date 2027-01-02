"""The relay successor's account pick (``ccc quota -n/--next-from``).

The rule (Decision 1 of the lean-relay plan, tp#2149): a successor STAYS on its
predecessor's account. It switches only when the source's figure of a gate window not ended
(``relay_switch_windows``, default the weekly ``seven_day`` only) is at/over the threshold
(``relay_switch_weekly_pct``, default 98 %) or the source is observed blocked, AND the other
account is available with a fresh reading below the threshold on every live gate window.
A five-hour window never triggers a switch by default. Missing or unknown evidence, a stale
alternative or both accounts full means stay. The decision and its evidence are frozen, so a
retry never changes account.

Every failure here is silent and expensive: a successor opened on a full account burns a
request and a relay; one that flaps between accounts on stale numbers loses its cache.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from pathlib import Path

import pytest

from command_center import cli, config, quota, usage

NOW = 1_800_000_000
LABELS = {"work": Path("/accounts/work"), "private": Path("/accounts/private")}


@pytest.fixture(autouse=True)
def _pin_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Own app home, two configured accounts, a frozen clock and no network."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
    (tmp_path / "claude-home" / "command-center").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(quota.config, "claude_config_dirs", lambda: dict(LABELS))
    monkeypatch.setattr("time.time", lambda: float(NOW))


class _Usage:
    """Per-account snapshots plus a counting fake of the one networked refresh."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.snaps: dict[str, usage.Usage] = {}
        self.fetched: list[str] = []
        monkeypatch.setattr(usage, "read_usage", self.snaps.get)
        monkeypatch.setattr(usage, "fetch_claude_usage", self._fetch)

    def _fetch(self, account: str, _now: int | None = None) -> usage.Usage | None:
        self.fetched.append(account)
        return self.snaps.get(account)

    def set(
        self,
        account: str,
        five: float | None,
        seven: float | None,
        *,
        age: int = 30,
        five_resets_in: int = 3600,
    ) -> None:
        def win(pct: float | None, resets_in: int) -> usage.Window | None:
            if pct is None:
                return None
            return usage.Window(used_percentage=pct, resets_at=NOW + resets_in)

        self.snaps[account] = usage.Usage(
            captured_at=NOW - age,
            five_hour=win(five, five_resets_in),
            seven_day=win(seven, 3 * 86400),
        )


@pytest.fixture(name="meter")
def _meter(monkeypatch: pytest.MonkeyPatch) -> _Usage:
    return _Usage(monkeypatch)


def _args(**over: object) -> argparse.Namespace:
    """``ccc quota -n …`` as parsed by the real parser, then *over* applied."""
    args = cli.build_parser().parse_args(["quota", "-n", "work", "-j"])
    for key, value in over.items():
        setattr(args, key, value)
    return args


def _pick(capsys: pytest.CaptureFixture[str], **over: object) -> tuple[int, dict]:
    code = cli.cmd_quota(_args(**over))
    return code, json.loads(capsys.readouterr().out)


def _configure(*lines: str) -> None:
    """Write raw TOML lines to this test's ccc config.toml."""
    path = config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    config.invalidate_config_cache()


# ── the 98 % weekly boundary ─────────────────────────────────────────────────────


def test_quota_pick_stays_at_weekly_97_9(meter: _Usage, capsys: pytest.CaptureFixture[str]) -> None:
    meter.set("work", 20.0, 97.9)
    meter.set("private", 5.0, 5.0)
    code, out = _pick(capsys)
    assert code == 0
    assert (out["account"], out["decision"]) == ("work", "stay")
    assert out["base"] == "work"
    assert out["full"] is False


def test_quota_pick_switches_at_weekly_98_0(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("work", 20.0, 98.0)
    meter.set("private", 5.0, 40.0)
    code, out = _pick(capsys)
    assert code == 0
    assert (out["account"], out["decision"]) == ("private", "switch")
    assert out["version"] == quota.PICK_VERSION
    assert out["threshold_pct"] == 98.0
    assert out["windows"] == ["seven_day"]
    assert out["evidence"]["work"]["gate_max_pct"] == 98.0
    assert out["evidence"]["work"]["live_max_pct"] == 98.0
    assert out["evidence"]["private"]["fresh"] is True


def test_quota_pick_full_five_hour_window_never_switches(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    """Source five-hour 99 %, weekly 50 %: the five-hour window is outside the gate."""
    meter.set("work", 99.0, 50.0)
    meter.set("private", 5.0, 5.0)
    code, out = _pick(capsys)
    assert code == 0
    assert (out["account"], out["decision"]) == ("work", "stay")
    assert out["full"] is False
    assert out["evidence"]["work"]["live_max_pct"] == 99.0
    assert out["evidence"]["work"]["gate_max_pct"] == 50.0


def test_quota_pick_target_at_weekly_98_stays_full(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    """The alternative at the threshold has no room: stay, reported full (exit 1)."""
    meter.set("work", 10.0, 99.0)
    meter.set("private", 10.0, 98.0)
    code, out = _pick(capsys)
    assert code == 1
    assert (out["account"], out["decision"]) == ("work", "stay")
    assert out["full"] is True
    assert "no alternative" in out["reason"]


def test_quota_pick_config_threshold_override(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure("relay_switch_weekly_pct = 95")
    meter.set("work", 10.0, 95.0)
    meter.set("private", 10.0, 94.9)
    code, out = _pick(capsys)
    assert code == 0
    assert (out["account"], out["decision"]) == ("private", "switch")
    assert out["threshold_pct"] == 95.0


def test_quota_pick_config_windows_may_include_five_hour(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure('relay_switch_windows = ["five_hour", "seven_day"]')
    meter.set("work", 99.0, 50.0)
    meter.set("private", 5.0, 5.0)
    code, out = _pick(capsys)
    assert code == 0
    assert (out["account"], out["decision"]) == ("private", "switch")
    assert out["windows"] == ["five_hour", "seven_day"]


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ("relay_switch_weekly_pct = 0", "relay_switch_weekly_pct"),
        ("relay_switch_weekly_pct = 101", "relay_switch_weekly_pct"),
        ('relay_switch_weekly_pct = "98"', "relay_switch_weekly_pct"),
        ("relay_switch_weekly_pct = true", "relay_switch_weekly_pct"),
        ("relay_switch_windows = []", "relay_switch_windows"),
        ('relay_switch_windows = "seven_day"', "relay_switch_windows"),
        ('relay_switch_windows = ["monthly"]', "relay_switch_windows"),
    ],
)
def test_relay_switch_config_validation(
    meter: _Usage, capsys: pytest.CaptureFixture[str], line: str, key: str
) -> None:
    """A bad value fails closed: the policy names the key and the pick exits 2."""
    _configure(line)
    with pytest.raises(config.RelaySwitchError, match=key):
        config.relay_switch_policy()
    meter.set("work", 10.0, 10.0)
    assert cli.cmd_quota(_args()) == 2
    assert key in capsys.readouterr().err


def test_relay_switch_config_defaults_and_bounds() -> None:
    assert config.DEFAULTS["relay_switch_weekly_pct"] == 98
    assert config.DEFAULTS["relay_switch_windows"] == ["seven_day"]
    assert config.relay_switch_policy() == (98.0, ("seven_day",))
    _configure("relay_switch_weekly_pct = 100", 'relay_switch_windows = ["seven_day", "seven_day"]')
    assert config.relay_switch_policy() == (100.0, ("seven_day",))
    _configure("relay_switch_weekly_pct = 1")
    assert config.relay_switch_policy()[0] == 1.0


def test_quota_pick_switches_off_a_blocked_source(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    """An observed rejection blocks the source whatever its meter says."""
    meter.set("work", 10.0, 10.0)
    meter.set("private", 5.0, 5.0)
    quota.record_block(
        "claude:work", blocked_until=NOW + 3600, reason="weekly limit", observed_at=NOW - 60
    )
    code, out = _pick(capsys)
    assert code == 0
    assert (out["account"], out["decision"]) == ("private", "switch")
    assert out["evidence"]["work"]["state"] == quota.BLOCKED


# ── a source with a damaged end, a stale or unknown alternative → stay ───────────


def test_quota_pick_damaged_end_counts_only_while_fresh(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    """An end no window can have (milliseconds) never pins an account as full for a week."""
    meter.set("private", 5.0, 5.0)
    for age, expected in ((60, "private"), (quota.PICK_FRESH_SEC + 1, "work")):
        damaged = usage.Window(used_percentage=99.0, resets_at=(NOW + 86400) * 1000)
        meter.snaps["work"] = usage.Usage(NOW - age, None, damaged)
        code, out = _pick(capsys)
        assert (code, out["account"]) == (0, expected)
    assert "stale" in out["reason"]


def test_quota_pick_stale_alternative_stays_and_exits_1_with_valid_json(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    """Source full, the other side unproven: stay, exit 1, the JSON still parses."""
    meter.set("work", 20.0, 98.0)
    meter.set("private", 5.0, 5.0, age=quota.PICK_FRESH_SEC + 1)
    code, out = _pick(capsys)
    assert code == 1
    assert (out["account"], out["decision"]) == ("work", "stay")
    assert out["evidence"]["private"]["fresh"] is False


def test_quota_pick_unknown_alternative_stays(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("work", 99.0, 99.0)  # no snapshot at all for private
    code, out = _pick(capsys)
    assert code == 1
    assert (out["account"], out["decision"]) == ("work", "stay")
    assert out["evidence"]["private"]["state"] == quota.UNKNOWN


def test_quota_pick_both_full_stays(meter: _Usage, capsys: pytest.CaptureFixture[str]) -> None:
    meter.set("work", 60.0, 99.0)
    meter.set("private", 10.0, 98.5)
    code, out = _pick(capsys)
    assert code == 1
    assert (out["account"], out["decision"]) == ("work", "stay")
    assert "no alternative" in out["reason"]


def test_quota_pick_ignores_a_window_that_already_reset(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 99 % five-hour window past its reset is not live: the alternative has room."""
    _configure('relay_switch_windows = ["five_hour", "seven_day"]')
    meter.set("work", 99.0, 50.0)
    meter.set("private", 99.0, 30.0, five_resets_in=-60)
    code, out = _pick(capsys)
    assert code == 0
    assert (out["account"], out["decision"]) == ("private", "switch")


# ── refresh, override, base resolution ───────────────────────────────────────────


def test_quota_pick_refreshes_each_account_once(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("work", 10.0, 10.0)
    meter.set("private", 10.0, 10.0)
    _pick(capsys)
    assert sorted(meter.fetched) == ["private", "work"]


def test_quota_pick_explicit_override_wins_and_is_logged(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("work", 99.0, 99.0)  # no account with room to yield to
    meter.set("private", 99.0, 99.0)
    code, out = _pick(capsys, account="private")
    assert code == 1  # honoured, but the caller learns the chosen account is full
    assert out["full"] is True
    assert (out["account"], out["decision"]) == ("private", "override")
    assert "-A" in out["reason"]
    assert meter.fetched == []  # an explicit choice needs no fresh evidence


def test_quota_pick_base_may_be_a_config_dir(
    meter: _Usage, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("command_center.accounts.account_label", lambda _d: "work")
    meter.set("work", 10.0, 10.0)
    code, out = _pick(capsys, next_from="/accounts/work")
    assert code == 0
    assert out["base"] == "work"


@pytest.mark.usefixtures("meter")
def test_quota_pick_unknown_base_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.cmd_quota(_args(next_from="nobody")) == 2
    assert "unknown Claude account" in capsys.readouterr().err


def test_quota_pick_text_line(meter: _Usage, capsys: pytest.CaptureFixture[str]) -> None:
    meter.set("work", 10.0, 98.0)
    meter.set("private", 1.0, 1.0)
    assert cli.cmd_quota(_args(json=False)) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("successor account: private (switch: ")


# ── frozen decision: retries never change account ────────────────────────────────


def test_quota_pick_retry_reuses_the_frozen_decision(
    meter: _Usage, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    record = tmp_path / "relay" / "account-pick.json"
    meter.set("work", 10.0, 98.0)
    meter.set("private", 1.0, 1.0)
    code, first = _pick(capsys, freeze=str(record))
    assert code == 0 and first["account"] == "private" and first["frozen"] is False
    assert stat.S_IMODE(os.stat(record).st_mode) == 0o600
    # The world changes: the source drained, the alternative filled up.
    meter.set("work", 1.0, 1.0)
    meter.set("private", 99.0, 99.0)
    meter.fetched.clear()
    code, again = _pick(capsys, freeze=str(record))
    assert code == 0
    assert again["account"] == "private" and again["frozen"] is True
    assert again["decided_at"] == first["decided_at"]
    assert again["evidence"] == first["evidence"]
    assert meter.fetched == []  # a frozen decision is never re-measured


def test_quota_pick_frozen_record_of_another_base_exits_2(
    meter: _Usage, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    record = tmp_path / "account-pick.json"
    meter.set("work", 10.0, 10.0)
    meter.set("private", 10.0, 10.0)
    _pick(capsys, freeze=str(record))
    assert cli.cmd_quota(_args(next_from="private", freeze=str(record))) == 2
    assert "frozen" in capsys.readouterr().err


@pytest.mark.parametrize("version", [1, 3])
def test_quota_pick_older_frozen_record_is_re_decided(
    meter: _Usage, capsys: pytest.CaptureFixture[str], tmp_path: Path, version: int
) -> None:
    """A pick frozen under an older rule is replaced by a fresh decision."""
    record = tmp_path / "account-pick.json"
    old = {"version": version, "base": "work", "account": "private", "decision": "switch"}
    record.write_text(json.dumps(old), encoding="utf-8")
    assert quota.read_frozen_pick(record) is None
    meter.set("work", 99.0, 50.0)  # full only under the old rule
    meter.set("private", 5.0, 5.0)
    code, out = _pick(capsys, freeze=str(record))
    assert code == 0
    assert (out["account"], out["decision"]) == ("work", "stay")
    assert out["version"] == quota.PICK_VERSION and out["frozen"] is False
    assert sorted(meter.fetched) == ["private", "work"]
    assert json.loads(record.read_text(encoding="utf-8"))["version"] == quota.PICK_VERSION
    assert not list(tmp_path.glob(".account-pick.json.*"))  # no temp or retired file left
    code, again = _pick(capsys, freeze=str(record))
    assert again["frozen"] is True and again["decided_at"] == out["decided_at"]


def test_quota_pick_future_version_frozen_record_exits_2(
    meter: _Usage, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    record = tmp_path / "account-pick.json"
    doc = {"version": quota.PICK_VERSION + 1, "base": "work", "account": "work"}
    record.write_text(json.dumps(doc), encoding="utf-8")
    assert cli.cmd_quota(_args(freeze=str(record))) == 2
    assert "malformed" in capsys.readouterr().err
    assert meter.fetched == []


def test_quota_pick_malformed_frozen_record_exits_2(
    meter: _Usage, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    record = tmp_path / "account-pick.json"
    record.write_text("{not json", encoding="utf-8")
    assert cli.cmd_quota(_args(freeze=str(record))) == 2
    assert "frozen" in capsys.readouterr().err
    assert meter.fetched == []


def test_quota_pick_options_need_next_from(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.cmd_quota(_args(next_from=None, account="work")) == 2
    assert "-n/--next-from" in capsys.readouterr().err


# ── claude_accounts_disabled (tp#2558) ───────────────────────────────────────────


def test_quota_pick_disabled_seat_base_with_room_switches_to_enabled(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    """A disabled base can never host the successor, room or not."""
    _configure('claude_accounts_disabled = ["work"]')
    meter.set("work", 5.0, 7.0)
    meter.set("private", 5.0, 40.0)
    code, out = _pick(capsys)
    assert code == 0
    assert (out["account"], out["decision"]) == ("private", "switch")
    assert out["reason"].startswith("source work disabled (claude_accounts_disabled); private")
    assert out["disabled"] == ["work"]
    assert out["full"] is False


def test_quota_pick_disabled_seat_base_takes_first_enabled_without_proof(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    """No enabled label proven to have room: the first enabled one, ``full`` from its evidence."""
    _configure('claude_accounts_disabled = ["work"]')
    meter.set("work", 5.0, 7.0)
    meter.set("private", 5.0, 99.0)
    code, out = _pick(capsys)
    assert code == 1
    assert (out["account"], out["decision"]) == ("private", "switch")
    assert out["full"] is True


def test_quota_pick_disabled_seat_alternative_never_a_target(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    """A full base whose only alternative is disabled stays on the base, full."""
    _configure('claude_accounts_disabled = ["private"]')
    meter.set("work", 20.0, 99.0)
    meter.set("private", 5.0, 5.0)
    code, out = _pick(capsys)
    assert code == 1
    assert (out["account"], out["decision"]) == ("work", "stay")
    assert out["full"] is True
    assert "private" not in out["reason"]


def test_quota_pick_disabled_seat_override_raises(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("work", 20.0, 20.0)
    meter.set("private", 5.0, 5.0)
    rows = quota.claude_rows(LABELS, NOW)
    with pytest.raises(quota.PickError, match="'private' is disabled"):
        quota.pick_account(
            "work",
            rows,
            now=NOW,
            override="private",
            threshold_pct=98.0,
            windows=["seven_day"],
            disabled=["private"],
        )
    _configure('claude_accounts_disabled = ["private"]')
    assert cli.cmd_quota(_args(account="private")) == 2
    assert "disabled (claude_accounts_disabled)" in capsys.readouterr().err


def test_quota_pick_disabled_seat_none_enabled_stays_on_base(
    meter: _Usage, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure('claude_accounts_disabled = ["work", "private"]')
    meter.set("work", 20.0, 20.0)
    meter.set("private", 5.0, 5.0)
    code, out = _pick(capsys)
    assert code == 0
    assert (out["account"], out["decision"]) == ("work", "stay")
    assert out["reason"].endswith("no enabled account")
    assert out["disabled"] == ["private", "work"]


def test_quota_pick_disabled_seat_v2_frozen_record_is_re_decided(
    meter: _Usage, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A v2 pick (decided without the disabled rule) is re-decided."""
    _configure('claude_accounts_disabled = ["private"]')
    record = tmp_path / "account-pick.json"
    old = {"version": 2, "base": "work", "account": "private", "decision": "switch"}
    record.write_text(json.dumps(old), encoding="utf-8")
    assert quota.read_frozen_pick(record) is None
    meter.set("work", 20.0, 99.0)
    meter.set("private", 5.0, 5.0)
    code, out = _pick(capsys, freeze=str(record))
    assert code == 1
    assert (out["account"], out["frozen"]) == ("work", False)
    assert json.loads(record.read_text(encoding="utf-8"))["version"] == quota.PICK_VERSION


@pytest.mark.parametrize(
    ("work", "private"),
    [(20.0, 5.0), (99.0, 5.0), (99.0, 99.0), (None, 5.0)],
)
def test_quota_pick_disabled_seat_default_is_unchanged(
    meter: _Usage, work: float | None, private: float
) -> None:
    """No ``disabled`` passed: the same decision as an empty disabled list."""
    meter.set("work", 20.0, work)
    meter.set("private", 5.0, private)
    rows = quota.claude_rows(LABELS, NOW)
    gate = ["seven_day"]
    plain = quota.pick_account("work", rows, now=NOW, threshold_pct=98.0, windows=gate)
    empty = quota.pick_account("work", rows, now=NOW, threshold_pct=98.0, windows=gate, disabled=[])
    assert plain == empty
    assert plain["disabled"] == []
