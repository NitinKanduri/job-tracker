"""
SQLite storage for the job tracker.

One file on disk (jobs.db). No server, no setup. Back it up by copying the
file; version it by committing it, or export to CSV from the UI.

The pipeline is defined once, in STATUSES below. Everything else -- the API,
the sidebar groups, the colours, the CSV -- reads from that list, so adding a
stage means editing one place.
"""

import sqlite3
import os
from datetime import datetime, timezone
from typing import Optional

DB_PATH = os.environ.get("JOB_TRACKER_DB", "jobs.db")

# ---------------------------------------------------------------------------
# The pipeline. Order here is the order shown in the sidebar.
#
#   key         stored in the database
#   label       shown in the UI
#   colour      the stripe on each row; also the dot in the timeline
#   is_open     counts as a live lead (drives the "N live" tally)
#   post_apply  reaching this stage means the application went out, so
#               applied_at gets stamped and kept
# ---------------------------------------------------------------------------
STATUSES = [
    {"key": "to_apply",     "label": "To apply",     "colour": "#A9691A",
     "is_open": True,  "post_apply": False},
    {"key": "applied",      "label": "Applied",      "colour": "#3D6591",
     "is_open": True,  "post_apply": True},
    {"key": "interviewing", "label": "Interviewing", "colour": "#6A4A8C",
     "is_open": True,  "post_apply": True},
    {"key": "offer",        "label": "Offer",        "colour": "#2E6B60",
     "is_open": True,  "post_apply": True},
    {"key": "rejected",     "label": "Rejected",     "colour": "#9AA1A6",
     "is_open": False, "post_apply": True},
]

STATUS_KEYS = tuple(s["key"] for s in STATUSES)
DEFAULT_STATUS = STATUS_KEYS[0]
_BY_KEY = {s["key"]: s for s in STATUSES}

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    url              TEXT    NOT NULL UNIQUE,
    title            TEXT,
    company          TEXT,
    location         TEXT,
    description      TEXT,           -- markdown, for reading
    description_html TEXT,           -- original, kept in case we want it later
    employment_type  TEXT,
    salary           TEXT,
    source           TEXT,           -- which extractor produced this
    status           TEXT    NOT NULL DEFAULT 'to_apply',
    notes            TEXT    DEFAULT '',
    applied_at       TEXT,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL
);

-- Every stage change, so the reading pane can show a timeline.
CREATE TABLE IF NOT EXISTS status_events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    status TEXT    NOT NULL,
    at     TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_status  ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_job   ON status_events(job_id, at);
"""

# Fields the client is allowed to edit by hand when a parse comes back thin.
EDITABLE = (
    "title", "company", "location", "description",
    "employment_type", "salary", "notes",
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        # Backfill a first event for any job saved before history existed,
        # so rows from an older database still render a timeline.
        conn.execute(
            """
            INSERT INTO status_events (job_id, status, at)
            SELECT id, 'to_apply', created_at FROM jobs
            WHERE id NOT IN (SELECT job_id FROM status_events)
            """
        )


def _row_to_dict(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in row.keys()}


# ------------------------------------------------------------------ reads

def find_by_url(url: str) -> Optional[dict]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE url = ?", (url,)).fetchone()
        return _row_to_dict(row) if row else None


def get(job_id: int) -> Optional[dict]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_dict(row) if row else None


def history(job_id: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT status, at FROM status_events WHERE job_id = ? ORDER BY at, id",
            (job_id,),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_jobs(status: Optional[str] = None, search: Optional[str] = None) -> list[dict]:
    sql = "SELECT * FROM jobs"
    clauses, params = [], []

    if status in STATUS_KEYS:
        clauses.append("status = ?")
        params.append(status)

    if search:
        clauses.append("(title LIKE ? OR company LIKE ? OR location LIKE ?)")
        like = f"%{search}%"
        params += [like, like, like]

    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC"

    with connect() as conn:
        return [_row_to_dict(r) for r in conn.execute(sql, params).fetchall()]


def counts() -> dict:
    with connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
        ).fetchall()
    by_status = {r["status"]: r["n"] for r in rows}

    out = {k: by_status.get(k, 0) for k in STATUS_KEYS}
    out["total"] = sum(by_status.values())
    out["open"] = sum(n for k, n in by_status.items()
                      if _BY_KEY.get(k, {}).get("is_open"))
    return out


# ----------------------------------------------------------------- writes

def insert(job: dict) -> dict:
    ts = now()
    with connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO jobs (url, title, company, location, description,
                              description_html, employment_type, salary,
                              source, status, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
            """,
            (
                job["url"], job.get("title"), job.get("company"),
                job.get("location"), job.get("description"),
                job.get("description_html"), job.get("employment_type"),
                job.get("salary"), job.get("source"), DEFAULT_STATUS, ts, ts,
            ),
        )
        job_id = cur.lastrowid
        conn.execute(
            "INSERT INTO status_events (job_id, status, at) VALUES (?, ?, ?)",
            (job_id, DEFAULT_STATUS, ts),
        )
    return get(job_id)


def set_status(job_id: int, status: str) -> Optional[dict]:
    if status not in STATUS_KEYS:
        raise ValueError(f"Unknown status: {status}")

    current = get(job_id)
    if not current:
        return None
    if current["status"] == status:
        return current  # no-op; don't pollute the timeline with repeats

    ts = now()
    if _BY_KEY[status]["post_apply"]:
        # Already applied at some point? Keep the original date. Moving to
        # Interviewing doesn't mean he applied again today.
        applied_at = current["applied_at"] or ts
    else:
        applied_at = None  # dragged back to To apply; the application is void

    with connect() as conn:
        conn.execute(
            "UPDATE jobs SET status = ?, applied_at = ?, updated_at = ? WHERE id = ?",
            (status, applied_at, ts, job_id),
        )
        conn.execute(
            "INSERT INTO status_events (job_id, status, at) VALUES (?, ?, ?)",
            (job_id, status, ts),
        )
    return get(job_id)


def update_fields(job_id: int, fields: dict) -> Optional[dict]:
    """Hand-edit a job. Silently ignores keys that aren't user-editable."""
    allowed = {k: v for k, v in fields.items() if k in EDITABLE}
    if not allowed:
        return get(job_id)

    assignments = ", ".join(f"{k} = ?" for k in allowed)
    params = list(allowed.values()) + [now(), job_id]
    with connect() as conn:
        conn.execute(
            f"UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ?", params
        )
    return get(job_id)


def delete(job_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        return cur.rowcount > 0
