"""
seed_db.py
==========
Seed course_registration.db with fictional demo data for the
Course Registration Agentic Workflow.

Every row below exists to make ONE test scenario easy to reproduce.
Run it standalone:

    python seed_db.py            # seed only if the DB has no data
    python seed_db.py --reset    # wipe rows and reseed (keeps schema)
    python seed_db.py --force    # reseed even if data already exists
    python seed_db.py --status   # print scenario cheat-sheet and exit

Scenario map (see also SCENARIOS at the bottom)
-----------------------------------------------
1. SUCCESS              S001 -> CS102   paid, prereq CS101 done, seats left, no clash
2. MISSING PREREQUISITE S002 -> CS102   about to finish CS101 but has not completed it
3. UNPAID FEES          S004 -> CS102   fees UNPAID, everything else fine
4. NO SEATS             S003 -> CS301   CS301 scheduled with 0 seats (and late enrollment)
5. TIMETABLE CONFLICT   S005 -> CS102   already registered in slot B; CS102 is also slot B
                        (S005 fees/prereq/seats all pass, so the ONLY failing check is the clash)
6. PAUSED / RESUMABLE   seeded runs RUN-PAUSED01 (prereq override pending) and
                        RUN-PAUSED02 (seat-quota approval pending), both resumable
"""

from __future__ import annotations

import argparse
from typing import Any

import db

# --------------------------------------------------------------------------
# Fixture data (100% fictional)
# --------------------------------------------------------------------------
# NOTE ON PREREQUISITE REPRESENTATION:
#   courses.prerequisite = None  -> course has no prerequisite.
#   (We forbid '' so that "no prerequisite" has exactly one representation.)

STUDENTS: list[dict[str, Any]] = [
    {
        # Scenario 1 (and 6): fully eligible student.
        "student_id": "S001",
        "student_name": "Aarav Mehta",
        "fee_status": "PAID",
        "completed_courses": ["CS101"],
        "registered_slots": [],
    },
    {
        # Scenario 2: CS102 needs CS101 COMPLETED -- S002 is mid-way through CS101.
        # Also our timetable-clash student: CS101 occupies slot 'C' (scenario 5).
        "student_id": "S002",
        "student_name": "Priya Nair",
        "fee_status": "PAID",
        "completed_courses": [],
        "registered_slots": ["C"],
    },
    {
        # Scenario 4/5: late enrolment; free slots for CS301 but CS301 has 0 seats.
        "student_id": "S003",
        "student_name": "Rahul Verma",
        "fee_status": "PAID",
        "completed_courses": ["CS101", "CS201"],
        "registered_slots": [],
    },
    {
        # Scenario 3: prime candidate for everything except money.
        "student_id": "S004",
        "student_name": "Sneha Iyer",
        "fee_status": "UNPAID",
        "completed_courses": ["CS101"],
        "registered_slots": [],
    },
    {
        # Scenario 6: bulk-registered student, used by the PAUSED demo run.
        # Also the clean timetable-clash case: occupies slots A and B,
        # so CS102 (slot B) is blocked ONLY by a clash -- fees, prereq
        # and seats all pass.
        "student_id": "S005",
        "student_name": "Karan Singh",
        "fee_status": "PAID",
        "completed_courses": ["CS101", "CS201"],
        "registered_slots": ["A", "B"],
    },
]

