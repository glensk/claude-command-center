"""Shared panes, windows and documents of the snapshot tests (``test_snapshot*.py``)."""

from __future__ import annotations

from command_center import snapshot
from command_center.models import LiveSession

# --------------------------------------------------------------------------- #
# Fixtures / builders
# --------------------------------------------------------------------------- #
#: A realistic `ps -axo pid=,ppid=,tty=,stat=,command=` dump.
#:   ttys000 — login shell, `man git` + its `less` child in the foreground
#:   ttys001 — login shell running a live `claude`
#:   ttys002 — a bare shell, nothing in the foreground
#:   ttys003 — the pane running `ccc snapshot` itself (uv → python → ccc → ps)
#:   ttys004 — the ccc TUI (a `#!`-script: python3 → ccc) with a `git` child on top
_PS = """\
    1     0 ??       Ss   /sbin/launchd
 2057     1 ttys000  Ss   /usr/bin/login -fqpl user
 2058  2057 ttys000  S    -zsh
 2100  2058 ttys000  S+   man git
 2101  2100 ttys000  S+   /usr/bin/less -is
 3057     1 ttys001  Ss   /usr/bin/login -fqpl user
 3058  3057 ttys001  S    -zsh
 3100  3058 ttys001  S+   claude --dangerously-skip-permissions
 4057     1 ttys002  Ss   /usr/bin/login -fqpl user
 4058  4057 ttys002  S    -zsh
 5057     1 ttys003  Ss   /usr/bin/login -fqpl user
 5058  5057 ttys003  S    -zsh
 5100  5058 ttys003  S+   uv run ccc snapshot
 5101  5100 ttys003  S+   /opt/py/bin/python3 /home/user/.local/bin/ccc snapshot
 5102  5101 ttys003  R+   ps -axo pid=,ppid=,tty=,stat=,command=
 6057     1 ttys004  Ss   /usr/bin/login -fqpl user
 6058  6057 ttys004  S    -zsh
 6100  6058 ttys004  S+   /opt/py/bin/python3 /home/user/.local/bin/ccc
 6101  6100 ttys004  S+   /usr/bin/git status
"""


_CWDS = {
    2058: "/repo/docs",
    2100: "/repo/docs",
    2101: "/repo/docs",
    3058: "/repo/app",
    3100: "/repo/app",
    4058: "/home/user",
    5058: "/repo/tools",
    5101: "/repo/tools",
    6058: "/repo/ui",
    6100: "/repo/ui",
    6101: "/repo/ui",
}


_ARGV = {
    2100: ["man", "git"],
    2101: ["/usr/bin/less", "-is"],
    5101: ["ccc", "snapshot"],
    6100: ["/opt/py/bin/python3", "/home/user/.local/bin/ccc"],
    6101: ["/usr/bin/git", "status"],
}


def _pane(uuid: str, tty: str, job_pid: int | None, name: str = "", **extra: object) -> dict:
    """One RAW pane dict, as the iTerm collector emits it."""
    raw: dict = {
        "uuid": uuid,
        "tty": tty,
        "job_pid": job_pid,
        "job_name": "",
        "command_line": "",
        "path": "",
        "name": name,
    }
    raw.update(extra)
    return raw


_DEFAULT_FRAME = (0, 0, 1200, 800)


def _window(*trees: dict, frame: object = _DEFAULT_FRAME, selected: int = 0) -> dict:
    """One RAW window whose tabs are the given trees (``frame=None`` = a frameless one)."""
    return {
        "frame": list(frame) if isinstance(frame, tuple) else frame,
        "selected_tab": selected,
        "tabs": [{"tree": tree} for tree in trees],
    }


def _live(session_id: str, pid: int, cwd: str, config_dir: str = "") -> LiveSession:
    return LiveSession(pid=pid, session_id=session_id, cwd=cwd, alive=True, config_dir=config_dir)


def _build(
    raw_windows: list[dict],
    *,
    live: list[LiveSession] | None = None,
    store_rows: dict[str, str] | None = None,
    args_of: snapshot.ProcArgs = _ARGV.get,
    cwds: dict[int, str] | None = None,
    own_pid: int = 5101,
    allowlist: list[str] | None = None,
) -> dict:
    """``build_snapshot`` over the shared fixtures, with per-test overrides."""
    return snapshot.build_snapshot(
        raw_windows,
        live or [],
        store_rows or {},
        snapshot.parse_ps(_PS),
        args_of,
        dict(_CWDS) if cwds is None else cwds,
        own_pid,
        allowlist=allowlist,
        created_at="2026-08-30T10:11:12+02:00",
    )


def _panes(data: dict) -> list[snapshot.SnapPane]:
    windows = snapshot.windows_from_json(data)
    return [p for w in windows for t in w.tabs for p in snapshot.iter_panes(t.tree)]


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
def _doc() -> dict:
    return _build([_window({"pane": _pane("A", "/dev/ttys002", 4058)})])


# --------------------------------------------------------------------------- #
# Restore planning
# --------------------------------------------------------------------------- #
def _NO_BLOCKERS(_sid: str, _cwd: str, _cfg: str) -> list[str]:  # noqa: N802
    """A ``core.resume_blockers`` stub that never blocks."""
    return []


def _snapshot_of(*panes: snapshot.SnapPane) -> dict:
    """A one-window, one-tab snapshot document holding *panes* side by side."""
    tree: snapshot.SnapNode | snapshot.SnapPane = (
        panes[0] if len(panes) == 1 else snapshot.SnapNode("vertical", list(panes))
    )
    windows = [snapshot.SnapWindow(frame=(0, 0, 10, 10), tabs=[snapshot.SnapTab(tree)])]
    return snapshot.windows_to_json(windows, "2026-08-30T10:11:12+02:00")
