"""Unit tests for ``ccc snapshot`` / ``ccc restore-snapshot``.

Everything below iTerm2 is pure, so nothing here touches macOS: no API socket, no
``ps``/``lsof``/``sysctl`` call, no ``iterm2`` import. The layout walk arrives as RAW
dicts, the process facts as fixture ``ps`` text, ``argv`` as a stub callable, and the
split executor is exercised against fake session objects that record their splits.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from snapshotstub import (
    _NO_BLOCKERS,
    _PS,
    _build,
    _doc,
    _live,
    _pane,
    _panes,
    _snapshot_of,
    _window,
)

from command_center import snapshot
from command_center.models import LiveSession


# --------------------------------------------------------------------------- #
# KERN_PROCARGS2 parsing
# --------------------------------------------------------------------------- #
def _procargs2(exec_path: str, argv: list[str], padding: int = 3) -> bytes:
    """Build a KERN_PROCARGS2 blob the way the kernel lays it out."""
    blob = len(argv).to_bytes(4, "little")
    blob += exec_path.encode() + b"\0" + b"\0" * padding
    for arg in argv:
        blob += arg.encode() + b"\0"
    return blob


def test_parse_procargs2_reads_exact_argv() -> None:
    raw = _procargs2("/usr/bin/vim", ["vim", "notes.md"])
    assert snapshot.parse_procargs2(raw) == ["vim", "notes.md"]


def test_parse_procargs2_keeps_spaces_and_quotes_inside_one_arg() -> None:
    """Argv elements are NUL-separated, so spaces/quotes survive intact."""
    argv = ["vim", "/repo/my notes/a file.md", 'say "hi"']
    assert snapshot.parse_procargs2(_procargs2("/usr/bin/vim", argv)) == argv


def test_parse_procargs2_tolerates_garbage() -> None:
    assert snapshot.parse_procargs2(b"") == []
    assert snapshot.parse_procargs2(b"\x00\x00\x00\x00abc") == []  # argc 0
    assert snapshot.parse_procargs2(b"\x02\x00\x00\x00nonul") == []  # no exec_path NUL


def test_parse_procargs2_stops_at_argc() -> None:
    """Trailing environment strings after argv are NOT argv."""
    raw = _procargs2("/bin/ls", ["ls", "-l"]) + b"PATH=/usr/bin\0HOME=/home/user\0"
    assert snapshot.parse_procargs2(raw) == ["ls", "-l"]


def test_parse_procargs2_replaces_undecodable_bytes() -> None:
    raw = b"\x01\x00\x00\x00" + b"/bin/x\0\0" + b"\xff\xfe\0"
    assert snapshot.parse_procargs2(raw) == ["��"]


# --------------------------------------------------------------------------- #
# ps / lsof / tty parsing
# --------------------------------------------------------------------------- #
def test_normalize_tty() -> None:
    assert snapshot.normalize_tty("ttys001") == "/dev/ttys001"
    assert snapshot.normalize_tty("/dev/ttys001") == "/dev/ttys001"
    assert snapshot.normalize_tty("??") == ""
    assert snapshot.normalize_tty(None) == ""


def test_parse_ps_keeps_the_command_string_whole() -> None:
    rows = snapshot.parse_ps(_PS)
    assert rows[2100] == snapshot.PsRow(ppid=2058, tty="/dev/ttys000", stat="S+", command="man git")
    assert rows[1].tty == ""  # "??" -> no terminal
    assert rows[5102].command.startswith("ps -axo")


def test_parse_lsof_cwds() -> None:
    text = "p2058\nn/repo/docs\np2100\nn/repo/my notes\n"
    assert snapshot.parse_lsof_cwds(text) == {2058: "/repo/docs", 2100: "/repo/my notes"}


def test_argv0_name_strips_login_dash_and_path() -> None:
    assert snapshot.argv0_name("-zsh") == "zsh"
    assert snapshot.argv0_name("/usr/bin/less -is") == "less"
    assert snapshot.argv0_name("") == ""
    assert snapshot.is_shell_command("-zsh") is True
    assert snapshot.is_shell_command("man git") is False
    # argv0_name stays interpreter-blind — effective_name is the allowlist-matching name.
    assert snapshot.argv0_name("python3.12 /x/bin/ccc") == "python3.12"


def test_effective_name_sees_through_an_interpreter_wrapper() -> None:
    """A `#!`-script is exec'd as `<interpreter> <script>`; the allowlist means the script."""
    assert snapshot.effective_name("python3.12 /x/bin/ccc".split()) == "ccc"
    assert snapshot.effective_name(["/usr/bin/python3", "/home/u/.local/bin/ccc"]) == "ccc"
    assert snapshot.effective_name(["node", "/opt/js/serve.js", "--port", "80"]) == "serve.js"
    assert snapshot.effective_name(["perl", "/usr/bin/rename"]) == "rename"


