"""
db.py
=====
SQLite data-access layer for the Course Registration Agentic Workflow.

Why this file exists (design rationale for evaluation):
-------------------------------------------------------
* Single source of truth for the schema (DDL lives in ONE place).
* Every SQL statement uses parameter binding (?) -- never string
  formatting -- so user input can never become SQL.
* Every write goes through a small set of helpers that also maintain
  `updated_at` timestamps, keeping workflow state auditable.
* Cross-table critical sections (e.g. seat allocation at confirmation
  time) are exposed as ATOMIC helpers so workflow.py never needs to open
  its own connection or write its own SQL.
* The Streamlit UI and the agent workflow import ONLY these functions.

Tables
------
students          : one row per student + JSON enrolment state
courses           : one row per course (prerequisites, seats, time slot)
registration_runs : one row per workflow run (state machine incl. PAUSED,
                    AWAITING_CONFIRMATION, CANCELLED)
run_steps         : one row per canonical step per run; status is updated
                    in place (PENDING -> IN_PROGRESS -> COMPLETED/FAILED)

Schema versioning
-----------------
`PRAGMA user_version` stores the schema version. init_db() runs a small,
data-preserving migration for databases created before v2 (whose status
vocabulary used SUCCESS/RUNNING instead of COMPLETED/IN_PROGRESS).

Run `python db.py` to initialise/migrate the database and print a health check.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

# Anchored to this file's folder so the DB is found regardless of the
# working directory Streamlit / the CLI is launched from.
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "course_registration.db"

SCHEMA_VERSION = 2

# Allowed lifecycle states (enforced by CHECK constraints in the DDL).
# A run moves: IN_PROGRESS -> AWAITING_CONFIRMATION -> COMPLETED
#              IN_PROGRESS -> FAILED   (a validation check failed)
#              any active -> PAUSED -> (resume) -> IN_PROGRESS/...
#              AWAITING_CONFIRMATION -> CANCELLED   (student rejected)
RUN_STATUSES = (
    "IN_PROGRESS",
    "PAUSED",
    "AWAITING_CONFIRMATION",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
    "REJECTED",  # alternative spelling for a rejection; workflow uses CANCELLED
)
STEP_STATUSES = ("PENDING", "IN_PROGRESS", "COMPLETED", "FAILED", "PAUSED")

ACTIVE_RUN_STATUSES = ("IN_PROGRESS", "PAUSED", "AWAITING_CONFIRMATION")

# The canonical, ordered step pipeline every run executes. Shared by
# workflow.py (which drives them) and seed_db.py (which pre-creates them
# for the PAUSED demo runs), so the vocabulary lives here.
CANONICAL_STEP_NAMES = (
    "verify_student",
    "check_prerequisites",
    "check_fee_status",
    "check_available_seats",
    "detect_timetable_conflict",
    "student_confirmation",
)

# Columns application code is allowed to write. Column names cannot be SQL
# parameters, so update helpers validate them against these allow-lists.
STUDENT_UPDATABLE_COLUMNS = frozenset(
    {"student_name", "fee_status", "completed_courses", "registered_slots"}
)
COURSE_UPDATABLE_COLUMNS = frozenset(
    {"course_name", "prerequisite", "available_seats", "time_slot"}
)
RUN_UPDATABLE_COLUMNS = frozenset(
    {"current_step", "run_status", "pending_approval"}
)
STEP_UPDATABLE_COLUMNS = frozenset({"step_status", "result_message"})


class AllocationError(RuntimeError):
    """Raised when final seat allocation cannot be committed (e.g. the last
    seat was taken between the gate check and confirmation). The surrounding
    transaction is rolled back automatically, so the database is unchanged."""


# --------------------------------------------------------------------------
# Connection handling
# --------------------------------------------------------------------------

def utc_now() -> str:
    """Current UTC time as an ISO-8601 string with a trailing 'Z'.

    ISO-8601 strings sort lexicographically, so they can be compared
    directly in SQL ('ORDER BY updated_at') and are timezone-unambiguous.
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def get_connection(db_path: str | Path = DB_PATH) -> sqlite3.Connection:
    """Open a new SQLite connection with sensible defaults.

    * Row factory gives dict-like access: row["student_id"].
    * Foreign keys are OFF by default in SQLite; we turn them ON per
      connection so the FK rules in the schema are actually enforced.
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


@contextmanager
def get_db(db_path: str | Path = DB_PATH) -> Iterator[sqlite3.Connection]:
    """Context manager that opens, yields, and always closes a connection.

    Commits on success, rolls back on any exception -- so a multi-statement
    critical section is all-or-nothing. This is the ONLY connection pattern
    used in this module.
    """
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _rows_to_dicts(rows: Sequence[sqlite3.Row]) -> list[dict[str, Any]]:
    """Convert sqlite3.Row objects to plain dicts (JSON-friendly for UI)."""
    return [dict(row) for row in rows]


# --------------------------------------------------------------------------
# Generic safe query helpers (parameterised only)
# --------------------------------------------------------------------------

def execute(
    sql: str,
    params: Sequence[Any] = (),
    db_path: str | Path = DB_PATH,
) -> int:
    """Run one INSERT/UPDATE/DELETE with bound parameters.

    Returns the rowid of the last inserted row. Callers must pass ?
    placeholders; never format SQL strings.
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(sql, tuple(params))
        return cursor.lastrowid or 0


