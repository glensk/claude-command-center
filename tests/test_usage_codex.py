"""Usage snapshots.

Live Codex usage (account e-mail, wham/usage, app-server fallback, refusal attribution).
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from datetime import date
from email.message import Message
from pathlib import Path

import pytest
from usagestub import (
    _CODEX_PREMIUM_DEPLETED,
    _CODEX_RATE_LIMITS,
    _NOW,
    _FakeOAuthResp,
    _write_codex_rollout,
)

from command_center import usage

# ------------------- live Codex usage (chatgpt.com wham/usage) --------------------- #
# The verified HTTP-200 payload from a blocked account, trimmed to the fields the reader
# touches. Windows are identified by ``limit_window_seconds`` (18000 = the 5h session,
# 604800 = the week), NEVER by primary/secondary position; the refusal reason lives in the
# top-level ``rate_limit_reached_type``.
_WHAM_BLOCKED = {
    "user_id": "user-0123",
    "account_id": "acct-test",
    "email": "alice.example@example.com",
    "plan_type": "team",
    "rate_limit": {
        "allowed": False,
        "limit_reached": True,
        "primary_window": {
            "used_percent": 100,
            "limit_window_seconds": 18000,
            "reset_after_seconds": 705,
            "reset_at": 1788095849,
        },
        "secondary_window": {
            "used_percent": 23,
            "limit_window_seconds": 604800,
            "reset_after_seconds": 548497,
            "reset_at": 1788643641,
        },
    },
    "code_review_rate_limit": None,
    "additional_rate_limits": None,
    "credits": {
        "has_credits": False,
        "unlimited": False,
        "overage_limit_reached": False,
        "balance": None,
    },
    "spend_control": {"reached": False, "individual_limit": None},
    "rate_limit_reached_type": {"type": "workspace_owner_credits_depleted", "details": None},
    "rate_limit_upsell": None,
    "promo": None,
}


_LIVE_NOW = 1788095000  # ~14 min before the 5h window's reset in the payload above


def _write_codex_auth(
    home: Path,
    *,
    email: str | None = "alice.example@example.com",
    auth_mode: str | None = "chatgpt",
    active_until: str | None = None,
) -> None:
    """Write a fabricated ``$CODEX_HOME/auth.json`` (never the developer's real one)."""
    claims: dict[str, object] = {"sub": "user-0123"}
    if email is not None:
        claims["email"] = email
    if active_until is not None:
        claims["https://api.openai.com/auth"] = {"chatgpt_subscription_active_until": active_until}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    data: dict[str, object] = {
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": f"eyJhbGciOiJub25lIn0.{payload}.signature",
            "access_token": "access-token-xyz",
            "refresh_token": "refresh-token-xyz",
            "account_id": "acct-1",
        },
        "last_refresh": "2026-08-30T09:00:00.000Z",
    }
    if auth_mode is not None:
        data["auth_mode"] = auth_mode
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(json.dumps(data), encoding="utf-8")
    usage._codex_email_cache.clear()


def _seed_codex_live(
    home: Path,
    *,
    captured_at: int,
    five: tuple[float, int] | None = (100.0, 1788095849),
    seven: tuple[float, int] | None = (23.0, 1788643641),
    blocked_reason: str = "",
    email: str = "alice.example@example.com",
) -> Path:
    """Write a live-usage cache file for *home* directly (no network)."""
    path = usage._codex_usage_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "captured_at": captured_at,
                "fetched_at": captured_at,
                "home": str(home.expanduser().resolve()),
                "email": email,
                "plan_type": "team",
                "five_hour": ({"used_percentage": five[0], "resets_at": five[1]} if five else None),
                "seven_day": (
                    {"used_percentage": seven[0], "resets_at": seven[1]} if seven else None
                ),
                "blocked_reason": blocked_reason,
                "blocked_at": captured_at if blocked_reason else 0,
            }
        ),
        encoding="utf-8",
    )
    return path


def _fake_wham(monkeypatch: pytest.MonkeyPatch, payload: dict) -> dict:
    """Point ``urlopen`` at *payload*; returns a dict recording the request that was made."""
    seen: dict[str, object] = {}

    def _urlopen(req: object, timeout: float | None = None) -> _FakeOAuthResp:
        seen["url"] = req.full_url  # type: ignore[attr-defined]
        items = req.header_items()  # type: ignore[attr-defined]
        seen["headers"] = {k.lower(): v for k, v in items}
        seen["timeout"] = timeout
        return _FakeOAuthResp(json.dumps(payload).encode())

    monkeypatch.setattr(usage.urllib.request, "urlopen", _urlopen)
    return seen


def test_abbrev_email_shortens_only_the_local_part() -> None:
    """The domain is what tells two accounts apart, so only the local part is squeezed."""
    assert usage.abbrev_email("alice.example@example.com") == "alice…@example.com"
    assert usage.abbrev_email("openai.account@example.org") == "openai…@example.org"
    assert usage.abbrev_email("developer@example.org") == "de…er@example.org"  # >5, undotted
    assert usage.abbrev_email("bob@x.org") == "bob@x.org"  # ≤5 chars: left alone
    assert usage.abbrev_email("not-an-address") == "not-an-address"  # no @: unchanged