def test_effective_name_keeps_the_interpreter_when_it_runs_no_script() -> None:
    assert snapshot.effective_name("python3 -m http.server".split()) == "python3"
    assert snapshot.effective_name(["python3"]) == "python3"


def test_effective_name_is_argv0_for_everything_else() -> None:
    assert snapshot.effective_name("vim x".split()) == "vim"
    assert snapshot.effective_name(["-zsh"]) == "zsh"
    assert snapshot.effective_name([]) == ""


# --------------------------------------------------------------------------- #
# Classifier — Claude panes
# --------------------------------------------------------------------------- #
def test_claude_pane_matches_by_pane_uuid_first() -> None:
    """The recorded ``iterm_session_id`` tail is the primary key (tty is the fallback)."""
    live = [_live("sess-1", pid=9999, cwd="/repo/app", config_dir="/acct/work")]
    data = _build(
        [_window({"pane": _pane("AAAA-1111", "/dev/ttys000", 2100)})],
        live=live,
        store_rows={"sess-1": "w0t0p0:aaaa-1111"},
    )
    pane = _panes(data)[0]
    assert (pane.kind, pane.session_id, pane.cwd) == ("claude", "sess-1", "/repo/app")
    assert pane.config_dir == "/acct/work"


def test_claude_pane_matches_by_pid_tty_when_uuid_is_unknown() -> None:
    """No store row (or a stale one) still resolves via the live pid's tty."""
    live = [_live("sess-2", pid=3100, cwd="/repo/app")]
    data = _build([_window({"pane": _pane("ZZZZ", "/dev/ttys001", 3100)})], live=live)
    assert [(p.kind, p.session_id) for p in _panes(data)] == [("claude", "sess-2")]


def test_dead_live_entries_are_not_matched() -> None:
    dead = LiveSession(pid=3100, session_id="gone", cwd="/repo/app", alive=False)
    data = _build([_window({"pane": _pane("ZZZZ", "/dev/ttys001", 3100)})], live=[dead])
    assert _panes(data)[0].kind != "claude"


# The 2026-10-27 shapes (tp#1317): every Claude pane below is LIVE, but Claude Code's
# registry yields nothing for it — the capture must still record it as a claude pane.
_SID_NEW = "3249fd97-06b2-4c9c-a47a-5934c4afad8d"
_SID_RES = "e3b6fd23-1a46-45f2-9cdc-d4048e926d71"
_SID_BARE = "7b659c27-d812-4e21-93b0-fe78346f9f0d"
_PS_1317 = """\
    1     0 ??       Ss   /sbin/launchd
 7057     1 ttys007  Ss   /usr/bin/login -fqpl user
 7058  7057 ttys007  S    -zsh
 7100  7058 ttys007  S+   claude --model claude-opus-5-5 --session-id 3249fd97 -- go
 8057     1 ttys008  Ss   /usr/bin/login -fqpl user
 8058  8057 ttys008  S    -zsh
 8100  8058 ttys008  S+   claude --dangerously-skip-permissions --resume e3b6fd23
 9057     1 ttys009  Ss   /usr/bin/login -fqpl user
 9058  9057 ttys009  S    -zsh
 9100  9058 ttys009  S+   claude --dangerously-skip-permissions
"""
_ARGV_1317 = {
    7100: ["claude", "--model", "claude-opus-5-5", "--session-id", _SID_NEW, "--", "go"],
    8100: ["claude", "--dangerously-skip-permissions", "--resume", _SID_RES],
    9100: ["claude", "--dangerously-skip-permissions"],
}
_CWDS_1317 = {7100: "/repo/dot", 8100: "/repo/tp", 9100: "/repo/tp", 9058: "/home/user"}


def _build_1317(
    raw_panes: list[dict],
    live: list[LiveSession] | None = None,
    store_info: list[snapshot.StoreRow] | None = None,
    argv: dict[int, list[str]] | None = None,
) -> list[snapshot.SnapPane]:
    """Capture *raw_panes* (one tab each) over the tp#1317 process fixture."""
    data = snapshot.build_snapshot(
        [_window(*({"pane": p} for p in raw_panes))],
        live or [],
        {},
        snapshot.parse_ps(_PS_1317),
        (argv or _ARGV_1317).get,
        dict(_CWDS_1317),
        own_pid=0,  # no own subtree (pid 1's would be every process)
        created_at="2026-10-27T10:10:35+01:00",
        store_info=store_info,
    )
    return _panes(data)


