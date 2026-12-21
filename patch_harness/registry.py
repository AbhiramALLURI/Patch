"""Durable run history for one local API process."""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3


def now() -> str:
    return datetime.now(UTC).isoformat()


class Registry:
    def __init__(self, path: Path):
        self.path = path
        self.write("""
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                task TEXT NOT NULL,
                status TEXT NOT NULL,
                pid INTEGER,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                exit_code INTEGER,
                error TEXT
            )
        """)

        # Existing databases keep their history and run without a default limit.
        with closing(sqlite3.connect(path)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
            if "timeout_seconds" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN timeout_seconds INTEGER")

            if "queue_config" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN queue_config TEXT")
            if "profile" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN profile TEXT NOT NULL DEFAULT 'default'")
            db.execute("CREATE INDEX IF NOT EXISTS waiting ON runs(status) WHERE status='queued'")

    def enqueue(self, run_id: str, task: str, timeout: int | None, config: str, profile: str = "default") -> None:
        self.write("""INSERT INTO runs(run_id,task,status,created_at,timeout_seconds,queue_config,profile)
                      VALUES (?,?,'queued',?,?,?,?)""", run_id, task, now(), timeout, config, profile)

    def claim(self) -> dict | None:
        # Select and reserve the oldest waiting row in a single SQLite statement.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            row = db.execute("""UPDATE runs SET status='starting'
                WHERE rowid=(SELECT rowid FROM runs WHERE status='queued' ORDER BY rowid LIMIT 1)
                RETURNING run_id,task,queue_config,profile""").fetchone()
            return dict(row) if row else None

    def cancel_queued(self, run_id: str) -> bool:
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute("""UPDATE runs SET status='cancelled',finished_at=?
                WHERE run_id=? AND status='queued'""", (now(), run_id)).rowcount == 1

    def unfinished(self) -> list[str]:
        with closing(sqlite3.connect(self.path)) as db:
            return [row[0] for row in db.execute(
                "SELECT run_id FROM runs WHERE status IN ('starting','running','unknown','cancelling','timing_out')"
            )]

    def recover(self, run_id: str, status: str) -> None:
        # Neither the exact exit time nor the OS exit code survives loss of the parent.
        self.write("""UPDATE runs SET status=? WHERE run_id=?
                      AND status IN ('starting','running','unknown','cancelling','timing_out')""", status, run_id)

    def write(self, sql: str, *params) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(sql, params)

    def create(self, run_id: str, task: str, timeout_seconds: int | None = None) -> None:
        self.write("""INSERT INTO runs(run_id,task,status,created_at,timeout_seconds)
                      VALUES (?,?,'starting',?,?)""", run_id, task, now(), timeout_seconds)

    def start(self, run_id: str, pid: int) -> None:
        self.write("UPDATE runs SET status='running',pid=?,started_at=? WHERE run_id=?",
                   pid, now(), run_id)

    def stopping(self, run_id: str, status: str) -> None:
        self.write("""UPDATE runs SET status=?
                      WHERE run_id=? AND status='running'""", status, run_id)

    def finish(self, run_id: str, code: int | None, error: str | None = None) -> None:
        if code is None and error is None:
            error = "Worker launch failed"
        self.write("""UPDATE runs SET status=CASE WHEN status='cancelling'
                      THEN 'cancelled' WHEN status='timing_out' THEN 'timed_out' ELSE ? END,finished_at=?,exit_code=?,error=?
                      WHERE run_id=?""",
                   "succeeded" if code == 0 else "failed", now(), code, error, run_id)

    def get(self, run_id: str) -> dict | None:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            return dict(row) if row else None

    def recent(self, limit: int, offset: int) -> list[dict]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT * FROM runs ORDER BY rowid DESC LIMIT ? OFFSET ?", (limit, offset)
            )]