def fetch_one(
    sql: str,
    params: Sequence[Any] = (),
    db_path: str | Path = DB_PATH,
) -> Optional[dict[str, Any]]:
    """Run a SELECT and return the first row as a dict (or None)."""
    with get_db(db_path) as conn:
        row = conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row is not None else None


def fetch_all(
    sql: str,
    params: Sequence[Any] = (),
    db_path: str | Path = DB_PATH,
) -> list[dict[str, Any]]:
    """Run a SELECT and return ALL rows as a list of dicts."""
    with get_db(db_path) as conn:
        return _rows_to_dicts(conn.execute(sql, tuple(params)).fetchall())


# --------------------------------------------------------------------------
# Schema (single source of truth)
# --------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS students (
    student_id        TEXT PRIMARY KEY,                 -- e.g. 'S001'
    student_name      TEXT NOT NULL,
    fee_status        TEXT NOT NULL DEFAULT 'UNPAID'
                      CHECK (fee_status IN ('PAID', 'UNPAID')),  -- required values
    -- Supporting columns for the agent's pre-checks:
    completed_courses TEXT NOT NULL DEFAULT '[]',       -- JSON list, e.g. '["CS101"]'
    registered_slots  TEXT NOT NULL DEFAULT '[]',       -- JSON list, e.g. '["A","C"]'
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS courses (
    course_code     TEXT PRIMARY KEY,                   -- e.g. 'CS102'
    course_name     TEXT NOT NULL,
    prerequisite    TEXT,                               -- course_code or NULL
    available_seats INTEGER NOT NULL DEFAULT 0
                    CHECK (available_seats >= 0),       -- never negative
    -- Supporting column for the timetable-clash check:
    time_slot       TEXT NOT NULL,                      -- 'A','B','C' ... overlapping by definition
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    -- Logical integrity: a prerequisite must point at a real course.
    -- NULL / empty prerequisite = no prerequisite.
    FOREIGN KEY (prerequisite) REFERENCES courses (course_code)
        ON UPDATE CASCADE ON DELETE SET NULL,
    CHECK (prerequisite IS NULL OR length(prerequisite) > 0)
);