def test_claude_argv_session_id_parses_every_launch_shape() -> None:
    sid = _SID_NEW
    assert snapshot.claude_argv_session_id(["claude", "--session-id", sid, "--", "x"]) == sid
    assert snapshot.claude_argv_session_id(["claude", f"--session-id={sid}"]) == sid
    assert snapshot.claude_argv_session_id(["claude", "--resume", sid]) == sid
    assert snapshot.claude_argv_session_id(["claude", "-r", sid]) == sid
    assert snapshot.claude_argv_session_id(["/x/claude/versions/2.1.311", "-r", sid]) == sid
    # no id / the prompt after `--` / the picker / a fork / not claude at all
    assert snapshot.claude_argv_session_id(["claude", "--dangerously-skip-permissions"]) == ""
    assert snapshot.claude_argv_session_id(["claude", "--", "--resume", sid]) == ""
    assert snapshot.claude_argv_session_id(["claude", "--resume", "--model", "x"]) == ""
    assert snapshot.claude_argv_session_id(["claude", "--resume", sid, "--fork-session"]) == ""
    assert snapshot.claude_argv_session_id(["vim", "--resume", sid]) == ""


def test_registry_miss_still_records_session_id_argv_as_claude() -> None:
    """A `ccc new-job` launch (`--session-id`) with NO registry entry is a claude pane,
    on the account its store row names (the 10:10 capture recorded it as a command)."""
    row = snapshot.StoreRow(_SID_NEW, config_dir="/acct/private", no_codex=True)
    (pane,) = _build_1317([_pane("U7", "/dev/ttys007", 7100)], store_info=[row])
    assert (pane.kind, pane.session_id, pane.cwd) == ("claude", _SID_NEW, "/repo/dot")
    assert (pane.config_dir, pane.no_codex, pane.matched) == ("/acct/private", True, "argv")


def test_registry_miss_still_records_resume_argv_as_claude() -> None:
    (pane,) = _build_1317([_pane("U8", "/dev/ttys008", 8100)])
    assert (pane.kind, pane.session_id, pane.config_dir) == ("claude", _SID_RES, "")


def test_argv_id_that_is_live_takes_the_registry_account() -> None:
    live = [_live(_SID_RES, pid=4242, cwd="/repo/tp", config_dir="/acct/work")]
    (pane,) = _build_1317([_pane("U8", "/dev/ttys008", 8100)], live=live)
    assert (pane.kind, pane.config_dir, pane.matched) == ("claude", "/acct/work", "argv")


def test_bare_claude_takes_its_id_from_the_open_row_with_its_pid_and_pane() -> None:
    rows = [
        snapshot.StoreRow(
            _SID_BARE, config_dir="/acct/work", iterm_uuid="U9", last_seen_pid=9100, updated_at=5
        ),
        # a finished session that once had the same pid in the same tab is never chosen
        snapshot.StoreRow("old", iterm_uuid="U9", last_seen_pid=9100, updated_at=9, closed=True),
    ]
    (pane,) = _build_1317([_pane("u9", "/dev/ttys009", 9100)], store_info=rows)
    assert (pane.kind, pane.session_id, pane.config_dir) == ("claude", _SID_BARE, "/acct/work")
    assert pane.matched == "store"


def test_bare_claude_needs_both_the_pid_and_the_pane_to_agree() -> None:
    """A reused pid in ANOTHER tab, or this tab's row of another pid, names nothing."""
    rows = [
        snapshot.StoreRow("other-tab", iterm_uuid="UX", last_seen_pid=9100),
        snapshot.StoreRow("other-pid", iterm_uuid="U9", last_seen_pid=4242),
    ]
    (pane,) = _build_1317([_pane("U9", "/dev/ttys009", 9100)], store_info=rows)
    assert pane.kind == "command"


def test_argv_id_never_borrows_another_rows_account() -> None:
    rows = [
        snapshot.StoreRow("stale", config_dir="/acct/other", iterm_uuid="U8", last_seen_pid=8100)
    ]
    (pane,) = _build_1317([_pane("U8", "/dev/ttys008", 8100)], store_info=rows)
    assert (pane.session_id, pane.config_dir, pane.matched) == (_SID_RES, "", "argv")


def test_a_stale_registry_pid_reused_by_another_program_is_not_claude() -> None:
    """The registry file outlived its process and the pid now runs vim."""
    live = [_live("stale", pid=9100, cwd="/repo/tp")]
    (pane,) = _build_1317(
        [_pane("U9", "/dev/ttys099", 9100)], live=live, argv={9100: ["vim", "notes.md"]}
    )
    assert pane.kind == "command"


def test_registry_pid_join_refuses_a_claude_whose_argv_names_another_session() -> None:
    live = [_live("someone-else", pid=8100, cwd="/repo/tp")]
    (pane,) = _build_1317([_pane("U8", "/dev/ttys099", 8100)], live=live)
    assert (pane.session_id, pane.matched) == (_SID_RES, "argv")


