"""The Codex seat rows on file: they hold exactly as long as `ccc quota` would say the same."""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import stat
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from seatfixture import SeatFixture, live_reading, rate_window, write_token_count

from command_center import codex_in_claude, codex_ledger, codex_seats, config, quota, usage

NOON = int(datetime(2027, 1, 6, 12, 0).timestamp())  # a Wednesday, local time
_DURATION = re.compile(r"\b\d+[dhm]( \d+[hm])?\b")
Reading = dict[str, Any]


class Clock:
    """The one clock of a test: `time.time`, `strftime` and `date.today` all read it."""

    now = NOON


@pytest.fixture(name="clock")
def _clock(three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Three seats whose account pin lies at its default place, under a set clock."""
    monkeypatch.delenv("CODEX_IN_CLAUDE_CONFIG", raising=False)
    monkeypatch.delenv("TZ", raising=False)
    clock = Clock()
    real = time.strftime

    class Today(date):
        """`date` whose today is the test's."""

        @classmethod
        def today(cls) -> date:  # type: ignore[override]
            return date.fromtimestamp(clock.now)

    monkeypatch.setattr(time, "time", lambda: float(clock.now))
    monkeypatch.setattr(time, "strftime", lambda f, t=None: real(f, t or time.localtime(clock.now)))
    monkeypatch.setattr(codex_in_claude, "date", Today)
    assert three_seats.home == Path.home()
    return clock


def _settings(seats: SeatFixture, **keys: str) -> None:
    """Set *keys* (raw TOML values) in the settings file."""
    path = seats.ccc_home / "command-center" / "config.toml"
    kept = [
        line
        for line in path.read_text("utf-8").splitlines()
        if line.partition(" = ")[0] not in keys
    ]
    path.write_text("\n".join([*kept, *(f"{k} = {v}" for k, v in keys.items())]) + "\n", "utf-8")
    config.invalidate_config_cache()


def _pin(home: Path, until: str) -> None:
    path = codex_in_claude.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"codex_home": str(home), "codex_home_until": until}), "utf-8")


def _run_row(seat: str, at: int, outcome: str = "ok") -> dict[str, Any]:
    stamp = datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds")
    pid = "codex" if seat == "default" else f"codex:{seat}"
    return {"ts": stamp, "provider": "codex", "seat": seat, "id": pid, "outcome": outcome,
            "ok": outcome == "ok", "ms": 5, "model": "gpt-x", "purpose": "review"}  # fmt: skip