def test_codex_account_email_reads_the_id_token_jwt(tmp_path: Path) -> None:
    """The card title's account comes from auth.json's id_token payload (no verification)."""
    home = tmp_path / "codex"
    _write_codex_auth(home)
    assert usage.codex_account_email(home) == "alice.example@example.com"
    assert usage.codex_card_title(home, "t3") == "t3:Codex alice…@example.com"
    # No auth.json (and no home at all) degrade to the plain title instead of raising.
    assert usage.codex_account_email(tmp_path / "absent") is None
    assert usage.codex_card_title(tmp_path / "absent", "t5") == "t5:Codex"
    assert usage.codex_card_title(None, "t5") == "t5:Codex"


def test_codex_card_title_drops_the_prefix_for_a_chordless_card(tmp_path: Path) -> None:
    """A card with no chord (a 4th+ codex_homes_extra login) never shows a bare ``:``."""
    home = tmp_path / "codex"
    _write_codex_auth(home)
    assert usage.codex_card_title(home, "") == "Codex alice…@example.com"
    assert usage.codex_card_title(home, "", " -> 30.9") == "Codex alice…@example.com -> 30.9"
    assert usage.codex_card_title(None, "") == "Codex"


def test_abbrev_email_squeezes_the_local_part_and_never_the_domain() -> None:
    """Under pressure an address gives up its local part, two characters per segment.

    The domain is half of what makes an address recognizable, so it is never touched —
    a squeezed one (``first…@gm…om``) stops reading as an address at all.
    """
    assert usage.abbrev_email("openai.account@example.org", squeeze_local=True) == (
        "op.ac@example.org"
    )
    assert usage.abbrev_email("first.last@gmail.example", squeeze_local=True) == (
        "fi.la@gmail.example"
    )
    # Ignored when it would not actually be shorter: three segments cost more than "first…".
    assert usage.abbrev_email("a.b.c.dee@example.org", squeeze_local=True) == "a…@example.org"
    # Within one cell of ``first…`` the initials win — they keep the segment that tells
    # two logins of the same person apart (``an.gr.de`` vs ``an.gr``), which
    # ``andrea…`` would hide.
    assert usage.abbrev_email("andrea.gray.de@example.org", squeeze_local=True) == (
        "an.gr.de@example.org"
    )
    # An undotted local part has no segments to initialize — the default rule stands.
    assert usage.abbrev_email("developer@example.org", squeeze_local=True) == "de…er@example.org"
    assert usage.abbrev_email("bob@x.org", squeeze_local=True) == "bob@x.org"
    assert usage.abbrev_email("openai.account@example.org") == "openai…@example.org"


def test_codex_card_title_squeezes_the_local_part_only_on_overflow(tmp_path: Path) -> None:
    """The address stays whole until the title exceeds budget, then the LOCAL part pays.

    The domain is what tells two Codex cards apart at a glance, so it is never squeezed;
    a title that still overflows lets the card widen instead (see _set_card_expanded).
    """
    short = tmp_path / "codex-short"
    _write_codex_auth(short, email="alice.example@exam.com")
    # 24 cells, and 32 with a date — both inside budget, so nothing is given up.
    assert usage.codex_card_title(short, "t5") == "t5:Codex alice…@exam.com"
    assert usage.codex_card_title(short, "t5", " -> 18.9") == "t5:Codex alice…@exam.com -> 18.9"
    assert usage.cell_len("t5:Codex alice…@exam.com -> 18.9") == usage._CARD_TITLE_BUDGET
    # A long domain overflows at 36 cells — the LOCAL part pays, and the domain survives.
    home = tmp_path / "codex"
    _write_codex_auth(home, email="openai.account@datascience.example")
    assert usage.codex_card_title(home, "t3") == "t3:Codex op.ac@datascience.example"
    assert usage.codex_card_title(home, "t3", " -> 30.9") == (
        "t3:Codex op.ac@datascience.example -> 30.9"
    )
    # No account at all: the suffix still lands on the degraded title.
    assert usage.codex_card_title(None, "t5", " -> 18.9") == "t5:Codex -> 18.9"


def test_codex_card_title_marks_a_seat_that_is_not_ours_this_week(tmp_path: Path) -> None:
    """The ⛔ leads like the chord, and is paid for out of the title BUDGET.

    A card the weekly seat rota has collapsed is this line and nothing else, so the
    marker has to be on it — and it must not widen the card: the two cells it costs push
    a borderline address into the local-part squeeze instead.
    """
    home = tmp_path / "codex"
    _write_codex_auth(home, email="openai.account@datascience.ch")
    assert usage.codex_card_title(home, "t3") == "t3:Codex openai…@datascience.ch"
    marked = usage.codex_card_title(home, "t3", mark=usage.CODEX_BLOCKED_MARK)
    assert marked == "t3:⛔Codex op.ac@datascience.ch"
    assert usage.cell_len(marked) <= usage._CARD_TITLE_BUDGET  # no wider than unmarked
    # No account at all, and no chord: the marker still leads what is left of the title.
    assert usage.codex_card_title(None, "t5", mark=usage.CODEX_BLOCKED_MARK) == "t5:⛔Codex"
    assert usage.codex_card_title(None, "", mark=usage.CODEX_BLOCKED_MARK) == "⛔Codex"


