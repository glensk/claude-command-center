"""The shared file in the owner's format with views (``user_version`` 1000), as ccc uses it."""

from __future__ import annotations

import sqlite3
from pathlib import Path

#: Claims, their views and the owner's trigger that moves them when ccc accepts a succession.
VIEWS_DDL = """
DROP TABLE IF EXISTS holdings;
CREATE TABLE ticket(id INTEGER PRIMARY KEY, parent INTEGER, step TEXT,
  status TEXT NOT NULL DEFAULT 'open');
CREATE TABLE claim(id INTEGER PRIMARY KEY, ticket INTEGER NOT NULL REFERENCES ticket(id),
  session TEXT NOT NULL, since INTEGER NOT NULL, ended INTEGER, reason TEXT);
CREATE UNIQUE INDEX claim_one ON claim(ticket) WHERE ended IS NULL;
CREATE VIEW name_of(id, name) AS SELECT id,
  CASE WHEN step IS NULL THEN CAST(id AS TEXT) ELSE parent||'/'||step END FROM ticket;
CREATE VIEW core_ticket_v1 AS SELECT t.id, n.name, t.status
  FROM ticket t JOIN name_of n ON n.id = t.id;
CREATE VIEW core_claim_v1 AS SELECT n.name, c.ticket AS id, c.session, c.since, c.ended, c.reason
  FROM claim c JOIN name_of n ON n.id = c.ticket;
INSERT INTO ticket(id, parent, step) VALUES (7, NULL, NULL), (8, NULL, NULL), (9, NULL, NULL),
  (1000001, 7, 'B4');
"""
TRIGGER_DDL = """
CREATE TRIGGER ccc_accepted AFTER UPDATE OF state ON ccc_thread_successions
  WHEN NEW.state = 'accepted' AND OLD.state <> 'accepted' BEGIN
  UPDATE claim SET session = NEW.target_session
    WHERE session = NEW.source_session AND ended IS NULL; END;
"""


def add_views(path: Path, claims: dict[int, str]) -> Path:
    """Turn *path* (new, or with the ``ccc_*`` tables) into that format, in WAL mode.

    *claims* are the open ones, row id → session; ticket 9 has an ended claim of ``s1``.
    Nobody has the file open afterwards, so no ``-wal`` and ``-shm`` lie beside it.
    """
    conn = sqlite3.connect(path)
    conn.executescript(VIEWS_DDL)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'ccc_thread_successions'").fetchone():
        conn.executescript(TRIGGER_DDL)
    conn.execute(
        "INSERT INTO claim(ticket, session, since, ended, reason) VALUES (9, 's1', 1, 2, 'done')"
    )
    conn.executemany("INSERT INTO claim(ticket, session, since) VALUES (?, ?, 1)", claims.items())
    conn.commit()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA user_version = 1000")
    conn.close()
    return path
