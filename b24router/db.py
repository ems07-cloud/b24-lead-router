"""Журнал назначений в SQLite."""
from __future__ import annotations

import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
  lead_id TEXT PRIMARY KEY, manager_id INTEGER, status_at_assign TEXT, assigned_at INTEGER,
  tried TEXT, state TEXT);                       -- state: waiting | taken | exhausted | manual
CREATE TABLE IF NOT EXISTS phones (phone TEXT, lead_id TEXT);
CREATE INDEX IF NOT EXISTS ix_phones ON phones(phone);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, lead_id TEXT, kind TEXT,   -- assign | reassign | taken | stop
  manager_id INTEGER, from_manager_id INTEGER, reason TEXT, title TEXT, amount REAL, source TEXT);
"""


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def lead(self, lead_id: str):
        return self.conn.execute("SELECT * FROM leads WHERE lead_id=?", (lead_id,)).fetchone()

    def save_lead(self, lead_id, manager_id, status, ts, tried: list[int], state="waiting"):
        self.conn.execute("INSERT OR REPLACE INTO leads VALUES (?,?,?,?,?,?)",
                          (lead_id, manager_id, status, ts, json.dumps(tried), state))
        self.conn.commit()

    def set_state(self, lead_id: str, state: str):
        self.conn.execute("UPDATE leads SET state=? WHERE lead_id=?", (state, lead_id))
        self.conn.commit()

    def add_phones(self, lead_id: str, phones: list[str]):
        self.conn.executemany("INSERT INTO phones VALUES (?,?)", [(p, lead_id) for p in phones])
        self.conn.commit()

    def previous_manager(self, phones: list[str], exclude_lead: str):
        """Менеджер последнего другого лида с таким же телефоном."""
        if not phones:
            return None
        q = ("SELECT l.manager_id, p.phone FROM phones p JOIN leads l ON l.lead_id=p.lead_id "
             f"WHERE p.phone IN ({','.join('?' * len(phones))}) AND p.lead_id<>? "
             "ORDER BY l.assigned_at DESC, l.rowid DESC LIMIT 1")
        return self.conn.execute(q, (*phones, exclude_lead)).fetchone()

    def waiting(self):
        return self.conn.execute("SELECT * FROM leads WHERE state='waiting'").fetchall()

    def log(self, ts, lead_id, kind, manager_id, from_manager_id, reason, title="", amount=0.0, source=""):
        self.conn.execute("INSERT INTO decisions (ts,lead_id,kind,manager_id,from_manager_id,reason,title,amount,source)"
                          " VALUES (?,?,?,?,?,?,?,?,?)",
                          (ts, lead_id, kind, manager_id, from_manager_id, reason, title, amount, source))
        self.conn.commit()

    def received_since(self, ts: int) -> dict[int, int]:
        rows = self.conn.execute("SELECT manager_id, COUNT(*) n FROM decisions "
                                 "WHERE kind IN ('assign','reassign') AND ts>=? GROUP BY manager_id", (ts,))
        return {r["manager_id"]: r["n"] for r in rows}

    def stats(self) -> dict[int, dict[str, int]]:
        out: dict[int, dict[str, int]] = {}

        def put(rows, key):
            for r in rows:
                out.setdefault(r[0], {})[key] = r[1]
        c = self.conn
        put(c.execute("SELECT manager_id, COUNT(*) FROM decisions WHERE kind IN ('assign','reassign') GROUP BY 1"), "received")
        put(c.execute("SELECT from_manager_id, COUNT(*) FROM decisions WHERE kind='reassign' GROUP BY 1"), "handed")
        put(c.execute("SELECT manager_id, COUNT(*) FROM decisions WHERE kind='taken' GROUP BY 1"), "taken")
        return out

    def decisions(self, limit=200):
        return self.conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