def test_next_anniversary_derives_the_monthly_billing_day() -> None:
    """The renewal day is the created day-of-month, at or after today, clamped short months."""
    created = "2025-09-18T09:53:15.392387Z"
    # Before this month's 18th → this month's 18th; on it → today; after → next month's.
    assert usage.next_anniversary(created, date(2026, 9, 1)) == date(2026, 9, 18)
    assert usage.next_anniversary(created, date(2026, 9, 18)) == date(2026, 9, 18)
    assert usage.next_anniversary(created, date(2026, 9, 19)) == date(2026, 10, 18)
    # December rolls the YEAR over, not just the month.
    assert usage.next_anniversary(created, date(2026, 12, 19)) == date(2027, 1, 18)
    # A 31st subscription clamps to the last day a short month actually has.
    assert usage.next_anniversary("2025-01-31T00:00:00Z", date(2026, 2, 1)) == date(2026, 2, 28)
    assert usage.next_anniversary("not-a-date", date(2026, 9, 1)) is None
    assert usage.next_anniversary("", date(2026, 9, 1)) is None


def test_format_end_date_is_swiss_and_flags_a_lapsed_date() -> None:
    """``D.M`` with no padding; a date already past earns a ``!`` so a pinned one can't rot."""
    assert usage.format_end_date(date(2026, 9, 30), date(2026, 9, 1)) == "30.9"
    assert usage.format_end_date(date(2026, 9, 1), date(2026, 9, 1)) == "1.9"  # today: not past
    assert usage.format_end_date(date(2026, 8, 30), date(2026, 9, 1)) == "30.8!"


def test_subscription_suffix_pins_derives_and_stays_silent(tmp_path: Path) -> None:
    """A pinned date wins, ``auto`` derives, and anything unresolvable renders nothing."""
    today = date(2026, 9, 1)
    home = tmp_path / "codex"
    _write_codex_auth(home, active_until="2026-11-21T09:10:48+00:00")

    pinned = {"codex_private": "2026-09-30"}
    assert usage.subscription_suffix("codex_private", pinned, home, today) == " -> 30.9"
    # A card with no entry costs nothing — the default for all four.
    assert usage.subscription_suffix("codex", pinned, home, today) == ""
    assert usage.subscription_suffix("codex", {}, home, today) == ""
    # `auto` on a Codex card reads the id_token's own subscription claim.
    assert usage.subscription_suffix("codex", {"codex": "auto"}, home, today) == " -> 21.11"
    # …and yields nothing when the claim (or the whole login) is absent, never a guess.
    bare = tmp_path / "codex-bare"
    _write_codex_auth(bare)
    assert usage.subscription_suffix("codex", {"codex": "auto"}, bare, today) == ""
    assert usage.subscription_suffix("codex", {"codex": "auto"}, None, today) == ""


def test_subscription_suffix_auto_derives_the_claude_card_from_the_cached_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``claude_private=auto`` reads the cached profile; an empty cache shows no date."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    usage._profile_cache.clear()
    today = date(2026, 9, 1)
    auto = {"claude_private": "auto"}
    # Nothing cached yet (no fetch has run) ⇒ silence, not a fabricated date.
    assert usage.subscription_suffix("claude_private", auto, None, today) == ""
    path = usage._profile_path("private")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"subscription_created_at": "2025-09-18T09:53:15Z", "fetched_at": 1}),
        encoding="utf-8",
    )
    assert usage.subscription_suffix("claude_private", auto, None, today) == " -> 18.9"


def test_claude_profile_fetch_caches_the_subscription_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The profile endpoint's ``subscription_created_at`` is cached, and gates on staleness."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    usage._profile_cache.clear()
    monkeypatch.setattr(usage, "_keychain_oauth_token", lambda account: "token-xyz")
    body = json.dumps(
        {
            "account": {"email": "someone@example.org"},
            "organization": {
                "subscription_status": "active",
                "subscription_created_at": "2025-09-18T09:53:15.392387Z",
            },
        }
    ).encode()
    monkeypatch.setattr(usage.urllib.request, "urlopen", lambda *a, **k: _FakeOAuthResp(body))

    assert usage.claude_profile_stale("private", now=1_000_000) is True
    assert usage.fetch_claude_profile("private", now=1_000_000) == "2025-09-18T09:53:15.392387Z"
    assert usage.read_subscription_created_at("private") == "2025-09-18T09:53:15.392387Z"
    # Cached: fresh within a day, stale again after one.
    assert usage.claude_profile_stale("private", now=1_000_000 + 3600) is False
    assert usage.claude_profile_stale("private", now=1_000_000 + 90_000) is True
    # No token ⇒ no call, no write, no crash — the cache simply keeps its last answer.
    monkeypatch.setattr(usage, "_keychain_oauth_token", lambda account: None)
    assert usage.fetch_claude_profile("private", now=2_000_000) == ""
    assert usage.read_subscription_created_at("private") == "2025-09-18T09:53:15.392387Z"


def test_codex_account_email_falls_back_to_the_live_snapshot(tmp_path: Path) -> None:
    """A JWT with no ``email`` claim is healed by the e-mail the endpoint reported."""
    home = tmp_path / "codex"
    _write_codex_auth(home, email=None)
    assert usage.codex_account_email(home) is None
    _seed_codex_live(home, captured_at=_LIVE_NOW, email="alice.example@example.com")
    assert usage.codex_account_email(home) == "alice.example@example.com"


