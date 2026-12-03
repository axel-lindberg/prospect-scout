"""SQLite record of API runs: status, domains and results (PLAN.md §5.7).

Statuses: queued -> running -> done | failed. A run left queued or running when the server
stops is marked `interrupted` at the next start: its background task is gone.
"""

import contextlib
import datetime as dt
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


class RunStore:
    """One short-lived connection per call, so it is safe from any thread."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS runs ("
                " run_id TEXT PRIMARY KEY, status TEXT NOT NULL, domains TEXT NOT NULL,"
                " created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,"
                " results TEXT, error TEXT, slack TEXT)"
            )

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """A connection that commits on success, rolls back on error, and always closes."""
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _update(self, run_id: str, **fields: object) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._connect() as conn:
            conn.execute(f"UPDATE runs SET {cols} WHERE run_id = ?", (*fields.values(), run_id))

    def create(self, run_id: str, domains: list[str]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, status, domains, created_at) VALUES (?, 'queued', ?, ?)",
                (run_id, json.dumps(domains), _now()),
            )

    def start(self, run_id: str) -> None:
        self._update(run_id, status="running", started_at=_now())

    def finish(self, run_id: str, results: list[dict], slack: str) -> None:
        self._update(run_id, status="done", finished_at=_now(), results=json.dumps(results), slack=slack)

    def fail(self, run_id: str, error: str, slack: str) -> None:
        self._update(run_id, status="failed", finished_at=_now(), error=error, slack=slack)

    def mark_interrupted(self) -> int:
        """Mark runs a previous server process never finished. Returns how many."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE runs SET status = 'interrupted', finished_at = ?,"
                " error = 'the server stopped before the run finished' WHERE status IN ('queued', 'running')",
                (_now(),),
            )
            return cur.rowcount

    def get(self, run_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["domains"] = json.loads(out["domains"])
        out["results"] = json.loads(out["results"]) if out["results"] else None
        return out