def test_live_match_takes_no_codex_from_the_store_row() -> None:
    """The registry has no Codex opt-out; the restored pane must keep its pin."""
    live = [_live(_SID_RES, pid=8100, cwd="/repo/tp")]
    rows = [snapshot.StoreRow(_SID_RES, no_codex=True)]
    (pane,) = _build_1317([_pane("U8", "/dev/ttys008", 8100)], live=live, store_info=rows)
    assert (pane.kind, pane.matched, pane.no_codex) == ("claude", "tty", True)


def test_bare_claude_with_no_recoverable_id_stays_a_command() -> None:
    (pane,) = _build_1317([_pane("U9", "/dev/ttys009", 9100)])
    assert (pane.kind, pane.argv) == ("command", ["claude", "--dangerously-skip-permissions"])


def test_registry_pid_on_the_foreground_chain_matches_when_the_tty_join_misses() -> None:
    """The registry pid IS the pane's (bare) claude even though its ps tty is not the pane's."""
    live = [_live("sess-pid", pid=9100, cwd="/repo/tp", config_dir="/acct/work")]
    (pane,) = _build_1317([_pane("U9", "/dev/ttys099", 9100)], live=live)
    assert (pane.kind, pane.session_id, pane.matched) == ("claude", "sess-pid", "pid")


def test_matched_is_persisted_for_diagnosis_and_read_back() -> None:
    (pane,) = _build_1317([_pane("U8", "/dev/ttys008", 8100)])
    doc = snapshot.windows_to_json(
        [snapshot.SnapWindow(tabs=[snapshot.SnapTab(pane)])], "2026-10-27T10:10:35+01:00"
    )
    assert snapshot.windows_from_json(doc)[0].tabs[0].tree == pane
    assert "via argv" in snapshot.pane_summary(pane)


# --------------------------------------------------------------------------- #
# Classifier — other panes
# --------------------------------------------------------------------------- #
def test_ancestor_rule_prefers_man_over_its_less_child() -> None:
    """`man git` spawns the pager that owns the tty — restore `man git`, not `less`."""
    data = _build([_window({"pane": _pane("P1", "/dev/ttys000", 2101)})])
    pane = _panes(data)[0]
    assert (pane.kind, pane.argv, pane.cwd) == ("command", ["man", "git"], "/repo/docs")


def test_ancestor_rule_matches_a_script_through_its_interpreter() -> None:
    """The ccc TUI is `python3 …/bin/ccc` — the allowlist entry `ccc` must still hit it."""
    rows = snapshot.parse_ps(_PS)
    assert snapshot.allowlisted_ancestor(rows, 6101, 6058, ["ccc"]) == 6100
    assert snapshot.allowlisted_ancestor(rows, 6101, 6058, ["vim"]) == 6101  # nothing matches


def test_capture_lifts_a_child_back_to_the_interpreted_script_and_keeps_full_argv() -> None:
    data = _build([_window({"pane": _pane("P1", "/dev/ttys004", 6101)})], allowlist=["ccc"])
    pane = _panes(data)[0]
    assert pane.kind == "command"
    assert pane.argv == ["/opt/py/bin/python3", "/home/user/.local/bin/ccc"]
    assert pane.cwd == "/repo/ui"


def test_foreground_falls_back_to_the_deepest_plus_process() -> None:
    """With no usable ``jobPid``, the deepest foreground-flagged pid on the tty wins."""
    data = _build([_window({"pane": _pane("P1", "/dev/ttys000", None)})])
    pane = _panes(data)[0]
    # deepest '+' is `less` (2101) -> the ancestor rule lifts it back to `man git`
    assert pane.argv == ["man", "git"]


def test_foreground_ignores_a_stale_job_pid() -> None:
    """A ``jobPid`` naming a process ``ps`` no longer sees falls back to the tty scan."""
    data = _build([_window({"pane": _pane("P1", "/dev/ttys000", 999999)})])
    assert _panes(data)[0].argv == ["man", "git"]


def test_shell_only_pane_records_the_shell_cwd() -> None:
    data = _build([_window({"pane": _pane("P1", "/dev/ttys002", 4058)})])
    pane = _panes(data)[0]
    assert (pane.kind, pane.cwd, pane.argv) == ("shell", "/home/user", [])


def test_own_subtree_is_never_recorded_as_the_pane_program() -> None:
    """The pane running `ccc snapshot` snapshots as a plain shell at its cwd."""
    data = _build([_window({"pane": _pane("P1", "/dev/ttys003", 5101)})])
    pane = _panes(data)[0]
    assert (pane.kind, pane.cwd) == ("shell", "/repo/tools")


def test_own_subtree_covers_pid_children_and_wrapper_ancestors() -> None:
    rows = snapshot.parse_ps(_PS)
    assert snapshot.own_subtree(rows, 5101) == {5100, 5101, 5102}  # not 5058 (the shell)