def _make_up(seats: SeatFixture, rng: random.Random, now: int) -> None:
    """One made-up folder; most limits lie within the next minutes of *now*."""
    state = seats.ccc_home / "command-center"

    def near() -> int:
        return rng.choice(
            (rng.randint(-200, 700), rng.randint(-200, 700), rng.randint(-90000, 90000))
        )

    def pct() -> float:
        return rng.choice((0.0, 12.0, 50.0, 89.0, 99.0, 100.0))

    cooldowns, attempts, runs = {}, {}, []
    for label, home in seats.seats.items():
        pid = "codex" if label == "default" else f"codex:{label}"
        for old in (home / "sessions").rglob("*.jsonl"):
            old.unlink()
        usage._codex_usage_path(home).unlink(missing_ok=True)  # noqa: SLF001
        age = rng.choice((30, 5 * 3600 - rng.randint(0, 600), 7 * 86400 - rng.randint(0, 600)))
        if rng.random() < 0.6:
            live_reading(
                home, now=now, five=pct(), week=rng.choice((None, pct())), age=age,
                five_in=near() + rng.choice((0, 3600)), week_in=near() + rng.choice((0, 86400)),
                plan=rng.choice(("", "team", "free", "odd")),
            )  # fmt: skip
        for number in range(rng.randint(0, 2)):
            at = now - rng.choice((40, 5 * 3600 - rng.randint(0, 600), 90000))
            write_token_count(
                home / f"sessions/2027/01/0{number + 1}/rollout-{number}.jsonl",
                rng.choice((None, rate_window(pct(), now + near(), 300))),
                rng.choice((None, rate_window(pct(), now + near() + 86400, 10080))),
                timestamp=datetime.fromtimestamp(at).astimezone().isoformat(),
            )
        if rng.random() < 0.4:
            cooldowns[pid] = {
                "blocked_until": now + near(), "observed_at": now - rng.randint(0, 9000),
                "scope": rng.choice(("quota", "auth", "")),
                "kind": rng.choice(("observed", "hold")),
                "reason": "refused",
            }  # fmt: skip
        attempts[pid] = now - 86400 + near()
        runs += [_run_row(label, now - 86400 + near()) for _ in range(rng.randint(0, 3))]
    (state / "cooldowns.json").write_text(json.dumps({"providers": cooldowns}), "utf-8")
    (state / "codex-seat-attempts.json").write_text(json.dumps({"attempts": attempts}), "utf-8")
    codex_ledger.ledger_path().write_text("".join(json.dumps(r) + "\n" for r in runs), "utf-8")
    monday = date(2027, 1, 4) + timedelta(days=7 * rng.randint(-2, 2))
    zone = rng.choice(("Europe/Zurich", "Asia/Tokyo", "UTC"))
    rota = [f"{rng.choice(('de', 'private'))}={monday}@{zone}:{rng.choice(('ann,ben', 'ben,ann'))}"]
    today = datetime.fromtimestamp(now).date()
    _settings(
        seats,
        codex_seat_policy=rng.choice(('"fill"', '"order"')),
        codex_seat_rota=json.dumps(rng.choice(([], rota, ["de=broken"]))),
        codex_seat_rota_me='"ann"',
        subscription_ends=json.dumps([f"codex={today}"]),
    )
    _pin(seats.seats["de"], str(today + timedelta(days=rng.randint(-1, 1))))


def _fresh(now: int) -> dict[str, Any]:
    """`ccc quota`'s own answer at *now*, its Codex parts only."""
    usage._codex_cache.clear()  # noqa: SLF001
    rows, report = quota.codex_report(now, quota.read_cooldowns(now))
    return {"rows": [quota._provider_dict(row) for row in rows], "report": report}  # noqa: SLF001


def _without_ages(value: Any) -> Any:
    """*value* with every age taken out; all else, texts included, has to be equal."""
    if isinstance(value, dict):
        rota = value.get("block_scope") == "rota"
        return {
            k: _without_ages(v)
            for k, v in value.items()
            if k != "age_s" and not (rota and k == "captured_at")
        }
    if isinstance(value, list):
        return [_without_ages(item) for item in value]
    return _DURATION.sub("_", value) if isinstance(value, str) else value