def test_fetch_codex_usage_parses_the_live_payload_and_caches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verified payload → both windows, the refusal, live=True, and a cache file."""
    home = tmp_path / "codex"
    _write_codex_auth(home)
    seen = _fake_wham(monkeypatch, _WHAM_BLOCKED)

    snap = usage.fetch_codex_usage(home, now=_LIVE_NOW)

    assert snap is not None
    assert snap.live is True
    assert snap.five_hour == usage.Window(used_percentage=100.0, resets_at=1788095849)
    assert snap.seven_day == usage.Window(used_percentage=23.0, resets_at=1788643641)
    assert snap.blocked_reason == "included usage limit reached (no credit overflow)"
    assert snap.blocked_at == _LIVE_NOW
    assert snap.email == "alice.example@example.com"
    assert snap.plan_type == "team"
    # The request: the fixed endpoint, the auth.json token, and the account header.
    assert seen["url"] == usage._WHAM_USAGE_URL
    headers = seen["headers"]
    assert headers["authorization"] == "Bearer access-token-xyz"
    assert headers["chatgpt-account-id"] == "acct-1"
    # …and the snapshot is cached for the render path, keyed to this home.
    cached = usage.read_codex_live(home)
    assert cached is not None and cached.live is True
    assert cached.five_hour == snap.five_hour and cached.seven_day == snap.seven_day
    assert cached.blocked_reason == snap.blocked_reason
    assert json.loads(usage._codex_usage_path(home).read_text(encoding="utf-8"))["fetched_at"] == (
        _LIVE_NOW
    )


def test_fetch_codex_usage_maps_windows_by_duration_not_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Swap the two windows in the payload: they must still land in the right bars."""
    home = tmp_path / "codex"
    _write_codex_auth(home)
    swapped = json.loads(json.dumps(_WHAM_BLOCKED))
    rate = swapped["rate_limit"]
    rate["primary_window"], rate["secondary_window"] = (
        rate["secondary_window"],
        (rate["primary_window"]),
    )
    _fake_wham(monkeypatch, swapped)

    snap = usage.fetch_codex_usage(home, now=_LIVE_NOW)

    assert snap is not None
    assert snap.five_hour == usage.Window(used_percentage=100.0, resets_at=1788095849)
    assert snap.seven_day == usage.Window(used_percentage=23.0, resets_at=1788643641)


def test_fetch_codex_usage_healthy_payload_is_not_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``allowed: true`` with no reached-type is the healthy shape — no phantom block."""
    home = tmp_path / "codex"
    _write_codex_auth(home)
    healthy = json.loads(json.dumps(_WHAM_BLOCKED))
    healthy["rate_limit"]["allowed"] = True
    healthy["rate_limit"]["limit_reached"] = False
    healthy["rate_limit"]["primary_window"]["used_percent"] = 12
    healthy["rate_limit_reached_type"] = None
    _fake_wham(monkeypatch, healthy)

    snap = usage.fetch_codex_usage(home, now=_LIVE_NOW)

    assert snap is not None
    assert snap.blocked is False and snap.blocked_reason == "" and snap.blocked_at == 0
    assert snap.five_hour is not None and snap.five_hour.used_percentage == 12.0


_WHAM_FREE = {
    "email": "alice.example@example.com",
    "plan_type": "free",
    "rate_limit": {
        "allowed": True,
        "limit_reached": False,
        "primary_window": {
            "used_percent": 4,
            "limit_window_seconds": 2592000,
            "reset_after_seconds": 2000000,
            "reset_at": _LIVE_NOW + 2000000,
        },
        "secondary_window": None,
    },
    "rate_limit_reached_type": None,
}


def test_windowless_body_records_plan_meta(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A free plan's lone 30-day window is a measurement: recorded, not dropped (tp#2574 D5)."""
    home = tmp_path / "codex"
    _write_codex_auth(home)
    # The stale ``team`` reading the seat had before the plan lapsed.
    _seed_codex_live(home, captured_at=_LIVE_NOW - 23 * 86400)
    assert usage.read_codex_live(home) is not None
    _fake_wham(monkeypatch, _WHAM_FREE)

    snap = usage.fetch_codex_usage(home, now=_LIVE_NOW)

    assert snap is not None and snap.live is True
    assert snap.five_hour is None and snap.seven_day is None
    assert snap.plan_type == "free"
    cache = json.loads(usage._codex_usage_path(home).read_text(encoding="utf-8"))
    assert cache["plan_type"] == "free"
    assert cache["captured_at"] == _LIVE_NOW
    assert cache["other_windows"][0]["seconds"] == 2592000
    assert cache["other_windows"][0]["used_percent"] == 4.0
    assert cache["five_hour"] is None and cache["seven_day"] is None
    # The old 5h/7d reading is gone; the windowed reader falls back (fail-open)…
    usage._codex_cache.clear()
    assert usage.read_codex_live(home) is None
    # …and the meta reader is the one that sees the plan the seat is on now.
    assert usage.read_codex_live_meta(home) == {
        "plan_type": "free",
        "captured_at": _LIVE_NOW,
        "other_windows": [
            {"seconds": 2592000, "used_percent": 4.0, "resets_at": _LIVE_NOW + 2000000}
        ],
    }