CREATE TABLE IF NOT EXISTS registration_runs (
    run_id           TEXT PRIMARY KEY,                  -- e.g. 'RUN-4F2A9C1B'
    student_id       TEXT NOT NULL,
    course_code      TEXT NOT NULL,
    current_step     TEXT NOT NULL DEFAULT 'START',     -- canonical step name
    run_status       TEXT NOT NULL DEFAULT 'IN_PROGRESS'
                     CHECK (run_status IN ('IN_PROGRESS','PAUSED','AWAITING_CONFIRMATION',
                                           'COMPLETED','FAILED','CANCELLED','REJECTED')),
    pending_approval INTEGER NOT NULL DEFAULT 0
                     CHECK (pending_approval IN (0, 1)),-- 1 = human must approve/reject
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    FOREIGN KEY (student_id) REFERENCES students (student_id)
        ON UPDATE CASCADE ON DELETE CASCADE,
    FOREIGN KEY (course_code) REFERENCES courses (course_code)
        ON UPDATE CASCADE ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS run_steps (
    step_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         TEXT NOT NULL,
    step_name      TEXT NOT NULL,
    step_status    TEXT NOT NULL
                   CHECK (step_status IN ('PENDING','IN_PROGRESS','COMPLETED','FAILED','PAUSED')),
    result_message TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    FOREIGN KEY (run_id) REFERENCES registration_runs (run_id)
        ON UPDATE CASCADE ON DELETE CASCADE,          -- deleting a run purges its log
    UNIQUE (run_id, step_name)                        -- one canonical row per step
);
"""

INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_runs_status        ON registration_runs (run_status);
CREATE INDEX IF NOT EXISTS idx_runs_student       ON registration_runs (student_id);
CREATE INDEX IF NOT EXISTS idx_run_steps_run      ON run_steps (run_id, step_id);
"""


def init_db(db_path: str | Path = DB_PATH) -> None:
    """Create tables/indexes if missing, migrating old schemas in place.

    Idempotent: safe to call on every app start. A pre-v2 database (old
    step-status vocabulary) is rebuilt table-by-table with its data copied
    across, so seeded demo runs survive the upgrade.
    """
    with get_db(db_path) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        app_tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('students','courses','registration_runs','run_steps')"
            )
        }
        if app_tables and version < SCHEMA_VERSION:
            _migrate_schema(conn, version)
        conn.executescript(SCHEMA_SQL)
        conn.executescript(INDEX_SQL)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _migrate_schema(conn: sqlite3.Connection, from_version: int) -> None:
    """One-way migration for databases created before SCHEMA_VERSION 2.

    Only the CHECK-constraint vocabulary changed:
      run_steps: RUNNING -> IN_PROGRESS, SUCCESS -> COMPLETED, SKIPPED -> PENDING
      registration_runs: new allowed states AWAITING_CONFIRMATION/CANCELLED/REJECTED
    SQLite cannot alter CHECK constraints in place, so both tables are
    rebuilt: rename old -> create new -> copy with mapping -> drop old.
    """
    if from_version >= SCHEMA_VERSION:
        return
    conn.execute("PRAGMA foreign_keys = OFF;")  # allow table swaps mid-migration
    conn.executescript(
        """
        ALTER TABLE run_steps         RENAME TO run_steps_legacy;
        ALTER TABLE registration_runs RENAME TO registration_runs_legacy;
        """
    )
    conn.executescript(SCHEMA_SQL)  # creates the new-vocabulary tables
    conn.executescript(
        """
        INSERT INTO registration_runs
            (run_id, student_id, course_code, current_step, run_status,
             pending_approval, created_at, updated_at)
        SELECT run_id, student_id, course_code, current_step, run_status,
               pending_approval, created_at, updated_at
        FROM registration_runs_legacy;

        INSERT INTO run_steps
            (step_id, run_id, step_name, step_status, result_message,
             created_at, updated_at)
        SELECT step_id, run_id, step_name,
               CASE step_status
                   WHEN 'SUCCESS' THEN 'COMPLETED'
                   WHEN 'RUNNING' THEN 'IN_PROGRESS'
                   WHEN 'SKIPPED' THEN 'PENDING'
                   ELSE step_status
               END,
               result_message, created_at, updated_at
        FROM run_steps_legacy;

        DROP TABLE run_steps_legacy;
        DROP TABLE registration_runs_legacy;
        """
    )
    conn.execute("PRAGMA foreign_keys = ON;")


# --------------------------------------------------------------------------
# JSON helpers for the list-like columns
# --------------------------------------------------------------------------

