"""Usage snapshots: Copilot and agy usage, and the ANSI usage bar."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from rich.cells import cell_len
from usagestub import (
    _NOW,
)

from command_center import usage

# A realistic per-user enhanced-billing usage payload (verified shape): the current
# month carries Copilot "AI Credits" line-items (net 0 => covered by the subscription).
_COPILOT_API = {
    "usageItems": [
        {
            "product": "copilot",
            "sku": "Copilot AI Credits",
            "quantity": 4.0,
            "unitType": "AICredits",
            "grossAmount": 0.04,
            "netAmount": 0.0,
        },
        {
            "product": "copilot",
            "sku": "Copilot AI Credits",
            "quantity": 2.5,
            "unitType": "AICredits",
            "grossAmount": 0.025,
            "netAmount": 0.0,
        },
        {
            "product": "actions",
            "sku": "Actions Linux",
            "quantity": 99.0,
            "unitType": "Minutes",
            "grossAmount": 0.6,
            "netAmount": 0.6,
        },
    ]
}


def test_summarize_copilot_sums_only_copilot_rows() -> None:
    items = [i for i in _COPILOT_API["usageItems"] if i["product"] == "copilot"]
    snap = usage._summarize_copilot(items, 2026, 6, _NOW)
    assert snap.sku == "AI Credits"  # "Copilot " prefix stripped
    assert snap.unit == "AI credits"
    assert snap.quantity == pytest.approx(6.5)  # only copilot rows, not actions
    assert snap.gross == pytest.approx(0.065)
    assert snap.net == 0.0  # covered


def test_summarize_copilot_empty_is_zero() -> None:
    snap = usage._summarize_copilot([], 2026, 6, _NOW)
    assert snap.quantity == 0.0 and snap.sku == "" and snap.gross == 0.0


def test_summarize_copilot_headline_is_largest_sku() -> None:
    # A transition month with two SKUs: headline = the larger-count one; cost sums both.
    items = [
        {
            "sku": "Copilot Premium Request",
            "quantity": 300.0,
            "unitType": "Requests",
            "grossAmount": 12.0,
            "netAmount": 0.0,
        },
        {
            "sku": "Copilot AI Credits",
            "quantity": 5.0,
            "unitType": "AICredits",
            "grossAmount": 0.05,
            "netAmount": 0.0,
        },
    ]
    snap = usage._summarize_copilot(items, 2026, 6, _NOW)
    assert snap.sku == "Premium Request" and snap.unit == "premium requests"
    assert snap.quantity == 300.0
    assert snap.gross == pytest.approx(12.05)  # both SKUs in the cost line


def test_copilot_usage_roundtrip_and_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    snap = usage.CopilotUsage(
        captured_at=_NOW,
        year=2026,
        month=6,
        sku="AI Credits",
        unit="AI credits",
        quantity=8.84,
        gross=0.0884,
        net=0.0,
        premium_used=30.0,
        premium_quota=300,
        premium_reset_at=_NOW + 4 * 86400,  # 4 days out
        credit_quota=300,  # explicit so the bar math is independent of the default
    )
    usage._write_copilot_usage(snap)
    back = usage.read_copilot_usage()
    assert back is not None and back.quantity == pytest.approx(8.84)
    assert back.premium_used == pytest.approx(30.0) and back.premium_quota == 300
    assert back.credit_quota == 300  # round-trips
    plain = usage.render_copilot_usage(back, now=_NOW).plain
    # AI-Credit seat: premium requests are retired (that meter reads 0), so the bar is
    # drawn from credits ÷ credit_quota, embossing the live credit count. The
    # "Premium requests" title and the standalone AI-credit/cost line stay gone.
    assert "Premium requests" not in plain and "covered" not in plain
    assert "3%" in plain  # 8.84 / 300 ≈ 3%
    assert "8.8/300cr" in plain  # credits used *and* the denominator embossed in the bar
    assert "Resets in 4d" in plain  # reset embossed in the bar
    for line in plain.splitlines():
        assert len(line) == usage._CARD_INNER_WIDTH

    # Fallback: a premium-request month (the head SKU is Requests, not AI Credits)
    # still draws the premium-request bar.
    pr = usage.CopilotUsage(
        captured_at=_NOW,
        year=2026,
        month=3,
        sku="Premium Request",
        unit="premium requests",
        quantity=300.0,
        gross=12.0,
        net=0.0,
        premium_used=300.0,
        premium_quota=300,
        premium_reset_at=_NOW + 4 * 86400,
        credit_quota=300,
    )
    pr_plain = usage.render_copilot_usage(pr, now=_NOW).plain
    assert "100%" in pr_plain  # 300 / 300 premium requests
    assert "cr" not in pr_plain  # no AI-credit emboss in premium-request mode


def test_copilot_usage_render_empty_placeholder() -> None:
    plain = usage.render_copilot_usage(None, now=_NOW).plain
    assert "copilot-usage" in plain


def test_copilot_usage_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert usage.copilot_usage_stale(900, now=_NOW) is True  # no cache yet
    usage._write_copilot_usage(
        usage.CopilotUsage(_NOW, 2026, 6, "AI Credits", "AI credits", 1.0, 0.01, 0.0)
    )
    fresh_now = int(Path(usage._copilot_usage_path()).stat().st_mtime) + 10
    assert usage.copilot_usage_stale(900, now=fresh_now) is False
    assert usage.copilot_usage_stale(900, now=fresh_now + 1000) is True


def test_claim_copilot_refresh_no_files_is_stale_and_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No cache and no attempt stamp: stale, and the first claim wins and stamps."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert not usage._copilot_usage_path().exists()
    assert not usage._copilot_attempt_path().exists()
    assert usage.copilot_usage_stale(300, now=_NOW) is True
    assert usage.claim_copilot_refresh(300, now=_NOW) is True
    assert usage._copilot_attempt_path().read_text(encoding="utf-8").strip() == str(_NOW)
    # The claim never creates the cache itself.
    assert not usage._copilot_usage_path().exists()


def test_claim_copilot_refresh_failed_fetch_backs_off_for_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing fetch writes no cache, yet the attempt keeps it fresh until the window ends."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert usage.claim_copilot_refresh(300, now=_NOW) is True
    # …the fetch fails (gh unusable): nothing written. Every later tick in the window:
    for dt in (1, 5, 60, 299):
        assert usage.copilot_usage_stale(300, now=_NOW + dt) is False
        assert usage.claim_copilot_refresh(300, now=_NOW + dt) is False
    # The window passed: exactly one retry is claimed, then the back-off resumes.
    assert usage.copilot_usage_stale(300, now=_NOW + 300) is True
    assert usage.claim_copilot_refresh(300, now=_NOW + 300) is True
    assert usage.claim_copilot_refresh(300, now=_NOW + 301) is False


def test_claim_copilot_refresh_success_path_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful fetch keeps its own mtime/captured_at; a later claim never rewrites it."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    old = _NOW - 10_000
    assert usage.claim_copilot_refresh(900, now=old) is True
    usage._write_copilot_usage(
        usage.CopilotUsage(old, 2026, 6, "AI Credits", "AI credits", 1.0, 0.01, 0.0)
    )
    cache = usage._copilot_usage_path()
    os.utime(cache, (old, old))
    before = cache.read_bytes()
    # Old cache and old attempt: stale, the claim wins but the cache stays byte-identical.
    assert usage.copilot_usage_stale(900, now=_NOW) is True
    assert usage.claim_copilot_refresh(900, now=_NOW) is True
    assert cache.read_bytes() == before
    assert int(cache.stat().st_mtime) == old
    snap = usage.read_copilot_usage()
    assert snap is not None
    assert snap.captured_at == old
    # A fresh cache (newer than the attempt) is what keeps it fresh after a success.
    os.utime(cache, (_NOW + 50, _NOW + 50))
    assert usage.copilot_usage_stale(900, now=_NOW + 900) is False
    assert usage.copilot_usage_stale(900, now=_NOW + 950) is True


def test_claim_copilot_refresh_corrupt_stamp_falls_back_to_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable attempt stamp is ignored (the cache mtime decides) and then replaced."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    stamp = usage._copilot_attempt_path()
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("not-a-number\n", encoding="utf-8")
    assert usage.copilot_usage_stale(300, now=_NOW) is True
    assert usage.claim_copilot_refresh(300, now=_NOW) is True
    assert usage.copilot_usage_stale(300, now=_NOW + 1) is False


def test_claim_copilot_refresh_concurrent_claimants_one_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TUI and daemon claiming at the same instant: the flock serializes, exactly one wins."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    usage._copilot_attempt_path().parent.mkdir(parents=True, exist_ok=True)
    n = 8
    barrier = threading.Barrier(n)
    results: list[bool] = []
    lock = threading.Lock()

    def _claim() -> None:
        barrier.wait()
        won = usage.claim_copilot_refresh(300, now=_NOW)
        with lock:
            results.append(won)

    threads = [threading.Thread(target=_claim) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False] * (n - 1) + [True]


def test_claim_copilot_refresh_unwritable_home_never_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError on the lock/stamp answers False (no spawn) instead of raising."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))

    def _boom(*_a: object, **_k: object) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(usage.tempfile, "mkstemp", _boom)
    assert usage.claim_copilot_refresh(300, now=_NOW) is False
    assert not usage._copilot_attempt_path().exists()


# The seat's own quota endpoint — the only authoritative denominator. A trimmed copy of
# `/copilot_internal/user` for a faculty/individual seat that has burnt its month.
_COPILOT_SEAT = {
    "copilot_plan": "individual",
    "quota_reset_date_utc": "2026-09-01T00:00:00.000Z",
    "quota_snapshots": {
        "chat": {"unlimited": True, "entitlement": 0, "credits_used": 0},
        "premium_interactions": {
            "unlimited": False,
            "entitlement": 1500,
            "credits_used": 1505,
            "remaining": -6,
            "percent_remaining": 0.0,
        },
    },
}


def _fake_gh(monkeypatch: pytest.MonkeyPatch, stdout: str) -> None:
    """Stub `subprocess.run` inside usage.py to answer one `gh api` call with *stdout*."""

    def run(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["gh"], returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(usage.subprocess, "run", run)


def test_fetch_copilot_quota_reads_seat_entitlement(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_gh(monkeypatch, json.dumps(_COPILOT_SEAT))
    assert usage._fetch_copilot_quota("gh") == (1500, 1505.0)


@pytest.mark.parametrize(
    "payload",
    [
        "not json at all",
        json.dumps({}),  # no quota_snapshots
        json.dumps({"quota_snapshots": {"premium_interactions": {"unlimited": True}}}),
        json.dumps({"quota_snapshots": {"premium_interactions": {"entitlement": 0}}}),
    ],
)
def test_fetch_copilot_quota_degrades_to_none(
    monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    """Unusable answers keep the configured fallback rather than inventing a denominator."""
    _fake_gh(monkeypatch, payload)
    assert usage._fetch_copilot_quota("gh") is None


def test_copilot_render_uses_live_meter_and_real_quota() -> None:
    """A consumed seat reads 100%, not 50% against a guessed budget (the 2026-08 bug).

    `quantity` (billing endpoint, up to a day stale) is 1497.7 and the guessed budget was
    3000 — which drew a half-full bar on a seat that was actually over its 1500 credits.
    """
    snap = usage.CopilotUsage(
        captured_at=_NOW,
        year=2026,
        month=8,
        sku="AI Credits",
        unit="AI credits",
        quantity=1497.693635,
        gross=14.98,
        net=0.0,
        premium_used=0.0,
        premium_quota=300,
        premium_reset_at=_NOW + 3 * 86400,
        credit_quota=1500,
        credits_used=1505.0,
        quota_source="api",
    )
    plain = usage.render_copilot_usage(snap, now=_NOW).plain
    assert "100%" in plain  # 1505 / 1500 — over quota, clamped bar, honest percentage
    assert "1505/1500cr" in plain  # numerator and denominator both on the card
    for line in plain.splitlines():
        assert len(line) == usage._CARD_INNER_WIDTH


def test_copilot_render_falls_back_to_billing_quantity() -> None:
    """Without the live meter (`credits_used == 0`) the billing quantity still draws."""
    snap = usage.CopilotUsage(
        captured_at=_NOW,
        year=2026,
        month=8,
        sku="AI Credits",
        unit="AI credits",
        quantity=750.0,
        gross=7.5,
        net=0.0,
        premium_reset_at=_NOW + 3 * 86400,
        credit_quota=1500,
    )
    plain = usage.render_copilot_usage(snap, now=_NOW).plain
    assert "50%" in plain and "750/1500cr" in plain


def test_has_active_work_matches_status_enum() -> None:
    from command_center.models import Status

    # The raw-string set stays in lock-step with the two "actively working" statuses.
    assert usage._ACTIVE_STATUS_VALUES == {Status.WORKING.value, Status.SNOOZED.value}
    assert usage.has_active_work(["idle", "working", "parked"]) is True
    assert usage.has_active_work(["idle", "snoozed"]) is True
    assert usage.has_active_work(["idle", "parked", "done", "waiting_input"]) is False
    assert usage.has_active_work([]) is False


# ── Google Antigravity (`agy`) ────────────────────────────────────────────────

# The live `agy -p /usage --output-format json` shape, captured 2026-09-18. Note
# `remaining_fraction`: every other meter in this module counts what was SPENT, so the
# conversion at the parse boundary is the thing these tests exist to pin.
_AGY_USAGE_JSON = {
    "conversation_id": "",
    "status": "SUCCESS",
    "response": "Gemini Models\tWeekly Limit Remaining\t99%\t2026-09-25T10:07:15Z\n",
    "num_turns": 0,
    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    "command": {
        "name": "usage",
        "data": {
            "description": "Within each group, models share a weekly limit.",
            "groups": [
                {
                    "name": "Gemini Models",
                    "description": "Models within this group: Gemini Flash, Gemini Pro",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.994162380695343,
                            "reset_time": "2026-09-25T10:07:15Z",
                        }
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "description": "Models within this group: Claude Opus, Claude Sonnet, GPT-OSS",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 1,
                            "reset_time": "2026-09-25T10:07:35Z",
                        }
                    ],
                },
            ],
        },
    },
}


def test_agy_usage_parses_remaining_fraction_as_used() -> None:
    """`remaining_fraction` 0.994 is 0.58 % USED — the inversion must happen once, here."""
    snap = usage._parse_agy_usage(_AGY_USAGE_JSON, _NOW)
    assert snap is not None
    gemini = snap.bucket("gemini-weekly")
    third_party = snap.bucket("3p-weekly")
    assert gemini is not None and third_party is not None
    assert gemini.used_percentage == pytest.approx(0.5837619, abs=1e-4)
    assert third_party.used_percentage == pytest.approx(0.0)
    assert gemini.group == "Gemini Models"
    assert gemini.resets_at == int(datetime(2026, 9, 25, 10, 7, 15, tzinfo=UTC).timestamp())


def test_agy_usage_rejects_unusable_payloads() -> None:
    """Anything that cannot yield a bucket is None — never a zero-usage snapshot."""
    assert usage._parse_agy_usage({"status": "ERROR", "command": {}}, _NOW) is None
    assert usage._parse_agy_usage({"status": "SUCCESS"}, _NOW) is None
    assert usage._parse_agy_usage("not a dict", _NOW) is None
    # A group whose bucket carries no numeric remaining_fraction is skipped, and a
    # payload of nothing BUT such groups yields no snapshot at all.
    empty = {"status": "SUCCESS", "command": {"data": {"groups": [{"buckets": [{}]}]}}}
    assert usage._parse_agy_usage(empty, _NOW) is None


def test_agy_usage_roundtrip_and_staleness() -> None:
    snap = usage._parse_agy_usage(_AGY_USAGE_JSON, _NOW)
    assert snap is not None
    usage._write_agy_usage(snap)
    back = usage.read_agy_usage()
    assert back is not None
    assert [b.id for b in back.buckets] == ["gemini-weekly", "3p-weekly"]
    back_bucket = back.bucket("gemini-weekly")
    snap_bucket = snap.bucket("gemini-weekly")
    assert back_bucket is not None
    assert snap_bucket is not None
    assert back_bucket.used_percentage == pytest.approx(snap_bucket.used_percentage)
    assert usage.agy_usage_stale(900, now=int(time.time())) is False
    assert usage.agy_usage_stale(900, now=int(time.time()) + 1000) is True


def test_agy_usage_fetch_failures_leave_the_cache_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No binary / bad exit / unparseable output → None, and nothing is written.

    The whole point: a provider we briefly could not measure must degrade to ``unknown``,
    which the oracle reaches by finding no FRESH snapshot — writing a bogus one instead
    would let a measurement failure masquerade as data.
    """
    monkeypatch.setattr(usage, "_agy_exe", lambda: None)
    assert usage.fetch_agy_usage(_NOW) is None
    assert usage.read_agy_usage() is None

    monkeypatch.setattr(usage, "_agy_exe", lambda: "/bin/echo")
    monkeypatch.setattr(usage, "_run_agy", lambda *a, **k: (1, "", False))
    assert usage.fetch_agy_usage(_NOW) is None
    assert usage.read_agy_usage() is None

    monkeypatch.setattr(usage, "_run_agy", lambda *a, **k: (0, "not json", False))
    assert usage.fetch_agy_usage(_NOW) is None
    assert usage.read_agy_usage() is None
    assert usage.agy_login_needed() is None  # a plain failure is not "signed out"