COURSES: list[dict[str, Any]] = [
    {
        "course_code": "CS101",
        "course_name": "Introduction to Programming",
        "prerequisite": None,           # entry-level course
        "available_seats": 12,
        "time_slot": "A",
    },
    {
        "course_code": "CS201",
        "course_name": "Data Structures",
        "prerequisite": "CS101",
        "available_seats": 8,
        "time_slot": "C",
    },
    {
        "course_code": "CS102",
        "course_name": "Object-Oriented Programming",
        "prerequisite": "CS101",       # the "happy path" target course
        "available_seats": 10,
        "time_slot": "B",
    },
    {
        "course_code": "CS301",
        "course_name": "Database Systems",
        "prerequisite": "CS201",       # full: tests the seats check
        "available_seats": 0,
        "time_slot": "C",              # same physical slot as CS201
    },
    {
        "course_code": "CS302",
        "course_name": "Computer Networks",
        "prerequisite": "CS201",
        "available_seats": 5,
        "time_slot": "D",
    },
    {
        "course_code": "CS205",
        "course_name": "Web Development",
        "prerequisite": None,          # a second no-prerequisite course
        "available_seats": 15,
        "time_slot": "E",
    },
]

# Pre-seeded PAUSED runs (scenario 6). Each tuple:
# (run_id, student_id, course_code, current_step, steps[])
# step tuple: (step_name, step_status, result_message)
# Every run also gets PENDING rows for all other canonical steps.
PAUSED_RUNS: list[tuple[str, str, str, str, list[tuple[str, str, str]]]] = [
    (
        # Paused because a prerequisite override must be approved by an advisor.
        # RESUME plan: workflow resumes at check_prerequisites (verify_student
        # is already COMPLETED), then continues sequentially once resolved.
        "RUN-PAUSED01",
        "S002",
        "CS102",
        "check_prerequisites",
        [
            ("verify_student", "COMPLETED", "Student S002 (Priya Nair) found; run initialised."),
            (
                "check_prerequisites",
                "PAUSED",
                "CS101 not completed; advisor override requested. "
                "Workflow paused with pending_approval=1 (resumable).",
            ),
        ],
    ),
    (
        # Paused by policy: CS302 has few seats, so the coordinator wants to
        # approve allocation even though S003 passes every automated check.
        "RUN-PAUSED02",
        "S003",
        "CS302",
        "check_available_seats",
        [
            ("verify_student", "COMPLETED", "Student S003 (Rahul Verma) found; run initialised."),
            ("check_prerequisites", "COMPLETED", "Prerequisite CS201 completed."),
            ("check_fee_status", "COMPLETED", "Fee status is PAID."),
            (
                "check_available_seats",
                "PAUSED",
                "Only 5 seats remain in CS302; coordinator approval required "
                "before allocation. Workflow paused with pending_approval=1 (resumable).",
            ),
        ],
    ),
]


# --------------------------------------------------------------------------
# Insert helpers
# --------------------------------------------------------------------------

def _clear_rows(db_path) -> None:
    """Remove all rows in FK-safe order (children first)."""
    db.reset_db(db_path)


def _insert_students(db_path) -> None:
    for student in STUDENTS:
        db.create_student(**student, db_path=db_path)


def _insert_courses(db_path) -> None:
    # Courses are inserted in order so self-referencing prerequisites
    # (CS201 -> CS101, CS302 -> CS201) always point at existing rows.
    for course in COURSES:
        db.create_course(**course, db_path=db_path)


def _insert_paused_runs(db_path) -> None:
    """Recreate the two paused workflows with their step history.

    Uses the SAME canonical step rows workflow.py creates
    (db.CANONICAL_STEP_NAMES), so a seeded PAUSED run can be handed
    straight to workflow.resume_run() -- no step initialisation needed.
    """
    for run_id, student_id, course_code, current_step, steps in PAUSED_RUNS:
        db.create_run(
            student_id, course_code, run_id=run_id, current_step=current_step, db_path=db_path
        )
        db.initialize_run_steps(run_id, db.CANONICAL_STEP_NAMES, db_path=db_path)
        for step_name, step_status, message in steps:
            db.update_run_step(
                run_id,
                step_name,
                {"step_status": step_status, "result_message": message},
                db_path=db_path,
            )
        # Flip the run into its paused, needs-a-human state.
        db.update_run(
            run_id,
            {
                "current_step": current_step,
                "run_status": "PAUSED",
                "pending_approval": 1,
            },
            db_path=db_path,
        )


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