def test_pane_without_readable_argv_degrades_to_shell_plus_note() -> None:
    """No KERN_PROCARGS2 answer ⇒ a shell + a breadcrumb, never a reconstructed command."""
    data = _build(
        [_window({"pane": _pane("P1", "/dev/ttys000", 2100, command_line="man git")})],
        args_of=lambda _pid: None,
    )
    pane = _panes(data)[0]
    assert (pane.kind, pane.display, pane.cwd) == ("shell", "man git", "/repo/docs")


def test_classifier_uses_the_pane_path_when_lsof_knew_nothing() -> None:
    raw = _pane("P1", "/dev/ttys002", 4058, path="/fallback/cwd")
    data = _build([_window({"pane": raw})], cwds={})
    assert _panes(data)[0].cwd == "/fallback/cwd"


# --------------------------------------------------------------------------- #
# Snapshot document / schema
# --------------------------------------------------------------------------- #
def test_split_tree_order_survives_the_json_round_trip() -> None:
    """Child order comes from ``tab.root``'s splitter tree, never from ``tab.sessions``."""
    tree = {
        "split": "vertical",
        "children": [
            {"pane": _pane("A", "/dev/ttys002", 4058)},
            {
                "split": "horizontal",
                "children": [
                    {"pane": _pane("B", "/dev/ttys000", 2100)},
                    {"pane": _pane("C", "/dev/ttys001", 3100)},
                ],
            },
        ],
    }
    data = _build([_window(tree, frame=[10, 20, 30, 40], selected=0)])
    assert data["schema_version"] == 1
    assert data["created_at"] == "2026-08-30T10:11:12+02:00"
    assert data["windows"][0]["frame"] == [10, 20, 30, 40]
    node = data["windows"][0]["tabs"][0]["tree"]
    assert node["split"] == "vertical"
    assert node["children"][1]["split"] == "horizontal"
    # A round trip through JSON text must preserve the whole tree verbatim.
    again = json.loads(json.dumps(data))
    assert snapshot.snapshot_counts(again) == (1, 1, 3, 0)
    assert [p.kind for p in _panes(again)] == ["shell", "command", "shell"]


def test_pane_json_omits_empty_fields() -> None:
    pane = snapshot.SnapPane(kind="shell", cwd="/repo")
    assert snapshot.pane_to_json(pane) == {"kind": "shell", "cwd": "/repo"}


def test_single_child_splitter_collapses_to_a_bare_pane() -> None:
    """iTerm's root is always a Splitter; a one-pane tab must not nest pointlessly."""
    tree = {"split": "horizontal", "children": [{"pane": _pane("A", "/dev/ttys002", 4058)}]}
    data = _build([_window(tree)])
    assert "pane" in data["windows"][0]["tabs"][0]["tree"]


def test_selected_tab_and_multi_window_counts() -> None:
    data = _build(
        [
            _window({"pane": _pane("A", "/dev/ttys002", 4058)}, selected=0),
            _window(
                {"pane": _pane("B", "/dev/ttys000", 2100)},
                {"pane": _pane("C", "/dev/ttys001", 3100)},
                frame=None,
                selected=1,
            ),
        ]
    )
    assert snapshot.snapshot_counts(data) == (2, 3, 3, 0)
    assert data["windows"][1]["selected_tab"] == 1
    assert data["windows"][1]["frame"] is None


def test_write_snapshot_is_atomic_0600_in_a_0700_dir() -> None:
    folder = snapshot.snapshots_dir()
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    path = snapshot.write_snapshot(_doc())
    assert path.parent == folder
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(folder.glob("*.tmp"))  # the mkstemp temp was replaced, not left behind
    assert snapshot.load_snapshot(path)["schema_version"] == 1


def test_write_snapshot_suffixes_same_second_collisions(tmp_path: Path) -> None:
    from datetime import datetime

    when = datetime(2026, 8, 30, 10, 11, 12)
    names = [snapshot.write_snapshot(_doc(), tmp_path, when).name for _ in range(3)]
    assert names == ["20260830-101112.json", "20260830-101112-2.json", "20260830-101112-3.json"]


def test_latest_snapshot_orders_collision_suffixes_after_their_base(tmp_path: Path) -> None:
    """Plain name sort gets this backwards ('-' < '.'), so the key parses the sequence."""
    from datetime import datetime

    snapshot.write_snapshot(_doc(), tmp_path, datetime(2026, 8, 30, 10, 11, 12))
    second = snapshot.write_snapshot(_doc(), tmp_path, datetime(2026, 8, 30, 10, 11, 12))
    assert snapshot.latest_snapshot(tmp_path) == second
    later = snapshot.write_snapshot(_doc(), tmp_path, datetime(2026, 8, 30, 11, 0, 0))
    assert snapshot.latest_snapshot(tmp_path) == later
    assert len(snapshot.list_snapshots(tmp_path)) == 3