def test_agy_usage_fetch_writes_the_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage, "_agy_exe", lambda: "/bin/echo")
    monkeypatch.setattr(usage, "_run_agy", lambda *a, **k: (0, json.dumps(_AGY_USAGE_JSON), False))
    snap = usage.fetch_agy_usage(_NOW)
    assert snap is not None
    assert usage.read_agy_usage() is not None


def test_agy_probe_is_headless_and_killed_at_the_login_marker(tmp_path: Path) -> None:
    """A signed-out agy prints the OAuth URL and then waits for the callback: the probe
    must run with the headless env (no browser tab) and kill it at the marker, not sit
    out the wait. A fake agy records its env and would hang for 30 s."""
    fake = tmp_path / "agy"
    env_dump = tmp_path / "env.txt"
    fake.write_text(
        "#!/bin/sh\n"
        f'printf "%s|%s" "$SSH_CONNECTION" "$BROWSER" > "{env_dump}"\n'
        'echo "Authentication required. Please visit the URL to log in:" >&2\n'
        "sleep 30\n"
    )
    fake.chmod(0o755)
    start = time.monotonic()
    rc, _out, login_needed = usage._run_agy([str(fake)], str(tmp_path), 20.0)
    assert time.monotonic() - start < 10
    assert login_needed is True
    assert rc is None
    ssh, browser = env_dump.read_text().split("|")
    assert ssh and browser == "/usr/bin/true"


