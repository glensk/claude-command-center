"""The faked update window shared by the ``test_update_window*.py`` modules.

Its ``fake`` fixture reaches the tests through ``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from command_center import reboot_headless as rh
from command_center import reboot_park as rp
from command_center import reboot_resume as rr
from command_center import update_window as uw

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by parameter name

ZRH = ZoneInfo("Europe/Zurich")


BOOT = "AAAAAAAA-0000-4000-8000-000000000001"


def _at(hour: int, minute: int = 0, day: int = 10) -> datetime:
    """A Europe/Zurich wall-clock instant on 2026-12-<day>, as UTC (what ``now`` returns)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=ZRH).astimezone(UTC)


class Fake:  # pylint: disable=too-many-instance-attributes  # one recorder per seam
    """Recorder for every side effect of the tick."""

    def __init__(self, tmp: Path, now: datetime) -> None:
        self.root = tmp / "reboot-park"
        self.log = tmp / "update-window.log"
        self.now = now
        self.boot = BOOT
        self.auto: tuple[bool | None, str] = (True, "AutomaticallyInstallMacOSUpdates = 1")
        self.pend: tuple[bool | None, str] = (True, "restart-required update pending")
        self.token: str | None = "tok-1"
        self.no_hold = "tp not found"  # the hold's detail without a token
        self.holds: list[tuple[datetime, str]] = []
        self.parks: list[tuple[str | None, str]] = []
        self.fields: list[dict[str, Any] | None] = []
        self.live: list[str] = []
        self.live_error: Exception | None = None
        self.calls: list[list[str]] = []
        self.answers: dict[str, tuple[int, str, str]] = {}
        self.installed = {"tp", "cc-worker.py"}
        self.resumes: list[Path] = []
        self.releases: list[str] = []
        self.park_error: Exception | None = None
        self.resume_rc = 0
        self.pending_calls = 0
        self.live_pids: set[int] = set()
        self.procs: list[tuple[int, list[str]]] | None = []
        self.passes = 1  # on_pass calls the fake park makes
        self.between: Any = None  # called between the fake park's passes
        self.pass_ready: list[bool] = []  # headless_ready after each on_pass
        self.probe: dict[str, Any] = {"outcome": "ok", "ok": True}  # tp#3247 B10a
        self.probes = 0
        self.notices: list[str] = []
        self.drill = False

    def deps(self) -> uw.TickDeps:
        return uw.TickDeps(
            window=lambda: "01:00-06:00",
            auto_install=lambda: self.auto,
            pending=self._pending,
            hold=self._hold,
            release=self._release,
            park=self._park,
            resume=self._resume,
            boot_id=lambda: self.boot,
            root=lambda: self.root,
            log_path=lambda: self.log,
            now=lambda: self.now,
            tz=ZRH,
            live_sessions=self._live,
            probe=self._probe,
            notify=self.notices.append,
            drill_armed=lambda: self.drill,
            headless=rh.HeadlessDeps(
                which=lambda name: f"/bin/{name}" if name in self.installed else None,
                run=self._run,
                now=lambda: self.now,
                alive=lambda pid: pid in self.live_pids,
                processes=lambda: self.procs,
            ),
        )

    def _probe(self) -> dict[str, Any]:
        self.probes += 1
        return dict(self.probe)

    def _live(self) -> list[str]:
        if self.live_error is not None:
            raise self.live_error
        return list(self.live)

    # pylint: disable-next=too-many-return-statements  # one default reply per verb
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        self.calls.append(argv)
        for key in (" ".join(argv[1:4]), " ".join(argv[1:3])):
            if key in self.answers:
                return self.answers[key]
        if argv[1:] == ["dispatch", "hold", "-s", "-j"]:
            return 0, json.dumps({"hold": {}, "launches": []}), ""
        if argv[1:] == ["list", "-n", "-j"]:
            return 0, "[]", ""
        if "-s" in argv[1:4]:
            return 0, "[]", ""  # a reboot-checkpoint status list
        if argv[1:3] == ["launch", "show"]:
            return 0, json.dumps({"attempts": []}), ""
        if argv[1:4] == ["dispatch", "reboot-checkpoint", "-l"]:
            return 0, json.dumps({"action": "requested"}), ""
        if argv[1:3] == ["reboot-checkpoint", "-w"]:
            return 0, json.dumps({"result": "requested"}), ""
        return 0, "{}", ""

    def _pending(self) -> tuple[bool | None, str]:
        self.pending_calls += 1
        return self.pend

    def _hold(self, until: datetime, reason: str) -> tuple[str | None, str]:
        self.holds.append((until, reason))
        return self.token, "held" if self.token else self.no_hold

    def _release(self, token: str) -> str:
        self.releases.append(token)
        return "released"

    def _park(
        self,
        token: str | None,
        generation: str,
        fields: dict[str, Any] | None,
        on_open: uw.OnOpen | None,
        on_pass: uw.OnOpen | None = None,
    ) -> dict[str, Any]:
        """A park that writes (or reloads) the manifest, runs *on_open*, then *on_pass*
        :attr:`passes` times a minute apart (:attr:`between` before each), adds live
        sessions."""
        self.parks.append((token, generation))
        self.fields.append(fields)
        if self.park_error is not None:
            raise self.park_error
        path = rp.manifest_path(self.root, generation)
        if path.exists():
            data = rp.load_manifest(path)
        else:
            data = {
                **(fields or {}),
                "version": rp.VERSION,
                "generation": generation,
                "boot_id": self.boot,
                "created_at": self.now.isoformat(timespec="seconds"),
                "deadline_at": (self.now + timedelta(minutes=20)).isoformat(timespec="seconds"),
                "hold_token": token,
                "phase": "parking",
                "entries": [],
            }
            rp.write_manifest(path, data)
        if on_open is not None:
            on_open(path, data)
        for _ in range(self.passes if on_pass is not None else 0):
            if self.between is not None:
                self.between()
            self.now += timedelta(seconds=uw.POLL_SEC)
            assert on_pass is not None
            on_pass(path, data)
            self.pass_ready.append(data["headless"]["readout"]["headless_ready"])
        known = {e["session_id"] for e in data["entries"]}
        data["entries"] += [
            {"session_id": s, "state": rp.ST_PANE_CLOSED} for s in self.live if s not in known
        ]
        data["phase"] = "parked"
        rp.write_manifest(path, data)
        return {"phase": "parked", "counts": {"pane_closed": 2}}

    def _resume(self, manifest: Path) -> tuple[int, dict[str, Any] | str]:
        self.resumes.append(manifest)
        step = {"generation": manifest.stem, "mode": "x", "phase": "done"}
        if self.resume_rc == rr.EXIT_NOT_READY:
            step["phase"] = "parked"
            return rr.EXIT_NOT_READY, {"manifests": [step], "not_ready": "no iTerm"}
        return 0, {"manifests": [step]}

    def manifest(
        self,
        gen: str,
        *,
        boot: str = BOOT,
        phase: str = "parked",
        created: datetime,
        sessions: tuple[str, ...] = (),
        **extra: Any,
    ) -> Path:
        path = rp.manifest_path(self.root, gen)
        rp.write_manifest(
            path,
            {
                "version": rp.VERSION,
                "generation": gen,
                "boot_id": boot,
                "created_at": created.isoformat(timespec="seconds"),
                "deadline_at": (created + timedelta(minutes=20)).isoformat(timespec="seconds"),
                "hold_token": "tok-old",
                "phase": phase,
                "entries": [{"session_id": s, "state": rp.ST_PANE_CLOSED} for s in sessions],
                **extra,
            },
        )
        return path


@pytest.fixture
def fake(tmp_path: Path) -> Fake:
    return Fake(tmp_path, _at(1, 30))