def seed(force: bool = False, reset: bool = False, db_path=db.DB_PATH) -> None:
    """Seed the database.

    * Safe to call on an empty/new database at any time.
    * By default does nothing if data already exists (force=False),
      so it can be wired into app start-up without clobbering state.
    * reset=True wipes rows first; force=True reseeds on top of a
      non-empty DB only after a reset (avoids duplicate-key noise).
    * db_path lets tests / the workflow demo seed a throwaway database.
    """
    db.init_db(db_path)

    if reset:
        _clear_rows(db_path)
        print("Cleared existing rows (schema kept intact).")
    elif not db.is_empty(db_path):
        if not force:
            print("Database already contains data -- nothing to do.")
            print("Use --reset to wipe and reseed, or --status to see the scenarios.")
            return
        # force without reset: wipe rows so INSERTs cannot collide.
        _clear_rows(db_path)
        print("Force reseed: existing rows cleared first.")

    _insert_students(db_path)
    _insert_courses(db_path)
    _insert_paused_runs(db_path)

    ok, problems = db.validate_db(db_path)
    counts = db.get_table_counts(db_path)

    print("Seed complete:")
    for table, n in counts.items():
        print(f"  - {table:<18} {n:>3} rows")
    print(f"Integrity: {'OK' if ok else 'FAILED'}")
    for problem in problems:
        print(f"  ! {problem}")
    if not ok:
        raise SystemExit("Seeding produced an inconsistent database.")


# --------------------------------------------------------------------------
# Scenario cheat-sheet (also printed by --status)
# --------------------------------------------------------------------------

SCENARIOS: list[tuple[str, str, str, str]] = [
    # (scenario, student, course, expected outcome)
    ("1. Successful registration",      "S001", "CS102",
     "PAID, CS101 completed, 10 seats, slot B not registered -> COMPLETED"),
    ("2. Missing prerequisite",         "S002", "CS102",
     "CS101 not completed -> FAILED (or PAUSED awaiting override)"),
    ("3. Unpaid fees",                  "S004", "CS102",
     "fee_status=UNPAID -> FAILED / PAUSED awaiting payment"),
    ("4. No available seats",           "S003", "CS301",
     "CS201 done so prereq OK, but available_seats=0 -> FAILED / WAITLIST"),
    ("5. Timetable conflict",           "S005", "CS102",
     "slot B already registered (CS101 was S002's case); CS102 is slot B "
     "-> CLASH is the only failing check"),
    ("5b. Control (all checks pass)",   "S001", "CS205",
     "no registered slots; CS205 has no prereq and 15 seats -> passes checks"),
    ("6. Paused workflow (resume)",     "S002", "CS102",
     "pre-seeded run RUN-PAUSED01 is PAUSED at check_prerequisites, pending_approval=1"),
    ("6b. Paused workflow (resume)",    "S003", "CS302",
     "pre-seeded run RUN-PAUSED02 is PAUSED at check_available_seats, pending_approval=1"),
]


def print_scenarios() -> None:
    print("\nScenario cheat-sheet (fictional data):")
    header = f"{'Scenario':<32}{'Student':<9}{'Course':<8}Expected outcome"
    print(header)
    print("-" * len(header))
    for name, student, course, expectation in SCENARIOS:
        print(f"{name:<32}{student:<9}{course:<8}{expectation}")


# --------------------------------------------------------------------------
# CLI entry point
# --------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the course registration DB.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--reset", action="store_true",
                       help="delete all rows, then reseed")
    group.add_argument("--force", action="store_true",
                       help="reseed even if data already exists")
    group.add_argument("--status", action="store_true",
                       help="print the scenario cheat-sheet and exit")
    args = parser.parse_args()

    if args.status:
        print_scenarios()
        return

    seed(force=args.force, reset=args.reset)
    print_scenarios()


if __name__ == "__main__":
    main()