def test_resolve_snapshot_by_name_with_and_without_json(tmp_path: Path) -> None:
    from datetime import datetime

    path = snapshot.write_snapshot(_doc(), tmp_path, datetime(2026, 8, 30, 10, 11, 12))
    assert snapshot.resolve_snapshot("20260830-101112", tmp_path) == path
    assert snapshot.resolve_snapshot("20260830-101112.json", tmp_path) == path
    assert snapshot.resolve_snapshot("", tmp_path) == path  # empty => latest
    assert snapshot.resolve_snapshot(str(path), tmp_path) == path  # a path is used as-is
    assert snapshot.resolve_snapshot("nope", tmp_path) is None
    assert snapshot.resolve_snapshot("", tmp_path / "empty") is None


def test_load_snapshot_rejects_junk(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="unreadable snapshot"):
        snapshot.load_snapshot(bad)
    bad.write_text('{"schema_version": 1}', encoding="utf-8")
    with pytest.raises(ValueError, match="not a ccc snapshot"):
        snapshot.load_snapshot(bad)
    bad.write_text('{"schema_version": 99, "windows": []}', encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported schema_version"):
        snapshot.load_snapshot(bad)


def test_plan_skips_a_claude_session_that_is_already_live(tmp_path: Path) -> None:
    pane = snapshot.SnapPane(kind="claude", cwd=str(tmp_path), session_id="live-1")
    plan = snapshot.build_plan(_snapshot_of(pane), {"live-1"}, _NO_BLOCKERS, [])
    action = snapshot.plan_actions(plan)[0]
    assert (action.command, action.skipped, action.error) == (None, True, False)
    assert "already running" in action.note


def test_plan_marks_a_blocked_resume_as_an_error_pane(tmp_path: Path) -> None:
    pane = snapshot.SnapPane(kind="claude", cwd=str(tmp_path), session_id="blocked")
    plan = snapshot.build_plan(
        _snapshot_of(pane), set(), lambda _s, _c, _d: ["no recorded conversation"], []
    )
    action = snapshot.plan_actions(plan)[0]
    assert action.error is True
    assert action.command == f"cd {tmp_path}"  # only a cd — never `claude --resume`
    assert "no recorded conversation" in action.note


def test_plan_resumes_a_clean_claude_session_on_its_own_account(tmp_path: Path) -> None:
    pane = snapshot.SnapPane(
        kind="claude", cwd=str(tmp_path), session_id="sess-9", config_dir=str(tmp_path / "work")
    )
    plan = snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, [])
    command = snapshot.plan_actions(plan)[0].command or ""
    # accounts.launch_env_prefix pins the seat INTO the command string (see accounts.py).
    assert command.startswith("unset CLAUDE_SECURESTORAGE_CONFIG_DIR; export CLAUDE_CONFIG_DIR=")
    assert command.endswith(f"cd {tmp_path} && claude --resume sess-9")


def test_plan_default_account_unsets_the_config_var(tmp_path: Path) -> None:
    pane = snapshot.SnapPane(kind="claude", cwd=str(tmp_path), session_id="sess-9")
    plan = snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, [])
    command = snapshot.plan_actions(plan)[0].command or ""
    assert command.startswith("unset CLAUDE_SECURESTORAGE_CONFIG_DIR CLAUDE_CONFIG_DIR; ")


def _legacy(tmp_path: Path, argv: list[str]) -> snapshot.SnapPane:
    """A pre-tp#1317 snapshot pane: a live Claude session recorded as a plain command."""
    return snapshot.SnapPane(kind="command", cwd=str(tmp_path), argv=argv, display=" ".join(argv))


def test_plan_upgrades_a_legacy_session_id_command_pane_to_a_resume(tmp_path: Path) -> None:
    sid = "3249fd97-06b2-4c9c-a47a-5934c4afad8d"
    pane = _legacy(tmp_path, ["claude", "--model", "m", "--session-id", sid, "--", "go"])
    store = {sid: snapshot.StoreRow(sid, config_dir=str(tmp_path / "work"))}
    plan = snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, [], store=store)
    action = snapshot.plan_actions(plan)[0]
    assert action.kind == "claude"
    assert (action.command or "").startswith(
        "unset CLAUDE_SECURESTORAGE_CONFIG_DIR; export CLAUDE_CONFIG_DIR="
    )
    assert (action.command or "").endswith(f"cd {tmp_path} && claude --resume {sid}")
    assert "printf" not in (action.command or "")


