"""SQLite persistence for runs, the append-only event log and domain records."""
from __future__ import annotations

import json
import sqlite3
import threading
import time


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, title TEXT, status TEXT, created REAL, updated REAL, body TEXT);
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts REAL, agent TEXT,
                    kind TEXT, message TEXT, data TEXT);
                CREATE INDEX IF NOT EXISTS ev_run ON events(run_id, seq);
                CREATE TABLE IF NOT EXISTS records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, kind TEXT, ts REAL, body TEXT);
                CREATE INDEX IF NOT EXISTS rec_run ON records(run_id, kind);
                """
            )

    def save_run(self, run: dict):
        run["updated"] = time.time()
        with self.lock:
            self.conn.execute(
                "INSERT INTO runs(id,title,status,created,updated,body) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET status=excluded.status, updated=excluded.updated, body=excluded.body",
                (run["id"], run.get("title", ""), run["status"], run["created"], run["updated"], json.dumps(run, default=str)),
            )
            self.conn.commit()

    def get_run(self, run_id: str):
        with self.lock:
            r = self.conn.execute("SELECT body FROM runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(r["body"]) if r else None

    def list_runs(self, limit: int = 50):
        with self.lock:
            rows = self.conn.execute(
                "SELECT id,title,status,created,updated FROM runs ORDER BY created DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def add_event(self, run_id, agent, kind, message, data=None):
        with self.lock:
            self.conn.execute(
                "INSERT INTO events(run_id,ts,agent,kind,message,data) VALUES(?,?,?,?,?,?)",
                (run_id, time.time(), agent, kind, message, json.dumps(data, default=str) if data is not None else None),
            )
            self.conn.commit()

    def events(self, run_id, after: int = 0):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq", (run_id, after)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["data"] = json.loads(d["data"]) if d["data"] else None
            out.append(d)
        return out

    def add_record(self, run_id, kind, body):
        with self.lock:
            self.conn.execute("INSERT INTO records(run_id,kind,ts,body) VALUES(?,?,?,?)",
                              (run_id, kind, time.time(), json.dumps(body, default=str)))
            self.conn.commit()

    def records(self, kind=None, run_id=None, limit=500):
        q, args = "SELECT * FROM records WHERE 1=1", []
        if kind:
            q += " AND kind=?"; args.append(kind)
        if run_id:
            q += " AND run_id=?"; args.append(run_id)
        q += " ORDER BY id DESC LIMIT ?"; args.append(limit)
        with self.lock:
            rows = self.conn.execute(q, args).fetchall()
        return [{**dict(r), "body": json.loads(r["body"])} for r in rows]