def test_windowed_cache_has_no_meta_and_no_other_windows_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 5h/7d path is unchanged: no ``other_windows`` key, and no windowless meta."""
    home = tmp_path / "codex"
    _write_codex_auth(home)
    _fake_wham(monkeypatch, _WHAM_BLOCKED)
    assert usage.fetch_codex_usage(home, now=_LIVE_NOW) is not None
    cache = json.loads(usage._codex_usage_path(home).read_text(encoding="utf-8"))
    assert "other_windows" not in cache
    assert usage.read_codex_live_meta(home) is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"plan_type": "free"},
        {"plan_type": "free", "rate_limit": {"primary_window": None, "secondary_window": None}},
        {"plan_type": "free", "rate_limit": {"primary_window": {"used_percent": 3}}},
        {"plan_type": "free", "rate_limit": "garbage"},
        ["not", "a", "dict"],
    ],
)
def test_garbage_body_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    """A body with no parseable window at all never overwrites a good cache."""
    home = tmp_path / "codex"
    _write_codex_auth(home)
    path = _seed_codex_live(home, captured_at=_LIVE_NOW - 3600)
    before = path.read_bytes()
    _fake_wham(monkeypatch, payload)  # type: ignore[arg-type]

    assert usage.fetch_codex_usage(home, now=_LIVE_NOW) is None
    assert path.read_bytes() == before
    assert usage.read_codex_live_meta(home) is None


def test_fetch_codex_usage_skips_an_api_key_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``auth_mode`` that is not ``chatgpt`` has no subscription windows — never call."""
    home = tmp_path / "codex"
    _write_codex_auth(home, auth_mode="apikey")

    def _boom(*_a: object, **_k: object) -> object:
        raise AssertionError("must not reach the network for an API-key login")

    monkeypatch.setattr(usage.urllib.request, "urlopen", _boom)
    assert usage.fetch_codex_usage(home, now=_LIVE_NOW) is None
    assert not usage._codex_usage_path(home).exists()


