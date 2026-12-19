"""Codex ``/switch``: the rollout port."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from pathlib import Path

import pytest
from codexswitchstub import META, RELATIVE, THREAD, USER, _limits, _mk, _record, _write

from command_center import codex_switch as cs

pytestmark = pytest.mark.usefixtures("_records_under_tmp")


# --------------------------------------------------------------------------- #
# rollout port
# --------------------------------------------------------------------------- #


def test_normalize_rollout_line_nulls_rate_limits_only() -> None:
    scrubbed = json.loads(cs.normalize_rollout_line(_limits(100, "x")))
    assert scrubbed["payload"]["rate_limits"] is None
    assert scrubbed["payload"]["info"] == {"total_token_usage": {"input_tokens": 5}}
    plain = '{"type":"response_item","payload":{"role":"user","content":"rate_limits in text"}}\n'
    assert cs.normalize_rollout_line(plain) == plain
    assert cs.normalize_rollout_line('{"rate_limits": broken\n') == '{"rate_limits": broken\n'
    assert cs.normalize_rollout_line(_limits(1)) == cs.normalize_rollout_line(_limits(2))


def test_merge_rollout_keeps_destination_bytes_and_scrubs_the_tail() -> None:
    a1, a2, b1, a3 = _limits(10), _limits(20), _limits(30), _limits(40)
    # first hop A→B: nothing at B yet → the whole file scrubbed
    at_b = cs.merge_rollout([META, a1, USER, a2], [])
    assert at_b == [META, cs.normalize_rollout_line(a1), USER, cs.normalize_rollout_line(a2)]
    # B appends its own event; hop back B→A must keep A's ORIGINAL a1/a2 bytes and scrub b1
    back = cs.merge_rollout([*at_b, b1, USER], [META, a1, USER, a2])
    assert back == [META, a1, USER, a2, cs.normalize_rollout_line(b1), USER]
    # and the return trip A→B keeps B's b1 bytes (its own telemetry) and scrubs A's new a3
    again = cs.merge_rollout([*back, a3], [*at_b, b1, USER])
    assert again == [*at_b, b1, USER, cs.normalize_rollout_line(a3)]


def test_merge_rollout_refuses_divergence() -> None:
    with pytest.raises(cs.SwitchError, match="more line"):
        cs.merge_rollout([META], [META, USER])
    with pytest.raises(cs.SwitchError, match="differs .* at line 2"):
        cs.merge_rollout([META, USER], [META, _limits(1)])


def test_port_rollout_mirrors_the_path_ports_the_index_and_sets_aside_divergence(
    tmp_path: Path,
) -> None:
    record = _record(tmp_path)
    src_home, dst_home = Path(record.source_home), Path(record.target_home)
    src = _write(src_home, [META, _limits(100, "x"), USER])
    os.chmod(src, 0o600)
    (src_home / "session_index.jsonl").write_text(
        json.dumps({"id": THREAD, "thread_name": "Review"}) + "\n" + json.dumps({"id": "o"}) + "\n",
        encoding="utf-8",
    )
    dst_home.mkdir()
    ported = cs.port_rollout(record)
    assert ported == dst_home / RELATIVE
    lines = ported.read_text(encoding="utf-8").splitlines(keepends=True)
    assert lines[0] == META and lines[2] == USER
    assert json.loads(lines[1])["payload"]["rate_limits"] is None
    assert oct(ported.stat().st_mode & 0o777) == "0o600"
    assert (dst_home / "session_index.jsonl").read_text(encoding="utf-8") == (
        json.dumps({"id": THREAD, "thread_name": "Review"}) + "\n"
    )
    # the thread comes back with one more turn: the old copy is a prefix → merged in place
    src.write_text(META + _limits(100, "x") + USER + USER, encoding="utf-8")
    assert cs.port_rollout(record).read_text(encoding="utf-8").count("hi") == 2
    # a diverged copy (resumed on the target since) is set aside, never overwritten
    ported.write_text(META + USER + USER + USER + USER, encoding="utf-8")
    with pytest.raises(cs.SwitchError, match="set aside as"):
        cs.port_rollout(record)
    assert not ported.exists()
    assert list(ported.parent.glob("*.switch-diverged-*"))
    with pytest.raises(cs.SwitchError, match="is not the rollout of thread"):
        cs.port_rollout(_record(tmp_path, thread_id="deadbeef-0000"))


def test_port_rollout_refuses_a_live_target_writer_and_a_foreign_sqlite_row(
    tmp_path: Path,
) -> None:
    record = _record(tmp_path)
    src_home, dst_home = Path(record.source_home), Path(record.target_home)
    _write(src_home, [META, USER])
    locks = _mk(dst_home / "thread-writer-locks")
    lock = locks / f"{THREAD}.lock"
    lock.touch()
    assert cs.writer_lock_held(dst_home, THREAD) is False  # a stale file is harmless
    fd = os.open(lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert cs.writer_lock_held(dst_home, THREAD) is True
        with pytest.raises(cs.SwitchError, match="live Codex holds"):
            cs.port_rollout(record)
    finally:
        os.close(fd)
    db = dst_home / "state_5.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("create table threads (id text primary key, rollout_path text not null)")
    conn.execute("insert into threads values (?, ?)", (THREAD, "/elsewhere/rollout.jsonl"))
    conn.commit()
    conn.close()
    assert cs.sqlite_rollout_path(dst_home, THREAD) == "/elsewhere/rollout.jsonl"
    with pytest.raises(cs.SwitchError, match="different rollout"):
        cs.port_rollout(record)
    conn = sqlite3.connect(db)
    conn.execute("update threads set rollout_path = ?", (str(dst_home / RELATIVE),))
    conn.commit()
    conn.close()
    assert cs.port_rollout(record) == dst_home / RELATIVE
    assert cs.sqlite_rollout_path(tmp_path / "nowhere", THREAD) is None