def test_plan_legacy_upgrade_skips_a_live_session_and_keeps_blockers(tmp_path: Path) -> None:
    sid = "e3b6fd23-1a46-45f2-9cdc-d4048e926d71"
    pane = _legacy(tmp_path, ["claude", "--dangerously-skip-permissions", "--resume", sid])
    live = snapshot.plan_actions(snapshot.build_plan(_snapshot_of(pane), {sid}, _NO_BLOCKERS, []))
    assert live[0].skipped is True
    seen: list[tuple[str, str]] = []

    def blockers(session_id: str, _cwd: str, config_dir: str) -> list[str]:
        seen.append((session_id, config_dir))
        return ["no recorded Claude account"]

    blocked = snapshot.plan_actions(snapshot.build_plan(_snapshot_of(pane), set(), blockers, []))
    assert seen == [(sid, "")]  # no store row: the account stays blank for the pre-flight
    assert (blocked[0].error, blocked[0].command) == (True, f"cd {tmp_path}")


def test_plan_legacy_claude_without_an_id_stays_a_note(tmp_path: Path) -> None:
    pane = _legacy(tmp_path, ["claude", "--dangerously-skip-permissions"])
    action = snapshot.plan_actions(
        snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, [])
    )[0]
    assert action.kind == "command"
    assert snapshot.RESTORE_NOTE_PREFIX in (action.command or "")


def test_plan_never_reruns_a_claude_argv_even_when_allowlisted(tmp_path: Path) -> None:
    pane = _legacy(tmp_path, ["claude", "--dangerously-skip-permissions"])
    plan = snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, ["claude"])
    assert snapshot.RESTORE_NOTE_PREFIX in (snapshot.plan_actions(plan)[0].command or "")


def test_restore_dry_run_upgrades_an_on_disk_legacy_snapshot(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """`ccc restore-snapshot -n` over a pre-tp#1317 file plans a resume on the account
    of the store row, and leaves the file byte-for-byte untouched."""
    import argparse

    from command_center import core, store
    from command_center.adapters import ClaudeAdapter

    sid = "3249fd97-06b2-4c9c-a47a-5934c4afad8d"
    pane = _legacy(tmp_path, ["claude", "--model", "m", "--session-id", sid, "--", "go"])
    path = snapshot.write_snapshot(_snapshot_of(pane))
    before = path.read_bytes()

    class _Row:
        session_id, config_dir, no_codex = sid, str(tmp_path / "work"), True

    class _Store:
        def __enter__(self) -> object:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def list_sessions(self, _archived: bool = False) -> list[_Row]:
            return [_Row()]

    monkeypatch.setattr(store, "Store", _Store)
    monkeypatch.setattr(ClaudeAdapter, "discover", lambda _self: [])
    monkeypatch.setattr(core, "resume_blockers", lambda *_a: [])
    args = argparse.Namespace(name=path.name, dry_run=True, yes=False)
    assert snapshot.run_restore(args) == 0
    out = capsys.readouterr().out
    assert f"claude --resume {sid}" in out and "CCC_NO_CODEX" in out
    assert snapshot.RESTORE_NOTE_PREFIX not in out
    assert "1 claude session(s)" in out
    assert path.read_bytes() == before


def test_restore_dry_run_takes_a_storeless_account_from_its_own_registry_entry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import argparse

    from command_center import core, store
    from command_center.adapters import ClaudeAdapter

    sid = "e3b6fd23-1a46-45f2-9cdc-d4048e926d71"
    pane = _legacy(tmp_path, ["claude", "--resume", sid])
    path = snapshot.write_snapshot(_snapshot_of(pane))
    work = str(tmp_path / "work")
    entries = [
        LiveSession(pid=1, session_id=sid, cwd=str(tmp_path), alive=False, config_dir=work),
        # a D9 conflict never lends its (blank) account; another id never lends its own
        LiveSession(pid=2, session_id="other", cwd="/", alive=False, config_dir="/acct/x"),
    ]

    class _Store:
        def __enter__(self) -> object:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def list_sessions(self, _archived: bool = False) -> list[object]:
            return []

    monkeypatch.setattr(store, "Store", _Store)
    monkeypatch.setattr(ClaudeAdapter, "discover", lambda _self: entries)
    seen: list[str] = []

    def blockers(_sid: str, _cwd: str, config_dir: str) -> list[str]:
        seen.append(config_dir)
        return []

    monkeypatch.setattr(core, "resume_blockers", blockers)
    args = argparse.Namespace(name=path.name, dry_run=True, yes=False)
    assert snapshot.run_restore(args) == 0
    assert seen == [work]
    assert f"claude --resume {sid}" in capsys.readouterr().out


def test_snapshot_counts_include_legacy_claude_panes(tmp_path: Path) -> None:
    sid = "3249fd97-06b2-4c9c-a47a-5934c4afad8d"
    doc = _snapshot_of(
        _legacy(tmp_path, ["claude", "--session-id", sid]),
        _legacy(tmp_path, ["claude"]),
    )
    assert snapshot.snapshot_counts(doc) == (1, 1, 2, 1)


def test_plan_reruns_an_allowlisted_command_with_per_element_quoting(tmp_path: Path) -> None:
    cwd = tmp_path / "my notes"
    cwd.mkdir()
    pane = snapshot.SnapPane(
        kind="command", cwd=str(cwd), argv=["/usr/bin/vim", 'a "quoted" file.md']
    )
    plan = snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, ["vim"])
    command = snapshot.plan_actions(plan)[0].command or ""
    assert command == f"cd '{cwd}' && /usr/bin/vim 'a \"quoted\" file.md'"