def parse_json_list(raw: Optional[str]) -> list[str]:
    """Safely parse a JSON list stored in TEXT columns.

    Defensive on purpose: NULL, empty, or corrupted values yield []
    instead of crashing the workflow mid-run.
    """
    if not raw:
        return []
    try:
        value = json.loads(raw)
        return value if isinstance(value, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def dumps_json_list(values: Sequence[str]) -> str:
    """Serialise a list of strings back to compact JSON for storage."""
    return json.dumps(list(values))


# --------------------------------------------------------------------------
# Students
# --------------------------------------------------------------------------

def fetch_all_students(db_path: str | Path = DB_PATH) -> list[dict[str, Any]]:
    """All students, ordered by id. JSON columns are decoded for the UI."""
    students = fetch_all("SELECT * FROM students ORDER BY student_id", db_path=db_path)
    for student in students:
        student["completed_courses"] = parse_json_list(student["completed_courses"])
        student["registered_slots"] = parse_json_list(student["registered_slots"])
    return students


def get_student(student_id: str, db_path: str | Path = DB_PATH) -> Optional[dict[str, Any]]:
    """One student by id (JSON columns decoded), or None if absent."""
    student = fetch_one(
        "SELECT * FROM students WHERE student_id = ?", (student_id,), db_path=db_path
    )
    if student is not None:
        student["completed_courses"] = parse_json_list(student["completed_courses"])
        student["registered_slots"] = parse_json_list(student["registered_slots"])
    return student


def create_student(
    student_id: str,
    student_name: str,
    fee_status: str = "UNPAID",
    completed_courses: Sequence[str] = (),
    registered_slots: Sequence[str] = (),
    db_path: str | Path = DB_PATH,
) -> None:
    """Insert a student. Lists are stored as JSON text."""
    execute(
        """
        INSERT INTO students
            (student_id, student_name, fee_status,
             completed_courses, registered_slots, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            student_id,
            student_name,
            fee_status,
            dumps_json_list(completed_courses),
            dumps_json_list(registered_slots),
            utc_now(),
            utc_now(),
        ),
        db_path=db_path,
    )


def update_student(
    student_id: str,
    fields: dict[str, Any],
    db_path: str | Path = DB_PATH,
) -> None:
    """Update allow-listed student columns and bump updated_at.

    Values for completed_courses / registered_slots may be Python lists;
    they are JSON-encoded here so callers stay clean.
    """
    _guarded_update(
        table="students",
        key_column="student_id",
        key_value=student_id,
        fields=fields,
        allowed_columns=STUDENT_UPDATABLE_COLUMNS,
        json_list_columns={"completed_courses", "registered_slots"},
        db_path=db_path,
    )


# --------------------------------------------------------------------------
# Courses
# --------------------------------------------------------------------------

def fetch_all_courses(db_path: str | Path = DB_PATH) -> list[dict[str, Any]]:
    """All courses, ordered by code."""
    return fetch_all("SELECT * FROM courses ORDER BY course_code", db_path=db_path)


def get_course(course_code: str, db_path: str | Path = DB_PATH) -> Optional[dict[str, Any]]:
    """One course by code, or None."""
    return fetch_one(
        "SELECT * FROM courses WHERE course_code = ?", (course_code,), db_path=db_path
    )


def create_course(
    course_code: str,
    course_name: str,
    prerequisite: Optional[str],
    available_seats: int,
    time_slot: str,
    db_path: str | Path = DB_PATH,
) -> None:
    """Insert a course. Pass None for 'no prerequisite'."""
    execute(
        """
        INSERT INTO courses
            (course_code, course_name, prerequisite, available_seats,
             time_slot, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            course_code,
            course_name,
            prerequisite,
            available_seats,
            time_slot,
            utc_now(),
            utc_now(),
        ),
        db_path=db_path,
    )


def update_course(
    course_code: str,
    fields: dict[str, Any],
    db_path: str | Path = DB_PATH,
) -> None:
    """Update allow-listed course columns and bump updated_at."""
    _guarded_update(
        table="courses",
        key_column="course_code",
        key_value=course_code,
        fields=fields,
        allowed_columns=COURSE_UPDATABLE_COLUMNS,
        json_list_columns=set(),
        db_path=db_path,
    )


# --------------------------------------------------------------------------
# Registration runs (the workflow state machine)
# --------------------------------------------------------------------------

def create_run(
    student_id: str,
    course_code: str,
    run_id: Optional[str] = None,
    current_step: str = "START",
    db_path: str | Path = DB_PATH,
) -> str:
    """Create a new IN_PROGRESS run and return its run_id.

    A run_id is generated here (not by AUTOINCREMENT) because it is a
    business identifier the UI, logs, and agent all share.
    """
    import uuid

    run_id = run_id or f"RUN-{uuid.uuid4().hex[:8].upper()}"
    execute(
        """
        INSERT INTO registration_runs
            (run_id, student_id, course_code, current_step, run_status,
             pending_approval, created_at, updated_at)
        VALUES (?, ?, ?, ?, 'IN_PROGRESS', 0, ?, ?)
        """,
        (run_id, student_id, course_code, current_step, utc_now(), utc_now()),
        db_path=db_path,
    )
    return run_id


def get_run(run_id: str, db_path: str | Path = DB_PATH) -> Optional[dict[str, Any]]:
    """One run by id, or None."""
    return fetch_one(
        "SELECT * FROM registration_runs WHERE run_id = ?", (run_id,), db_path=db_path
    )


def fetch_all_runs(db_path: str | Path = DB_PATH) -> list[dict[str, Any]]:
    """All runs, newest first (for the Streamlit run list)."""
    return fetch_all(
        "SELECT * FROM registration_runs ORDER BY created_at DESC, run_id",
        db_path=db_path,
    )


def fetch_runs_by_status(
    run_status: str, db_path: str | Path = DB_PATH
) -> list[dict[str, Any]]:
    """Runs in a given state -- e.g. fetch_runs_by_status('PAUSED') to
    list resumable workflows, or 'AWAITING_CONFIRMATION' for the gate."""
    if run_status not in RUN_STATUSES:
        raise ValueError(f"Unknown run_status {run_status!r}; expected one of {RUN_STATUSES}")
    return fetch_all(
        "SELECT * FROM registration_runs WHERE run_status = ? ORDER BY updated_at DESC",
        (run_status,),
        db_path=db_path,
    )


def find_active_run(
    student_id: str, course_code: str, db_path: str | Path = DB_PATH
) -> Optional[dict[str, Any]]:
    """An unfinished run for this student+course (blocks duplicate starts)."""
    placeholders = ", ".join("?" for _ in ACTIVE_RUN_STATUSES)
    return fetch_one(
        f"""
        SELECT * FROM registration_runs
        WHERE student_id = ? AND course_code = ?
          AND run_status IN ({placeholders})
        ORDER BY updated_at DESC LIMIT 1
        """,
        (student_id, course_code, *ACTIVE_RUN_STATUSES),
        db_path=db_path,
    )


def find_completed_run(
    student_id: str, course_code: str, db_path: str | Path = DB_PATH
) -> Optional[dict[str, Any]]:
    """A COMPLETED run for this student+course (blocks duplicate registration)."""
    return fetch_one(
        """
        SELECT * FROM registration_runs
        WHERE student_id = ? AND course_code = ? AND run_status = 'COMPLETED'
        ORDER BY updated_at DESC LIMIT 1
        """,
        (student_id, course_code),
        db_path=db_path,
    )


def update_run(
    run_id: str,
    fields: dict[str, Any],
    db_path: str | Path = DB_PATH,
) -> None:
    """Update allow-listed run columns and bump updated_at."""
    if "run_status" in fields and fields["run_status"] not in RUN_STATUSES:
        raise ValueError(f"Unknown run_status {fields['run_status']!r}")
    _guarded_update(
        table="registration_runs",
        key_column="run_id",
        key_value=run_id,
        fields=fields,
        allowed_columns=RUN_UPDATABLE_COLUMNS,
        json_list_columns=set(),
        db_path=db_path,
    )


# --------------------------------------------------------------------------
# Run steps (per-run step state + audit trail)
# --------------------------------------------------------------------------

def get_run_step(
    run_id: str, step_name: str, db_path: str | Path = DB_PATH
) -> Optional[dict[str, Any]]:
    """One canonical step row for a run, or None."""
    return fetch_one(
        "SELECT * FROM run_steps WHERE run_id = ? AND step_name = ?",
        (run_id, step_name),
        db_path=db_path,
    )


def initialize_run_steps(
    run_id: str, step_names: Sequence[str], db_path: str | Path = DB_PATH
) -> None:
    """Create PENDING rows for `step_names`, skipping any that already exist.

    Idempotent -- safe to call on resume or on runs seeded by hand.
    The UNIQUE(run_id, step_name) constraint is the backstop.
    """
    with get_db(db_path) as conn:
        existing = {
            row["step_name"]
            for row in conn.execute(
                "SELECT step_name FROM run_steps WHERE run_id = ?", (run_id,)
            )
        }
        now = utc_now()
        for name in step_names:
            if name in existing:
                continue
            conn.execute(
                """
                INSERT INTO run_steps
                    (run_id, step_name, step_status, result_message, created_at, updated_at)
                VALUES (?, ?, 'PENDING', '', ?, ?)
                """,
                (run_id, name, now, now),
            )


def update_run_step(
    run_id: str,
    step_name: str,
    fields: dict[str, Any],
    db_path: str | Path = DB_PATH,
) -> None:
    """Update allow-listed step fields and bump updated_at."""
    if "step_status" in fields and fields["step_status"] not in STEP_STATUSES:
        raise ValueError(f"Unknown step_status {fields['step_status']!r}")
    set_sql, params = _build_set_clause(fields, STEP_UPDATABLE_COLUMNS, set())
    execute(
        f"UPDATE run_steps SET {set_sql} WHERE run_id = ? AND step_name = ?",
        params + [run_id, step_name],
        db_path=db_path,
    )


def add_run_step(
    run_id: str,
    step_name: str,
    step_status: str,
    result_message: str = "",
    db_path: str | Path = DB_PATH,
) -> int:
    """Append an extra audit row (non-canonical steps / manual notes).

    Canonical workflow steps are pre-created by initialize_run_steps() and
    updated in place with update_run_step(); this helper is for anything
    that only ever appends (e.g. an advisor override note).
    """
    if step_status not in STEP_STATUSES:
        raise ValueError(f"Unknown step_status {step_status!r}; expected one of {STEP_STATUSES}")
    return execute(
        """
        INSERT INTO run_steps
            (run_id, step_name, step_status, result_message, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (run_id, step_name, step_status, result_message, utc_now(), utc_now()),
        db_path=db_path,
    )


def fetch_run_steps(run_id: str, db_path: str | Path = DB_PATH) -> list[dict[str, Any]]:
    """All step rows for one run, in creation (execution) order."""
    return fetch_all(
        "SELECT * FROM run_steps WHERE run_id = ? ORDER BY step_id",
        (run_id,),
        db_path=db_path,
    )


def fetch_all_steps(db_path: str | Path = DB_PATH) -> list[dict[str, Any]]:
    """Every step in the system (admin / debugging view)."""
    return fetch_all(
        "SELECT * FROM run_steps ORDER BY run_id, step_id", db_path=db_path
    )


def update_run_with_step(
    run_id: str,
    run_fields: dict[str, Any],
    step_name: str,
    step_fields: dict[str, Any],
    db_path: str | Path = DB_PATH,
) -> None:
    """Update a run row AND one of its step rows in a SINGLE transaction.

    Used for every workflow transition so the run-level state
    (current_step/run_status/pending_approval) and the step-level state
    can never disagree after a crash mid-write.
    """
    if "run_status" in run_fields and run_fields["run_status"] not in RUN_STATUSES:
        raise ValueError(f"Unknown run_status {run_fields['run_status']!r}")
    if "step_status" in step_fields and step_fields["step_status"] not in STEP_STATUSES:
        raise ValueError(f"Unknown step_status {step_fields['step_status']!r}")

    with get_db(db_path) as conn:
        if run_fields:
            set_sql, params = _build_set_clause(run_fields, RUN_UPDATABLE_COLUMNS, set())
            conn.execute(
                f"UPDATE registration_runs SET {set_sql} WHERE run_id = ?",
                params + [run_id],
            )
        if step_fields:
            set_sql, params = _build_set_clause(step_fields, STEP_UPDATABLE_COLUMNS, set())
            conn.execute(
                f"UPDATE run_steps SET {set_sql} WHERE run_id = ? AND step_name = ?",
                params + [run_id, step_name],
            )


# --------------------------------------------------------------------------
# Atomic workflow critical section: final seat allocation
# --------------------------------------------------------------------------

def allocate_registration(
    run_id: str,
    student_id: str,
    course_code: str,
    confirmation_step_name: str,
    result_message_template: str = (
        "Registration confirmed. Seat allocated; {available_seats} seat(s) remain."
    ),
    db_path: str | Path = DB_PATH,
) -> dict[str, Any]:
    """Atomically finalise a registration after human approval.

    In ONE transaction:
      1. Decrement courses.available_seats by 1 -- guarded by
         `WHERE available_seats > 0`, so seats can never go negative even
         if two approvals race for the last seat (the loser gets 0 rows).
      2. Append the course's time_slot to students.registered_slots (JSON).
      3. Mark the confirmation step COMPLETED.
      4. Mark the run COMPLETED, pending_approval = 0, current_step = 'DONE'.

    Any failure raises AllocationError and rolls the whole transaction back
    (no partial allocation can exist). Returns allocation details.
    """
    with get_db(db_path) as conn:
        now = utc_now()

        cursor = conn.execute(
            """
            UPDATE courses
            SET available_seats = available_seats - 1, updated_at = ?
            WHERE course_code = ? AND available_seats > 0
            """,
            (now, course_code),
        )
        if cursor.rowcount == 0:
            raise AllocationError(
                f"No seats left for {course_code} at confirmation time; "
                "allocation aborted and seats were not changed."
            )

        course = conn.execute(
            "SELECT time_slot, available_seats FROM courses WHERE course_code = ?",
            (course_code,),
        ).fetchone()
        student = conn.execute(
            "SELECT registered_slots FROM students WHERE student_id = ?",
            (student_id,),
        ).fetchone()
        if course is None or student is None:
            raise AllocationError(
                f"Missing course/student row while allocating run {run_id}; transaction rolled back."
            )

        slot = course["time_slot"]
        slots = parse_json_list(student["registered_slots"])
        slot_added = slot not in slots
        if slot_added:
            slots.append(slot)
            conn.execute(
                "UPDATE students SET registered_slots = ?, updated_at = ? WHERE student_id = ?",
                (dumps_json_list(slots), now, student_id),
            )

        message = result_message_template.format(
            available_seats=course["available_seats"],
            time_slot=slot,
            course_code=course_code,
        )
        conn.execute(
            """
            UPDATE run_steps
            SET step_status = 'COMPLETED', result_message = ?, updated_at = ?
            WHERE run_id = ? AND step_name = ?
            """,
            (message, now, run_id, confirmation_step_name),
        )
        conn.execute(
            """
            UPDATE registration_runs
            SET run_status = 'COMPLETED', pending_approval = 0,
                current_step = 'DONE', updated_at = ?
            WHERE run_id = ?
            """,
            (now, run_id),
        )

        return {
            "available_seats": course["available_seats"],
            "time_slot": slot,
            "slot_added": slot_added,
            "registered_slots": slots,
            "step_message": message,
        }


def finalize_rejection(
    run_id: str,
    confirmation_step_name: str,
    message: str,
    run_status: str = "CANCELLED",
    db_path: str | Path = DB_PATH,
) -> None:
    """Atomically cancel a run after the student rejects at the gate.

    Marks the confirmation step FAILED and the run CANCELLED; seats and the
    student's timetable are deliberately untouched.
    """
    if run_status not in ("CANCELLED", "REJECTED"):
        raise ValueError("finalize_rejection expects run_status CANCELLED or REJECTED")
    with get_db(db_path) as conn:
        now = utc_now()
        conn.execute(
            """
            UPDATE run_steps
            SET step_status = 'FAILED', result_message = ?, updated_at = ?
            WHERE run_id = ? AND step_name = ?
            """,
            (message, now, run_id, confirmation_step_name),
        )
        conn.execute(
            """
            UPDATE registration_runs
            SET run_status = ?, pending_approval = 0, current_step = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (run_status, confirmation_step_name, now, run_id),
        )


# --------------------------------------------------------------------------
# Guarded update plumbing (used by the update_* helpers above)
# --------------------------------------------------------------------------

def _build_set_clause(
    fields: dict[str, Any],
    allowed_columns: frozenset[str],
    json_list_columns: set[str],
) -> tuple[str, list[Any]]:
    """Build 'col = ?, ..., updated_at = ?' with every value bound.

    Column names cannot be SQL parameters, so they are validated against
    `allowed_columns` instead. `updated_at` is always appended last so
    every write is timestamp-stamped.
    """
    if not fields:
        raise ValueError("No fields to update")
    unknown = set(fields) - allowed_columns
    if unknown:
        raise ValueError(f"Cannot update unknown/non-editable columns: {sorted(unknown)}")

    set_parts: list[str] = []
    params: list[Any] = []
    for column, value in fields.items():
        if column in json_list_columns and isinstance(value, (list, tuple)):
            value = dumps_json_list(value)
        set_parts.append(f"{column} = ?")
        params.append(value)
    set_parts.append("updated_at = ?")
    params.append(utc_now())
    return ", ".join(set_parts), params


def _guarded_update(
    table: str,
    key_column: str,
    key_value: Any,
    fields: dict[str, Any],
    allowed_columns: frozenset[str],
    json_list_columns: set[str],
    db_path: str | Path,
) -> None:
    """UPDATE ... SET only allow-listed columns, binding every value.

    `table` / `key_column` are module constants only (never user input).
    """
    if not fields:
        return
    set_sql, params = _build_set_clause(fields, allowed_columns, json_list_columns)
    execute(
        f"UPDATE {table} SET {set_sql} WHERE {key_column} = ?",
        params + [key_value],
        db_path=db_path,
    )


# --------------------------------------------------------------------------
# Validation / reset / reseed utilities
# --------------------------------------------------------------------------

def table_exists(table: str, db_path: str | Path = DB_PATH) -> bool:
    """True if `table` exists in the DB file."""
    row = fetch_one(
        "SELECT 1 AS found FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
        db_path=db_path,
    )
    return row is not None


def get_table_counts(db_path: str | Path = DB_PATH) -> dict[str, int]:
    """Row counts for every app table (quick health check / UI footer)."""
    init_db(db_path)  # make sure tables exist before counting
    return {
        table: fetch_one(f"SELECT COUNT(*) AS n FROM {table}", db_path=db_path)["n"]
        for table in ("students", "courses", "registration_runs", "run_steps")
    }


def validate_db(db_path: str | Path = DB_PATH) -> tuple[bool, list[str]]:
    """Run integrity checks and return (is_valid, list_of_problems).

    Checks performed:
      1. SQLite's own PRAGMA integrity_check.
      2. Foreign-key violations (catches orphans even if a writer
         disabled the FK pragma).
      3. Domain rules the agent relies on: JSON columns parse, seat
         counts are non-negative integers, pending_approval is 0/1,
         and every run's pending_approval agrees with its status
         (only AWAITING_CONFIRMATION / paused-at-gate may have 1).
    """
    problems: list[str] = []

    if not Path(db_path).exists():
        return False, [f"Database file not found: {db_path}"]

    init_db(db_path)
    with get_db(db_path) as conn:
        pragma = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        if pragma != "ok":
            problems.append(f"PRAGMA integrity_check: {pragma}")

        orphan_fks = conn.execute("PRAGMA foreign_key_check;").fetchall()
        for orphan in orphan_fks:
            problems.append(f"Foreign-key violation: {tuple(orphan)}")

        for row in conn.execute(
            "SELECT student_id, completed_courses, registered_slots FROM students"
        ):
            for column in ("completed_courses", "registered_slots"):
                try:
                    parsed = json.loads(row[column])
                    if not isinstance(parsed, list):
                        problems.append(f"students.{row['student_id']}.{column} is not a JSON list")
                except (json.JSONDecodeError, TypeError):
                    problems.append(f"students.{row['student_id']}.{column} is invalid JSON")

        for row in conn.execute("SELECT course_code, available_seats FROM courses"):
            if not isinstance(row["available_seats"], int) or row["available_seats"] < 0:
                problems.append(f"courses.{row['course_code']}.available_seats invalid")

        for row in conn.execute(
            "SELECT run_id, run_status, pending_approval FROM registration_runs"
        ):
            if row["pending_approval"] not in (0, 1):
                problems.append(f"registration_runs.{row['run_id']}.pending_approval not 0/1")
            if row["run_status"] != "AWAITING_CONFIRMATION" and row["pending_approval"] == 1:
                # PAUSED is allowed to keep pending_approval=1 when paused at the gate.
                if row["run_status"] != "PAUSED":
                    problems.append(
                        f"registration_runs.{row['run_id']} has pending_approval=1 "
                        f"but status {row['run_status']}"
                    )

    return len(problems) == 0, problems


def reset_db(db_path: str | Path = DB_PATH) -> None:
    """Delete ALL app data -- schema stays intact for immediate reuse."""
    init_db(db_path)
    with get_db(db_path) as conn:
        conn.execute("DELETE FROM run_steps;")
        conn.execute("DELETE FROM registration_runs;")
        conn.execute("DELETE FROM courses;")
        conn.execute("DELETE FROM students;")


def drop_all_tables(db_path: str | Path = DB_PATH) -> None:
    """Drop the four app tables entirely (destructive; reseed after)."""
    with get_db(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = OFF;")
        for table in ("run_steps", "registration_runs", "courses", "students"):
            conn.execute(f"DROP TABLE IF EXISTS {table};")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA user_version = 0;")


def is_empty(db_path: str | Path = DB_PATH) -> bool:
    """True when all app tables are present but hold zero rows.

    seed_db.py uses this to stay idempotent: it only seeds a clean DB.
    """
    if not Path(db_path).exists():
        return True
    init_db(db_path)
    return all(count == 0 for count in get_table_counts(db_path).values())


# --------------------------------------------------------------------------
# CLI: initialise the DB and print a health report
# --------------------------------------------------------------------------

if __name__ == "__main__":
    init_db()
    ok, issues = validate_db()
    counts = get_table_counts()

    with get_db() as _conn:
        version = _conn.execute("PRAGMA user_version").fetchone()[0]

    print(f"Database : {DB_PATH}")
    print(f"Version  : {version}")
    print(f"Tables   : {', '.join(counts)}")
    for table, n in counts.items():
        print(f"  - {table:<18} {n:>3} rows")
    print(f"Integrity: {'OK' if ok else 'FAILED'}")
    for issue in issues:
        print(f"  ! {issue}")
    print("\nNext step: python seed_db.py   (first time / after a reset)")