def test_agy_signed_out_backs_off_until_login_status_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Login marker → recorded; later fetches skip `/usage` and only recheck
    `agy login --status` once per interval; a passing status clears it and probes."""
    monkeypatch.setattr(usage, "_agy_exe", lambda: "/bin/echo")
    calls: list[tuple[str, ...]] = []
    status_rc = {"rc": 1}

    def fake_run(argv: list[str], _cwd: str, _timeout: float) -> tuple[int | None, str, bool]:
        calls.append(tuple(argv[1:]))
        if tuple(argv[1:]) == usage._AGY_STATUS_ARGS:
            return status_rc["rc"], "", status_rc["rc"] != 0
        if status_rc["rc"] == 0:
            return 0, json.dumps(_AGY_USAGE_JSON), False
        return None, "", True

    monkeypatch.setattr(usage, "_run_agy", fake_run)
    now = int(time.time())
    assert usage.fetch_agy_usage(now) is None
    assert usage.agy_login_needed() == now
    assert calls == [usage._AGY_USAGE_ARGS]

    # Within the recheck interval: nothing runs at all.
    calls.clear()
    assert usage.fetch_agy_usage(now + 60) is None
    assert not calls

    # Past it: only the non-interactive status check, still signed out.
    later = now + usage._AGY_LOGIN_RECHECK_SEC + 1
    assert usage.fetch_agy_usage(later) is None
    assert calls == [usage._AGY_STATUS_ARGS]
    assert usage.agy_login_needed() == now  # first detection is kept

    # Signed in again: status passes, the marker goes, the real probe runs.
    calls.clear()
    status_rc["rc"] = 0
    os.utime(usage._agy_login_needed_path(), (0, 0))
    assert usage.fetch_agy_usage(later + 10) is not None
    assert calls == [usage._AGY_STATUS_ARGS, usage._AGY_USAGE_ARGS]
    assert usage.agy_login_needed() is None


# ── the plain-terminal bar (`ccc quota`) ─────────────────────────────────────


def _plain(text: str) -> str:
    """Strip SGR escapes — the only escape shape :func:`usage.ansi_bar` emits."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_ansi_bar_embosses_the_percentage_and_stays_exactly_width() -> None:
    """The figure rides INSIDE the bar — that is what buys the report two bar columns."""
    assert usage.ansi_bar(0, width=13, color=False) == "░" * 11 + "0%"
    assert usage.ansi_bar(40, width=13, color=False) == "█" * 5 + "░" * 5 + "40%"
    assert usage.ansi_bar(100, width=13, color=False) == "█" * 9 + "100%"
    # Out-of-range input is clamped, not rendered as an over-long bar.
    assert usage.ansi_bar(140, width=13, color=False) == "█" * 9 + "100%"
    assert usage.ansi_bar(-5, width=13, color=False) == "░" * 11 + "0%"
    # `label` overrides the figure; "" is a bare bar.
    assert usage.ansi_bar(50, width=10, color=False, label="") == "█" * 5 + "░" * 5