@pytest.mark.slow(reason="300 made-up folders, each worked out three times")
def test_kept_rows_equal_those_worked_out_anew(
    three_seats: SeatFixture, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A limit of the clock that `good_until` forgets: the kept rows would still be believed."""
    # Nothing here changes the settings object; its copy per reader is half of the time.
    monkeypatch.setattr(config, "copy", SimpleNamespace(deepcopy=lambda value: value))
    rng = random.Random(7)
    starts = [
        NOON,
        int(datetime(2027, 1, 6, 23, 58).timestamp()),  # the local day ends
        int(datetime.fromisoformat("2027-01-10T23:57:00+01:00").timestamp()),  # a rota week ends
    ]
    cut = 0
    for _ in range(300):
        clock.now = rng.choice(starts)
        _make_up(three_seats, rng, clock.now)
        codex_seats.write(codex_seats.work_out())
        doc = codex_seats.read()
        cut += doc["good_until"] < doc["made_at"] + codex_seats.MAX_AGE_SEC
        for moment in (rng.randrange(doc["made_at"], doc["good_until"]), doc["good_until"] - 1):
            clock.now = moment
            assert codex_seats.judge(doc, moment) == ""
            fresh = _without_ages(_fresh(moment))
            assert _without_ages({"rows": doc["rows"], "report": doc["report"]}) == fresh
        assert codex_seats.judge(doc, doc["good_until"]) == "time"
    assert cut > 150  # else the made-up limits lie too far away to try anything


def _inputs(seats: SeatFixture) -> dict[str, Path]:
    """Every single file the rows hang on, and one session file."""
    home, state = seats.seats["de"], seats.ccc_home / "command-center"
    return {
        "settings": config.config_path(),
        "codex_settings": codex_in_claude.config_path(),
        "live_figures": usage._codex_usage_path(home),  # noqa: SLF001
        "login": home / "auth.json",
        "attempts": state / "codex-seat-attempts.json",
        "canaries": state / "codex-refusal-canaries.json",
        "run_ledger": codex_ledger.ledger_path(),
        "cooldowns": state / "cooldowns.json",
        "sessions": home / "sessions/2027/01/01/rollout-a.jsonl",
    }


def _append(path: Path) -> None:
    path.write_bytes(path.read_bytes() + b"\n")


def _same_size_and_time(path: Path) -> None:
    before = path.stat()
    other = path.with_name("other.tmp")
    content = path.read_bytes()
    other.write_bytes(content.replace(b"1", b"2") if path.name == "cooldowns.json" else content)
    os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(other, path)
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


@pytest.mark.parametrize("change", [_append, _same_size_and_time, Path.unlink, Path.touch])
def test_a_moved_input_ends_the_rows(
    three_seats: SeatFixture, clock: Clock, change: Callable[[Path], object]
) -> None:
    """An input that may change unseen: figures of before a refusal or a login stay believed."""
    for kind, path in _inputs(three_seats).items():
        entry = {"codex": {"blocked_until": 1, "observed_at": 1}}
        path.parent.mkdir(parents=True, exist_ok=True)
        before = path.read_bytes() if path.exists() else None
        if change is Path.touch:  # newly there
            path.unlink(missing_ok=True)
        elif not path.exists():
            path.write_text(json.dumps({"providers": entry}), "utf-8")
        doc = codex_seats.work_out()
        assert codex_seats.judge(doc, clock.now) == ""
        if change is Path.touch:
            path.write_text(json.dumps({"providers": entry}), "utf-8")
        elif kind == "cooldowns" and change is _append:
            path.write_text(path.read_text("utf-8").replace("1", "3"), "utf-8")
        else:
            change(path)
        assert codex_seats.judge(doc, clock.now) == kind
        path.unlink(missing_ok=True)  # the next input is tried on the folder as it was
        if before is not None:
            path.write_bytes(before)


def test_marks_of_other_providers_leave_the_rows(three_seats: SeatFixture, clock: Clock) -> None:
    """The cooldown store is shared: each mark of another provider would end the Codex rows."""
    assert three_seats.seats
    doc = codex_seats.work_out()
    quota.record_block("copilot", blocked_until=clock.now + 900)
    assert codex_seats.judge(doc, clock.now) == ""


def test_nothing_is_written_when_in_doubt(
    three_seats: SeatFixture, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows of a half-seen state: an input moves during the work, or cannot be read."""
    report = quota.codex_report
    session = _inputs(three_seats)["sessions"]

    def moving(*args: Any, **kwargs: Any) -> Any:
        write_token_count(session, rate_window(100.0, clock.now + 60, 300), None)
        return report(*args, **kwargs)

    monkeypatch.setattr(quota, "codex_report", moving)
    doc = codex_seats.work_out()
    with pytest.raises(codex_seats.DoubtError, match="sessions"):
        codex_seats.write(doc)
    monkeypatch.setattr(quota, "codex_report", report)
    settings = config.config_path()
    good = settings.read_text("utf-8")
    settings.write_text(good + "= broken", "utf-8")
    with pytest.raises(codex_seats.DoubtError, match="settings"):
        codex_seats.work_out()
    settings.write_text(good, "utf-8")
    settings.chmod(0)
    with pytest.raises(codex_seats.DoubtError, match="settings"):
        codex_seats.work_out()
    settings.chmod(0o600)
    assert not codex_seats.rows_path().exists()


def test_clock_and_surroundings(
    three_seats: SeatFixture, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows of another day, another login or other rules, taken for those asked about."""
    midnight = int(datetime(2027, 1, 7).timestamp())
    clock.now = midnight - 100
    _pin(three_seats.seats["de"], "2027-01-06")
    doc = codex_seats.work_out()
    assert doc["good_until"] == midnight  # the last day of the account pin
    assert doc["report"]["codex_pin"]["account"] == "de"
    assert codex_seats.judge(doc, clock.now - 1) == "clock_back"
    assert codex_seats.judge({**doc, "rules": 0}, clock.now) == "version"
    assert codex_seats.judge({**doc, "made_from": {}}, clock.now) == "damaged"
    monkeypatch.setenv("CODEX_HOME", str(three_seats.seats["default"]))
    assert codex_seats.judge(doc, clock.now) == ""
    monkeypatch.setenv("CODEX_HOME", str(three_seats.seats["de"]))
    assert codex_seats.judge(doc, clock.now) == "surroundings"


def test_a_colleagues_week(three_seats: SeatFixture, clock: Clock) -> None:
    """Billing a colleague: his week begins while the rows are kept, or the rota is unreadable."""
    change = int(datetime.fromisoformat("2027-01-11T00:00:00+01:00").timestamp())
    _settings(
        three_seats,
        codex_seat_rota='["de=2027-01-04@Europe/Zurich:ann,ben"]',
        codex_seat_rota_me='"ann"',
    )
    clock.now = change - 60
    doc = codex_seats.work_out()
    states = {row["account"]: row["state"] for row in doc["rows"]}
    assert states["de"] != quota.BLOCKED and doc["good_until"] == change
    assert codex_seats.judge(doc, change) == "time"
    _settings(three_seats, codex_seat_rota='["de=whenever"]')
    row = next(row for row in codex_seats.work_out()["rows"] if row["account"] == "de")
    assert (row["state"], row["blocked_by"]) == (quota.BLOCKED, "rota")


def test_the_command_and_the_count(
    three_seats: SeatFixture,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Rows others can read, a second writer over good ones, questions counted wrongly."""
    started: list[int] = []
    monkeypatch.setattr(codex_seats, "start", lambda: started.append(1))
    monkeypatch.setattr(codex_seats.atexit, "register", lambda call, *args: call(*args))
    monkeypatch.setattr(os, "nice", lambda _by: 0)
    monkeypatch.delenv("CCC_NO_SEAT_ROWS")
    assert three_seats.seats

    def ask(**given: object) -> None:
        asked = {"provider": "", "best": False, "json": False, "model": "", "refresh": False}
        codex_seats.after_answer(argparse.Namespace(**{**asked, **given}))

    ask(json=True)
    assert codex_in_claude.main(["seats", "-k"]) == 0
    path = codex_seats.rows_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    kept = path.stat().st_ino
    assert codex_in_claude.main(["seats", "-k"]) == 0
    assert path.stat().st_ino == kept
    ask(json=True)
    ask(provider="codex-priv")
    ask(model="gpt-x")
    ask(provider="claude:work", json=True)
    ask(best=True)
    clock.now += codex_seats.MAX_AGE_SEC
    ask()
    capsys.readouterr()
    assert codex_in_claude.main(["seats", "-c", "-j"]) == 0
    figures = json.loads(capsys.readouterr().out)
    assert figures["questions"] == 5 and figures["answered"] == 2
    assert figures["why_not"] == {"missing": 1, "model": 1, "time": 1}
    assert len(started) == 2  # not for a question no rows could answer
    assert codex_in_claude.main(["seats", "-j"]) == 0
    assert json.loads(capsys.readouterr().out)["kept"] is True