def test_fetch_codex_usage_falls_back_to_the_app_server_on_401(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 401 means the stored token expired; only `codex` can refresh it, so ask it to."""
    home = tmp_path / "codex"
    _write_codex_auth(home)

    def _unauthorized(*_a: object, **_k: object) -> object:
        raise usage.urllib.error.HTTPError(
            usage._WHAM_USAGE_URL, 401, "Unauthorized", Message(), None
        )

    monkeypatch.setattr(usage.urllib.request, "urlopen", _unauthorized)
    calls: list[Path] = []
    fallback = usage.Usage(
        captured_at=_LIVE_NOW,
        five_hour=usage.Window(100.0, 1788095849),
        seven_day=usage.Window(23.0, 1788643641),
        live=True,
        plan_type="team",
    )

    def _appserver(home_arg: Path, now: int | None = None) -> usage.Usage:
        calls.append(home_arg)
        assert now == _LIVE_NOW
        return fallback

    monkeypatch.setattr(usage, "_fetch_codex_usage_appserver", _appserver)
    snap = usage.fetch_codex_usage(home, now=_LIVE_NOW)
    assert calls == [home]
    assert snap is fallback
    assert usage.read_codex_live(home) is not None  # the fallback result is cached too

    # A 500 is NOT a token problem: no app-server spawn, no cache write.
    usage._codex_usage_path(home).unlink()
    calls.clear()

    def _server_error(*_a: object, **_k: object) -> object:
        raise usage.urllib.error.HTTPError(usage._WHAM_USAGE_URL, 500, "boom", Message(), None)

    monkeypatch.setattr(usage.urllib.request, "urlopen", _server_error)
    assert usage.fetch_codex_usage(home, now=_LIVE_NOW) is None
    assert not calls
    assert not usage._codex_usage_path(home).exists()


def test_app_server_fallback_skips_unrelated_notifications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``codex app-server`` interleaves notifications; only OUR request id is the answer."""
    monkeypatch.setattr(
        usage.shutil, "which", lambda name: "/usr/bin/codex" if name == "codex" else None
    )
    stdout = (
        "\n".join(
            [
                json.dumps({"id": 1, "result": {"userAgent": "codex"}}),
                json.dumps(
                    {"method": "remoteControl/status/changed", "params": {"connected": True}}
                ),
                json.dumps(
                    {
                        "id": 2,
                        "result": {
                            "rateLimits": {
                                "limitId": "codex",
                                "primary": {
                                    "usedPercent": 100,
                                    "windowDurationMins": 300,
                                    "resetsAt": 1788095849,
                                },
                                "secondary": {
                                    "usedPercent": 23,
                                    "windowDurationMins": 10080,
                                    "resetsAt": 1788643641,
                                },
                                "planType": "team",
                                "rateLimitReachedType": "workspace_owner_credits_depleted",
                            }
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    captured: dict[str, object] = {}

    def _exchange(exe: str, frames: str, env: dict[str, str], timeout: float) -> str:
        captured["exe"] = exe
        captured["env"] = env
        captured["input"] = frames
        captured["timeout"] = timeout
        return stdout

    monkeypatch.setattr(usage, "_appserver_exchange", _exchange)
    home = tmp_path / "codex"
    snap = usage._fetch_codex_usage_appserver(home, now=_LIVE_NOW)

    assert snap is not None
    assert snap.live is True and snap.plan_type == "team"
    assert snap.five_hour == usage.Window(used_percentage=100.0, resets_at=1788095849)
    assert snap.seven_day == usage.Window(used_percentage=23.0, resets_at=1788643641)
    assert snap.blocked_reason == "included usage limit reached (no credit overflow)"
    assert captured["exe"] == "/usr/bin/codex"
    assert captured["env"]["CODEX_HOME"] == str(home)  # type: ignore[index]
    assert "account/rateLimits/read" in str(captured["input"])
    assert captured["timeout"] == usage._APPSERVER_TIMEOUT_SEC

    # No `codex` on PATH → no fallback at all.
    monkeypatch.setattr(usage.shutil, "which", lambda _name: None)
    assert usage._fetch_codex_usage_appserver(home, now=_LIVE_NOW) is None


_FAKE_APP_SERVER = """\
import json, os, select, sys, time

def _readline():
    buf = bytearray()
    while True:
        chunk = os.read(0, 1)
        if not chunk:
            return None  # EOF
        buf += chunk
        if chunk == b"\\n":
            return bytes(buf)

while True:
    line = _readline()
    if line is None:
        sys.exit(0)  # the real server tears down on stdin EOF, dropping queued work
    req = json.loads(line)
    if req.get("id") == 1:
        print(json.dumps({"id": 1, "result": {"userAgent": "fake"}}), flush=True)
    elif req.get("id") == 2:
        time.sleep(float(os.environ.get("FAKE_DELAY", "0.3")))
        ready, _, _ = select.select([0], [], [], 0)
        if ready and os.read(0, 1) == b"":
            sys.exit(0)  # EOF arrived before we answered: no reply, like codex 0.153.4
        print(json.dumps({"method": "remoteControl/status/changed", "params": {}}), flush=True)
        print(json.dumps({"id": 2, "result": {"rateLimits": {
            "limitId": "codex",
            "primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": 1789071170},
            "secondary": {"usedPercent": 8, "windowDurationMins": 10080, "resetsAt": 1789577295},
            "planType": "team", "rateLimitReachedType": None}}}), flush=True)
"""


def _install_fake_app_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ``codex`` stand-in that mimics 0.153.4: exits on stdin EOF before answering."""
    exe = tmp_path / "codex"
    exe.write_text(f"#!{sys.executable}\n{_FAKE_APP_SERVER}")
    exe.chmod(0o755)
    monkeypatch.setattr(usage.shutil, "which", lambda name: str(exe) if name == "codex" else None)
    return exe


def test_app_server_fallback_holds_stdin_open_until_the_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``codex app-server`` (0.153.4) exits on stdin EOF *before* answering a queued
    ``account/rateLimits/read`` — closing stdin right after writing (the old
    ``subprocess.run(input=…)`` exchange) therefore lost the reply every time and the
    401/403 fallback silently produced nothing. stdin must stay open until the answer."""
    _install_fake_app_server(tmp_path, monkeypatch)
    home = tmp_path / "home"

    snap = usage._fetch_codex_usage_appserver(home, now=_LIVE_NOW)

    assert snap is not None
    assert snap.plan_type == "team" and snap.live is True
    assert snap.five_hour == usage.Window(used_percentage=0.0, resets_at=1789071170)
    assert snap.seven_day == usage.Window(used_percentage=8.0, resets_at=1789577295)


def test_app_server_fallback_gives_up_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that never answers costs at most the timeout, and returns ``None``."""
    _install_fake_app_server(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_DELAY", "30")
    monkeypatch.setattr(usage, "_APPSERVER_TIMEOUT_SEC", 1.0)
    started = time.monotonic()

    assert usage._fetch_codex_usage_appserver(tmp_path / "home", now=_LIVE_NOW) is None
    assert time.monotonic() - started < 6.0


def test_codex_usage_stale_tracks_the_cache_mtime(tmp_path: Path) -> None:
    """Missing or older than the throttle ⇒ stale; freshly written ⇒ not."""
    home = tmp_path / "codex"
    assert usage.codex_usage_stale(home, 600, now=_LIVE_NOW) is True  # no cache yet
    path = _seed_codex_live(home, captured_at=_LIVE_NOW)
    os.utime(path, (_LIVE_NOW - 100, _LIVE_NOW - 100))
    assert usage.codex_usage_stale(home, 600, now=_LIVE_NOW) is False
    os.utime(path, (_LIVE_NOW - 900, _LIVE_NOW - 900))
    assert usage.codex_usage_stale(home, 600, now=_LIVE_NOW) is True


def test_read_codex_usage_serves_whichever_source_is_newer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live fetch beats an older rollout event — and an older live cache loses to one."""
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    _write_codex_rollout(home, _CODEX_RATE_LIMITS, name="stale", mtime=_LIVE_NOW - 50000)
    _seed_codex_live(home, captured_at=_LIVE_NOW - 60)
    usage._codex_cache.clear()

    snap = usage.read_codex_usage(now=_LIVE_NOW, home=home)
    assert snap is not None and snap.live is True
    assert snap.five_hour == usage.Window(used_percentage=100.0, resets_at=1788095849)

    # A Codex turn AFTER that fetch writes fresher windows: the rollout wins again.
    _write_codex_rollout(home, _CODEX_RATE_LIMITS, name="fresh", mtime=_LIVE_NOW - 10)
    usage._codex_cache.clear()
    snap = usage.read_codex_usage(now=_LIVE_NOW, home=home)
    assert snap is not None and snap.live is False
    assert snap.five_hour is not None and snap.five_hour.used_percentage == 12.0


def test_read_codex_usage_staples_a_refusal_newer_than_the_live_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block recorded after the fetch still pins the full window — and stays 'live'."""
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    _write_codex_rollout(home, _CODEX_PREMIUM_DEPLETED, name="refused", mtime=_LIVE_NOW - 10)
    _seed_codex_live(
        home,
        captured_at=_LIVE_NOW - 600,
        five=(81.0, 1788095849),
        seven=(23.0, 1788643641),
    )
    usage._codex_cache.clear()

    snap = usage.read_codex_usage(now=_LIVE_NOW, home=home)

    assert snap is not None and snap.live is True
    assert snap.blocked is True
    assert snap.blocked_reason == "included usage limit reached (no credit overflow)"
    # The 5h window is the most-consumed LIVE one, so it is what filled.
    assert snap.five_hour == usage.Window(used_percentage=100.0, resets_at=1788095849)
    assert snap.seven_day == usage.Window(used_percentage=23.0, resets_at=1788643641)
    # …and the card is just the two bars: the pinned 100% row IS the refusal.
    card = usage.render_codex_usage(snap, now=_LIVE_NOW).plain
    assert card.startswith("Session: Resets in ") and "100%" in card
    assert "⛔" not in card


def test_read_codex_usage_live_block_is_not_re_stapled_by_an_older_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The endpoint reports the block itself; an OLDER rollout refusal adds nothing."""
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    _write_codex_rollout(home, _CODEX_PREMIUM_DEPLETED, name="refused", mtime=_LIVE_NOW - 3600)
    _seed_codex_live(
        home,
        captured_at=_LIVE_NOW - 60,
        five=(12.0, 1788095849),
        seven=(23.0, 1788643641),
    )
    usage._codex_cache.clear()

    snap = usage.read_codex_usage(now=_LIVE_NOW, home=home)

    assert snap is not None and snap.live is True and snap.blocked is False
    assert snap.five_hour is not None and snap.five_hour.used_percentage == 12.0


def test_read_codex_usage_second_home_is_live_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second CODEX_HOME has no rollout files — and never inherits the default's refusal."""
    default_home = tmp_path / "codex"
    private_home = tmp_path / "codex-private"
    monkeypatch.setenv("CODEX_HOME", str(default_home))
    # The DEFAULT login is blocked and has windows; the private one only has a live cache.
    _write_codex_rollout(default_home, _CODEX_RATE_LIMITS, name="healthy", mtime=_LIVE_NOW - 200)
    _write_codex_rollout(
        default_home, _CODEX_PREMIUM_DEPLETED, name="refused", mtime=_LIVE_NOW - 10
    )
    _seed_codex_live(private_home, captured_at=_LIVE_NOW - 60, five=(7.0, 1788095849))
    usage._codex_cache.clear()

    private = usage.read_codex_usage(now=_LIVE_NOW, home=private_home)
    assert private is not None and private.live is True
    assert private.blocked is False  # the other account's refusal must not bleed across
    assert private.five_hour is not None and private.five_hour.used_percentage == 7.0

    # …while the default home still reports its own block, from its own rollout files.
    default = usage.read_codex_usage(now=_LIVE_NOW, home=default_home)
    assert default is not None and default.blocked is True

    # Both snapshots are cached under their own home (one slot per home, no thrashing).
    assert set(usage._codex_cache) == {str(default_home), str(private_home)}


def test_read_codex_live_refuses_a_snapshot_from_another_home(tmp_path: Path) -> None:
    """The payload records its home, so a copied/colliding cache is refused, not served."""
    home = tmp_path / "codex"
    path = _seed_codex_live(home, captured_at=_LIVE_NOW)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["home"] = str(tmp_path / "somewhere-else")
    path.write_text(json.dumps(data), encoding="utf-8")
    assert usage.read_codex_live(home) is None


def test_render_codex_usage_blocked_banner_marks_live_figures() -> None:
    """A pinned 100% row IS the banner: live draws bare bars, rollout keeps only its caveat."""
    windows = {
        "five_hour": usage.Window(used_percentage=100.0, resets_at=_LIVE_NOW + 600),
        "seven_day": usage.Window(used_percentage=23.0, resets_at=_LIVE_NOW + 5 * 86400),
    }
    reason = "included usage limit reached (no credit overflow)"
    live = usage.Usage(
        captured_at=_LIVE_NOW - 120,
        five_hour=windows["five_hour"],
        seven_day=windows["seven_day"],
        blocked_reason=reason,
        blocked_at=_LIVE_NOW,
        live=True,
    )
    # The 100% bar already embosses "Resets in 10m", so ⛔ / "access returns in 10m" /
    # "live figures, 2m old" were three lines repeating the row beneath them.
    plain = usage.render_codex_usage(live, now=_LIVE_NOW).plain
    assert plain.splitlines() == [
        "Session: Resets in 10m        100%",
        "Week: Resets in 5d 0h 0m       23%",
    ]

    # A LIVE snapshot with nothing pinned (no window at 100%) still needs the banner —
    # otherwise the card would show only headroom while Codex refuses.
    unpinned = usage.Usage(
        captured_at=_LIVE_NOW - 120,
        five_hour=usage.Window(used_percentage=99.0, resets_at=_LIVE_NOW + 600),
        seven_day=windows["seven_day"],
        blocked_reason=reason,
        blocked_at=_LIVE_NOW,
        live=True,
    )
    plain = usage.render_codex_usage(unpinned, now=_LIVE_NOW).plain
    assert plain.startswith("⛔ usage limit reached\naccess returns in 10m\nlive figures, 2m old\n")

    rollout = usage.Usage(
        captured_at=_LIVE_NOW - 120,
        five_hour=windows["five_hour"],
        seven_day=windows["seven_day"],
        blocked_reason=reason,
        blocked_at=_LIVE_NOW,
    )
    # Rollout-sourced + pinned: the two red lines would repeat the 100% row too, so only
    # the grey caveat (the 100% is ccc's pin, the other bar is a stale reading) survives.
    plain = usage.render_codex_usage(rollout, now=_LIVE_NOW).plain
    assert plain.splitlines() == [
        "100% = the limit that fired; other figures are 2m old",
        "Session: Resets in 10m        100%",
        "Week: Resets in 5d 0h 0m       23%",
    ]

    # Rollout-sourced with nothing pinned (both resets already passed, so no live
    # exhausted window): nothing else names the block, so the red banner stays.
    expired = usage.Usage(
        captured_at=_LIVE_NOW - 120,
        five_hour=usage.Window(used_percentage=100.0, resets_at=_LIVE_NOW - 1),
        seven_day=usage.Window(used_percentage=23.0, resets_at=_LIVE_NOW - 1),
        blocked_reason=reason,
        blocked_at=_LIVE_NOW,
    )
    plain = usage.render_codex_usage(expired, now=_LIVE_NOW).plain
    assert plain.startswith(
        "⛔ usage limit reached\n100% = the limit that fired; other figures are 2m old\n"
    )
    assert "access returns" not in plain  # no future reset to promise


def test_render_codex_usage_blocked_banner_uses_the_short_wording() -> None:
    """The card is 34 columns; the CLI's long refusal label would widen the whole column.

    ``width: auto`` on every ``#usage*`` card means the longest line decides the card's
    width, and the cards share one right-pinned column — so the CLI wording
    (``BLOCKED — included usage limit reached (no credit overflow)``, 61 chars) stretched
    the Codex box past 60 columns and stole that width from the job-details pane.

    Nothing pinned (99%, no window at 100%), since a pinned snapshot renders no red
    banner — its 100% bar already carries the refusal.
    """
    snap = usage.Usage(
        captured_at=_LIVE_NOW - 120,
        five_hour=usage.Window(used_percentage=99.0, resets_at=_LIVE_NOW + 600),
        seven_day=usage.Window(used_percentage=23.0, resets_at=_LIVE_NOW + 5 * 86400),
        blocked_reason="included usage limit reached (no credit overflow)",
        blocked_at=_LIVE_NOW,
    )
    banner = usage.render_codex_usage(snap, now=_LIVE_NOW).plain.split("\n")[0]
    assert banner == "⛔ usage limit reached"
    assert len(banner) <= usage._CARD_INNER_WIDTH
    # An unmapped refusal code has no short form to fall back on and passes through, so
    # the card still says WHY rather than silently dropping the reason.
    snap.blocked_reason = "some new refusal"
    assert usage.render_codex_usage(snap, now=_LIVE_NOW).plain.startswith("⛔ some new refusal")


def test_refusal_attribution_is_per_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each seat's row carries ITS OWN rollout refusal — never another home's.

    ``codex_refusal`` used to scan the pin-effective home, so with a pin active a
    private-seat refusal was stapled onto the team row (and a private row could ignore
    its own). Both directions are pinned here.
    """
    monkeypatch.delenv("CODEX_HOME", raising=False)
    home_a, home_b = tmp_path / "seat-a", tmp_path / "seat-b"
    healthy = dict(
        _CODEX_RATE_LIMITS,
        primary={"used_percent": 30.0, "window_minutes": 300, "resets_at": 1782320400},
        secondary={"used_percent": 60.0, "window_minutes": 10080, "resets_at": 1782893849},
    )
    _write_codex_rollout(home_a, healthy, name="healthy", mtime=1782300000)
    _write_codex_rollout(home_a, _CODEX_PREMIUM_DEPLETED, name="refused", mtime=1782301000)
    _write_codex_rollout(home_b, healthy, name="healthy", mtime=1782300000)
    usage._codex_cache.clear()
    snap_a = usage.read_codex_usage(now=_NOW, home=home_a)
    snap_b = usage.read_codex_usage(now=_NOW, home=home_b)
    assert snap_a is not None and snap_a.blocked
    assert snap_b is not None and not snap_b.blocked
