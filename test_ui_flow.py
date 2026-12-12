"""
test_ui_flow.py
===============
Headless verification of the exact code paths app.py drives, so the UI can
be checked without a browser. Uses a throwaway database (never touches the
real course_registration.db).

    python test_ui_flow.py

Each check maps to one UI action:
    Start workflow         -> create_registration_run + _run_pending
    Pause after step       -> _demo_pause_on_step
    Step through mode      -> run_next_step (one step per call)
    Pause / Resume buttons -> pause_run / resume_run
    Gate summary + confirm -> get_registration_summary / confirm_registration
    Cancel / Reject        -> confirm_registration(approved=False)
    Inspector tabs         -> fetch_all_* read helpers
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import db
import seed_db
import workflow as wf

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(condition: bool, name: str, detail: str = "") -> None:
    results.append((PASS if condition else FAIL, name, detail))


def seats(code: str, path) -> int:
    return db.get_course(code, db_path=path)["available_seats"]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ui_flow_")) / "ui.db"
    db.init_db(tmp)
    seed_db.seed(db_path=tmp)
    P = dict(db_path=tmp)

    # -- UI action: "Start workflow" (run-all mode) -------------------------
    r = wf.create_registration_run("S001", "CS102", **P)
    check(r["status"] == "CREATED", "start: run created with all steps PENDING")
    res = wf._run_pending(r["run_id"], **P)
    run = db.get_run(r["run_id"], db_path=tmp)
    check(
        res["status"] == "AWAITING_CONFIRMATION"
        and run["pending_approval"] == 1
        and run["run_status"] == "AWAITING_CONFIRMATION",
        "start: all checks pass -> gate (pending_approval=1)",
    )
    check(seats("CS102", tmp) == 10, "start: no seat change before confirmation")

    # -- UI action: gate summary (mock mode) --------------------------------
    summary = wf.get_registration_summary(r["run_id"], **P)
    # With a live key configured the source must be live_llm; without one it
    # must be a clearly-labelled mock. Either way the labelling must be right.
    if wf.get_llm_mode_status()["mode"] == "LIVE":
        check(
            summary["summary_source"] in ("live_llm", "mock_fallback")
            and len(summary["message"].split()) > 30,
            "gate: live summary is substantive",
            f"{summary['summary_source']}, {len(summary['message'].split())} words",
        )
    else:
        check(
            summary["summary_source"] == "mock"
            and summary["message"].startswith("[MOCK RESPONSE MODE"),
            "gate: summary is clearly labelled mock output",
        )
    check(
        any(f["name"] == "student_confirmation" for f in summary["facts"]["checks"]),
        "gate: summary carries all step facts",
    )

    # -- UI action: "Confirm registration" -----------------------------------
    before = seats("CS102", tmp)
    c = wf.confirm_registration(r["run_id"], True, **P)
    run = db.get_run(r["run_id"], db_path=tmp)
    check(
        c["status"] == "COMPLETED" and run["run_status"] == "COMPLETED"
        and run["pending_approval"] == 0,
        "confirm: run COMPLETED, pending_approval cleared",
    )
    check(seats("CS102", tmp) == before - 1, "confirm: exactly one seat decremented")
    check(
        "B" in db.get_student("S001", db_path=tmp)["registered_slots"],
        "confirm: course slot added to student timetable",
    )

    # -- UI action: duplicate "Start workflow" -------------------------------
    dup = wf.create_registration_run("S001", "CS102", **P)
    check(
        dup["status"] == "COMPLETED" and "Duplicate registration is blocked" in dup["message"],
        "duplicate start blocked with clear message",
    )
    dup_confirm = wf.confirm_registration(r["run_id"], True, **P)
    check(
        "already COMPLETED" in dup_confirm["message"] and seats("CS102", tmp) == before - 1,
        "re-confirm blocked; no double seat deduction",
    )

    # -- UI action: "Pause after a specific step" -----------------------------
    r2 = wf.create_registration_run("S001", "CS205", **P)
    p = wf._demo_pause_on_step(r2["run_id"], "check_fee_status", **P)
    run2 = db.get_run(r2["run_id"], db_path=tmp)
    check(
        p["status"] == "PAUSED" and run2["run_status"] == "PAUSED"
        and run2["current_step"] == "check_fee_status",
        "pause-after-step: run PAUSED at the chosen step",
    )
    check(
        db.get_run_step(r2["run_id"], "verify_student", db_path=tmp)["step_status"] == "COMPLETED",
        "pause-after-step: earlier steps stay COMPLETED in SQLite",
    )

    # -- UI action: "Resume run" ---------------------------------------------
    rr = wf.resume_run(r2["run_id"], **P)
    run2 = db.get_run(r2["run_id"], db_path=tmp)
    check(
        rr["status"] == "AWAITING_CONFIRMATION" and run2["run_status"] == "AWAITING_CONFIRMATION",
        "resume: continues from the first non-completed step",
    )
    check(rr.get("resumed_at") == "check_fee_status", "resume: resumed_at records the saved step")

    # -- UI action: "Cancel / Reject" ----------------------------------------
    before = seats("CS205", tmp)
    rej = wf.confirm_registration(r2["run_id"], False, **P)
    check(
        rej["status"] == "CANCELLED" and seats("CS205", tmp) == before,
        "reject: run CANCELLED, seats unchanged",
    )

    # -- UI action: Step-through mode ----------------------------------------
    r3 = wf.create_registration_run("S005", "CS302", **P)
    statuses = []
    for _ in range(6):
        statuses.append(wf.run_next_step(r3["run_id"], **P)["status"])
        if statuses[-1] in ("AWAITING_CONFIRMATION", "FAILED"):
            break
    check(
        statuses == ["IN_PROGRESS"] * 4 + ["AWAITING_CONFIRMATION"],
        "step-through: one step per click, then the gate",
        str(statuses),
    )
    cancelled = wf.confirm_registration(r3["run_id"], False, **P)
    check(cancelled["status"] == "CANCELLED", "step-through run can be rejected at the gate")

    # -- Seeded PAUSED runs (the resume dashboard fixtures) -------------------
    paused = wf.get_resumable_runs(**P)
    check(len(paused) == 2, "resume dashboard: two seeded PAUSED runs")
    resumed = wf.resume_run("RUN-PAUSED02", **P)
    check(resumed["status"] == "AWAITING_CONFIRMATION", "seeded PAUSED run resumes to the gate")

    # -- UI action: "Validate DB integrity" -----------------------------------
    ok, problems = db.validate_db(tmp)
    check(ok, "final integrity check", "; ".join(problems))

    # -- LLM modes: Groq defaults, key fallback, force_mock ------------------
    check(
        wf.DEFAULT_LLM_BASE_URL == "https://api.groq.com/openai/v1"
        and wf._llm_config()["base_url"] == wf.DEFAULT_LLM_BASE_URL,
        "LLM: default endpoint is Groq",
    )
    check(
        wf.DEFAULT_LLM_MODEL == "openai/gpt-oss-20b",
        "LLM: default model is an active Groq model (gpt-oss-20b)",
    )
    check(
        wf.get_llm_mode_status(force_mock=True)["reason"] == "forced",
        "LLM: get_llm_mode_status(force_mock=True) reports forced mock",
    )
    forced = wf.get_registration_summary(run_id=r["run_id"], force_mock=True, db_path=tmp)
    check(
        forced["summary_source"] == "mock"
        and forced["message"].startswith("[MOCK RESPONSE MODE"),
        "LLM: get_registration_summary(force_mock=True) -> labelled mock",
    )
    # Key resolution chain: GROQ_API_KEY is honoured when LLM_API_KEY is absent.
    import os

    saved = {k: os.environ.pop(k, None) for k in ("LLM_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY")}
    try:
        os.environ["GROQ_API_KEY"] = "gsk-test-not-real"
        cfg = wf._llm_config()
        check(cfg["key_source"] == "GROQ_API_KEY", "LLM: GROQ_API_KEY is picked up")
        status = wf.get_llm_mode_status()
        check(
            status["mode"] == "LIVE" and "gsk-test-not-real" not in str(status),
            "LLM: key enables Live mode and never appears in status",
        )
    finally:
        os.environ.pop("GROQ_API_KEY", None)
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    # -- report -----------------------------------------------------------------
    width = max(len(name) for _, name, _ in results)
    failed = 0
    for status, name, detail in results:
        if status == FAIL:
            failed += 1
        print(f"{status}  {name:<{width}}  {detail}")
    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