def test_ansi_bar_is_exactly_width_columns_painted_or_not() -> None:
    """The caller pads by the constant, so a bar that is not `width` misaligns the table."""
    for pct in (0, 7, 50, 99.6, 100):
        assert cell_len(usage.ansi_bar(pct, width=13, color=False)) == 13, pct
        assert cell_len(_plain(usage.ansi_bar(pct, width=13))) == 13, pct


def test_ansi_bar_paints_fill_track_and_emboss() -> None:
    """Both backgrounds appear, and stripping the colour leaves the embossed figure."""
    painted = usage.ansi_bar(40, width=13)
    for color in (usage.cli_fill_for_pct(40), usage._TRACK_COLOR):
        r, g, b = usage._hex_rgb(color)
        assert f"48;2;{r};{g};{b}m" in painted
    assert _plain(painted) == " " * 10 + "40%"
    # A full bar has no track run at all, and vice versa — no dangling empty escape.
    assert _plain(usage.ansi_bar(100, width=13)) == " " * 9 + "100%"


def test_cli_fill_is_red_only_when_the_window_is_actually_full() -> None:
    """The report's scale is the ORACLE's, not the cards'.

    A seat at 97 % is `available`; painting it the same red as an exhausted one would
    tell the reader to stop using a rung the very next column tells them to use. So:
    green below the risk threshold, orange while risky, red only at 100 %.
    """
    assert usage.cli_fill_for_pct(0) == usage._FILL_GREEN
    assert usage.cli_fill_for_pct(89.9) == usage._FILL_GREEN
    assert usage.cli_fill_for_pct(90) == usage._FILL_ORANGE
    assert usage.cli_fill_for_pct(97) == usage._FILL_ORANGE
    assert usage.cli_fill_for_pct(99.9) == usage._FILL_ORANGE
    assert usage.cli_fill_for_pct(100) == usage._FILL_RED
    # …and the CARDS keep their own, earlier scale: this must not have moved them.
    assert usage._fill_for_pct(70) == usage._FILL_ORANGE
    assert usage._fill_for_pct(97) == usage._FILL_RED