def test_plan_reruns_an_interpreted_script_by_its_own_name(tmp_path: Path) -> None:
    """`ccc` on the allowlist relaunches the TUI, and the FULL argv is what gets run."""
    argv = ["/usr/bin/python3", "/Users/u/.local/bin/ccc"]
    pane = snapshot.SnapPane(kind="command", cwd=str(tmp_path), argv=argv)
    plan = snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, ["ccc"])
    action = snapshot.plan_actions(plan)[0]
    assert action.command == f"cd {tmp_path} && /usr/bin/python3 /Users/u/.local/bin/ccc"
    assert action.note == ""


def test_plan_does_not_unwrap_an_interpreter_with_no_script(tmp_path: Path) -> None:
    """`python3 -m http.server` is python3, not an allowlisted `http.server`."""
    pane = snapshot.SnapPane(kind="command", cwd=str(tmp_path), argv=["python3", "-m", "vim"])
    action = snapshot.plan_actions(
        snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, ["vim"])
    )[0]
    assert "printf" in (action.command or "")


def test_plan_prints_a_note_for_a_non_allowlisted_command(tmp_path: Path) -> None:
    pane = snapshot.SnapPane(kind="command", cwd=str(tmp_path), argv=["rm", "-rf", "/"])
    plan = snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, ["vim"])
    action = snapshot.plan_actions(plan)[0]
    command = action.command or ""
    assert command.startswith(f"cd {tmp_path} && printf '%s\\n' ")
    assert "rm -rf /" not in command.split("printf", 1)[0]  # never on the executed side
    assert command.endswith("'[ccc-restore] was running: rm -rf /'")  # inside ONE quoted arg
    assert "not on snapshot_restore_commands" in action.note


def test_plan_shell_pane_just_cds(tmp_path: Path) -> None:
    pane = snapshot.SnapPane(kind="shell", cwd=str(tmp_path))
    plan = snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, [])
    assert snapshot.plan_actions(plan)[0].command == f"cd {tmp_path}"


def test_plan_shell_pane_keeps_the_display_breadcrumb(tmp_path: Path) -> None:
    pane = snapshot.SnapPane(kind="shell", cwd=str(tmp_path), display="some-daemon --serve")
    action = snapshot.plan_actions(
        snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, [])
    )[0]
    assert (action.command or "").endswith("'[ccc-restore] was running: some-daemon --serve'")


def test_plan_degrades_when_the_cwd_is_gone(tmp_path: Path) -> None:
    """A vanished directory is a degrade (note), not an error (exit code stays 0)."""
    pane = snapshot.SnapPane(kind="command", cwd=str(tmp_path / "gone"), argv=["vim", "x"])
    action = snapshot.plan_actions(
        snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, ["vim"])
    )[0]
    assert (action.command, action.error) == (None, False)
    assert "no longer exists" in action.note


def test_plan_degrades_when_no_cwd_was_recorded() -> None:
    pane = snapshot.SnapPane(kind="shell", cwd="")
    action = snapshot.plan_actions(
        snapshot.build_plan(_snapshot_of(pane), set(), _NO_BLOCKERS, [])
    )[0]
    assert (action.command, action.note, action.error) == (None, "no cwd recorded", False)


def test_plan_preserves_the_split_topology(tmp_path: Path) -> None:
    left = snapshot.SnapPane(kind="shell", cwd=str(tmp_path))
    right = snapshot.SnapPane(kind="shell", cwd=str(tmp_path), title="right")
    plan = snapshot.build_plan(_snapshot_of(left, right), set(), _NO_BLOCKERS, [])
    tree = plan[0].tabs[0].tree
    assert isinstance(tree, snapshot.PlanNode)
    assert tree.split == "vertical" and len(tree.children) == 2
    assert [a.title for a in snapshot.plan_actions(plan)] == ["", "right"]


@pytest.fixture(autouse=True)
def _fast_shell_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snapshot, "_SHELL_POLL_SECONDS", 0.0)
    monkeypatch.setattr(snapshot, "_TITLE_WAIT_TIMEOUT", 0.0)