def test_cli_fill_thresholds_match_the_oracles_own() -> None:
    """The bar is painted in quota's vocabulary; restating them must not let them drift."""
    from command_center import quota

    assert usage._CLI_RISKY_PCT == quota._RISKY_PCT
    assert usage._CLI_FULL_PCT == quota._EXHAUSTED_PCT


_INTERNAL_EXHAUSTED = {
    "quota_reset_date": "2026-12-01",
    "quota_reset_date_utc": "2026-12-01T00:00:00.000Z",
    "quota_snapshots": {
        "premium_interactions": {
            "credits_used": 1506,
            "entitlement": 1500,
            "remaining": -7,
            "percent_remaining": 0,
            "unlimited": False,
        }
    },
}


def _stub_gh_billing_404(monkeypatch: pytest.MonkeyPatch, internal: str | None) -> None:
    """`gh api` stub: user ok, billing endpoints 404, /copilot_internal/user = *internal*."""

    def run(cmd: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
        target = cmd[2]
        if target == "user":
            return subprocess.CompletedProcess(cmd, 0, stdout="someone\n", stderr="")
        if target == "/copilot_internal/user" and internal is not None:
            return subprocess.CompletedProcess(cmd, 0, stdout=internal, stderr="")
        raise subprocess.CalledProcessError(1, cmd, stderr="gh: Not Found (HTTP 404)")

    monkeypatch.setattr(usage, "_gh_exe", lambda: "gh")
    monkeypatch.setattr(usage.subprocess, "run", run)


def test_fetch_copilot_usage_falls_back_to_internal_when_billing_404s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_gh_billing_404(monkeypatch, json.dumps(_INTERNAL_EXHAUSTED))
    now = 1_794_000_000  # 2026-11-06
    snap = usage.fetch_copilot_usage(now=now, credit_quota=1900)
    assert snap is not None
    assert (snap.credits_used, snap.credit_quota, snap.quota_source) == (1506.0, 1500, "api")
    assert snap.premium_reset_at == 1_796_083_200  # 2026-12-01T00:00:00Z
    assert (snap.year, snap.month) == (2026, 11)
    cached = usage.read_copilot_usage()
    assert cached is not None
    assert cached.credits_used == 1506.0


def test_fetch_copilot_usage_derives_used_from_remaining(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"quota_snapshots": {"premium_interactions": {"entitlement": 1500, "remaining": 400}}}
    _stub_gh_billing_404(monkeypatch, json.dumps(payload))
    snap = usage.fetch_copilot_usage(now=1_794_000_000)
    assert snap is not None
    assert snap.credits_used == 1100.0
    # No reset date in the payload: falls back to the 1st of next month.
    assert snap.premium_reset_at == 1_796_083_200


def test_fetch_copilot_usage_none_when_both_sources_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh_billing_404(monkeypatch, None)
    assert usage.fetch_copilot_usage(now=1_794_000_000) is None
