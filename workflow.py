"""
workflow.py
===========
Deterministic, SQLite-persisted multi-step course registration workflow.

Design principles
-----------------
1. THE DATABASE IS THE STATE MACHINE. Every transition is written to
   `registration_runs` and `run_steps` before the next step starts.
   Nothing that matters lives only in memory or prompt text, so a process
   crash, a Streamlit rerun, or a pause/resume cycle loses no progress.
2. DETERMINISTIC CHECKS. All validation is plain Python + SQL -- no LLM
   calls -- so the same data always produces the same outcome. The only
   optional LLM use is prose (the human-readable summary); it falls back
   to a clearly labelled mock summary when not configured.
3. ATOMIC COMMIT. The single irreversible action (decrement seats +
   update the student's timetable + close the run) happens in ONE SQLite
   transaction via db.allocate_registration(), guarded by
   `available_seats > 0` so seats can never go negative.

Canonical step pipeline (one run_steps row per step, updated in place):

    verify_student -> check_prerequisites -> check_fee_status
        -> check_available_seats -> detect_timetable_conflict
        -> student_confirmation (human gate, pending_approval = 1)

Run statuses:

    IN_PROGRESS --checks 1-5--> AWAITING_CONFIRMATION --approve--> COMPLETED
    IN_PROGRESS --check failed--> FAILED              --reject--> CANCELLED
    any active --pause_run()--> PAUSED --resume_run()--> continue
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import db

# --------------------------------------------------------------------------
# LLM configuration (python-dotenv; Groq-first; never hardcode secrets)
# --------------------------------------------------------------------------
# dotenv is imported defensively so the module still works if the package
# is not installed -- the workflow then simply runs in Mock Response Mode.
try:  # pragma: no cover - trivial import shim
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
    _DOTENV_AVAILABLE = True
except ImportError:  # pragma: no cover
    _DOTENV_AVAILABLE = False

# Groq serves an OpenAI-compatible API at this base URL.
DEFAULT_LLM_BASE_URL = "https://api.groq.com/openai/v1"

# NOTE: llama-3.3-70b-versatile was retired by Groq on 16 Aug 2026 for
# free/developer tiers, so we default to a model that is currently active.
# Override with LLM_MODEL in .env (e.g. openai/gpt-oss-120b).
DEFAULT_LLM_MODEL = "openai/gpt-oss-20b"

DEFAULT_HTTP_TIMEOUT_SECONDS = 20.0

# Groq's CDN rejects the default "Python-urllib/x.y" agent with Cloudflare
# error 1010 (HTTP 403). A standard client UA is accepted.
DEFAULT_HTTP_USER_AGENT = "CourseRegistrationWorkflow/1.0 (+streamlit)"

DEFAULT_LLM_SUMMARY_PROMPT = (
    "You are a university registrar assistant preparing a registration "
    "confirmation for a student to review before they approve it.\n\n"
    "Using ONLY the facts provided, write a well-structured summary of about "
    "150-200 words with these clearly separated parts:\n"
    "1. A short opening line stating which student is registering for which course.\n"
    "2. A 'What you are registering for' paragraph: course code and name, time "
    "slot, prerequisite, and seats remaining.\n"
    "3. A 'Eligibility check' paragraph walking through the five checks and "
    "confirming each one passed (student verified, prerequisite met, fees paid, "
    "seats available, no timetable clash), mentioning the actual values.\n"
    "4. A 'What happens when you approve' sentence: one seat is reserved, the "
    "time slot is added to the student's timetable, and the seat count decreases "
    "by one.\n"
    "5. A closing line asking the student to approve or reject.\n\n"
    "Write in clear, friendly, professional language. Use short paragraphs, "
    "not bullet points. Do not invent numbers, courses, or facts that are not "
    "in the data. If a value is missing, omit it rather than guessing."
)

# Provider inference for display only -- never used to gate behaviour.
_PROVIDER_BY_HOST = (
    ("groq.com", "Groq"),
    ("openai.com", "OpenAI"),
    ("azure.com", "Azure OpenAI"),
    ("localhost", "Local endpoint"),
    ("127.0.0.1", "Local endpoint"),
    ("ollama", "Local endpoint"),
)

# Student-facing message for the duplicate-registration guard (shared by
# every entry point so the wording can never drift apart).
ALREADY_COMPLETED_MESSAGE = (
    "This run is already COMPLETED: {student_id} is registered for "
    "{course_code}. Re-completing it is blocked to prevent duplicate "
    "registration and a double seat deduction."
)


# --------------------------------------------------------------------------
# Small result wrapper
# --------------------------------------------------------------------------

def _result(
    ok: bool,
    status: str,
    message: str,
    run_id: Optional[str] = None,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Uniform return payload so callers never have to parse free text.

    `status` mirrors the run_status the run now holds (or the guard that
    blocked the call), e.g. "FAILED", "PAUSED", "AWAITING_CONFIRMATION",
    "COMPLETED", "CANCELLED".
    """
    result: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "message": message,
        "run_id": run_id,
    }
    if extra:
        result.update(extra)
    return result


# --------------------------------------------------------------------------
# LLM / environment helpers
# --------------------------------------------------------------------------

def _llm_config() -> dict[str, Any]:
    """Read LLM settings fresh from the environment on every call.

    Key resolution order (first non-empty wins -- never logged or shown):
        LLM_API_KEY -> GROQ_API_KEY -> OPENAI_API_KEY

    Other variables:
        LLM_BASE_URL       -- OpenAI-compatible endpoint
                              (default: Groq, https://api.groq.com/openai/v1)
        LLM_MODEL          -- model id (default: openai/gpt-oss-20b)
        LLM_TIMEOUT        -- HTTP timeout in seconds (default 20)
        LLM_SUMMARY_PROMPT -- optional system prompt override
    """
    key_var = next(
        (
            name
            for name in ("LLM_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY")
            if (os.getenv(name) or "").strip()
        ),
        None,
    )

    try:
        timeout = float(os.getenv("LLM_TIMEOUT", DEFAULT_HTTP_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        timeout = DEFAULT_HTTP_TIMEOUT_SECONDS

    base_url = (os.getenv("LLM_BASE_URL") or DEFAULT_LLM_BASE_URL).strip().rstrip("/")
    provider = next(
        (label for host, label in _PROVIDER_BY_HOST if host in base_url), "Custom endpoint"
    )

    return {
        "api_key": os.getenv(key_var) if key_var else None,
        "key_source": key_var,                   # variable NAME only, never value
        "base_url": base_url,
        "provider": provider,
        "model": (os.getenv("LLM_MODEL") or DEFAULT_LLM_MODEL).strip(),
        "timeout": timeout,
        "prompt": os.getenv("LLM_SUMMARY_PROMPT") or DEFAULT_LLM_SUMMARY_PROMPT,
    }


def get_llm_mode_status(force_mock: bool = False) -> dict[str, Any]:
    """Report whether Live LLM Mode or Mock Response Mode is active.

    `force_mock=True` reports MOCK regardless of a configured key (used by
    the UI's offline-demo toggle and to validate mock output). Never
    returns the key itself -- only which VARIABLE supplied it.
    """
    cfg = _llm_config()
    has_key = bool(cfg["api_key"])

    if force_mock:
        mode = "MOCK"
        reason = "forced"
        detail = (
            "Mock Response Mode (forced): live LLM calls are disabled for this "
            "request; the summary is generated deterministically from DB facts."
        )
    elif not has_key:
        mode = "MOCK"
        reason = "no_key"
        detail = (
            "Mock Response Mode: no LLM_API_KEY / GROQ_API_KEY / OPENAI_API_KEY "
            "found in the environment or .env. Summaries are generated "
            "deterministically from DB facts and clearly labelled as mock output."
        )
    elif not _DOTENV_AVAILABLE:
        mode = "MOCK"
        reason = "no_dotenv"
        detail = (
            "Mock Response Mode: an API key is set but python-dotenv is not "
            "installed, so .env files cannot be loaded. Run `pip install python-dotenv`."
        )
    else:
        mode = "LIVE"
        reason = "live"
        detail = (
            f"Live LLM Mode: {cfg['provider']} endpoint {cfg['base_url']} with "
            f"model {cfg['model']} (key from {cfg['key_source']}; value never "
            "displayed). If a call fails or times out, the summary falls back "
            "to Mock Response Mode automatically."
        )

    return {
        "mode": mode,                            # "LIVE" | "MOCK"
        "mock": mode == "MOCK",
        "reason": reason,                        # forced | no_key | no_dotenv | live
        "llm_configured": has_key,
        "key_source": cfg["key_source"],
        "base_url": cfg["base_url"],
        "provider": cfg["provider"],
        "model": cfg["model"],
        "timeout": cfg["timeout"],
        "dotenv_available": _DOTENV_AVAILABLE,
        "detail": detail,
    }


def _call_llm(prompt: str, facts: str) -> str:
    """One OpenAI-compatible chat completion against Groq (or any compatible
    endpoint). Raises RuntimeError on ANY failure -- callers catch it and
    fall back to Mock Response Mode.

    Plain `urllib.request` on purpose: no heavy SDK dependency, a hard
    timeout, and the key only ever travels in the Authorization header.
    """
    import json
    import urllib.error
    import urllib.request

    cfg = _llm_config()
    if not cfg["api_key"]:
        raise RuntimeError("No LLM API key configured (LLM_API_KEY/GROQ_API_KEY/OPENAI_API_KEY)")

    payload = json.dumps(
        {
            "model": cfg["model"],
            "temperature": 0.2,
            "max_tokens": 1024,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": facts},
            ],
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{cfg['base_url']}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {cfg['api_key']}",
            # CRITICAL for Groq: its CDN (Cloudflare) returns HTTP 403 with
            # "error code: 1010" when the User-Agent looks like a bot.
            # Python's urllib defaults to "Python-urllib/3.x", which is
            # blocked. A normal client UA passes the browser-integrity check.
            "User-Agent": DEFAULT_HTTP_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=cfg["timeout"]) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Read the error body briefly -- it explains bad models/keys/blocks.
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            body = ""

        # Translate the most common failures into actionable messages.
        # Any 403 from Groq's edge is almost always the Cloudflare bot check.
        if exc.code == 403:
            detail = f" [{body}]" if body else ""
            raise RuntimeError(
                "Groq/CDN blocked the request (HTTP 403, likely Cloudflare error "
                "1010 -- a bot-check on the request headers). Our client sends a "
                "normal browser-style User-Agent now; if this persists, a "
                f"corporate proxy/firewall may be rewriting headers.{detail}"
            ) from exc
        if exc.code == 401:
            raise RuntimeError(
                "Groq rejected the API key (HTTP 401). Check GROQ_API_KEY in .env "
                "is complete and has no quotes/spaces."
            ) from exc
        if exc.code == 429:
            raise RuntimeError(
                "Groq rate limit hit (HTTP 429). Wait a moment or switch model, "
                "then retry."
            ) from exc
        if exc.code == 404 or "model" in body.lower():
            raise RuntimeError(
                f"LLM_MODEL '{cfg['model']}' is not available on {cfg['provider']} "
                f"(HTTP {exc.code}). Fix: set LLM_MODEL in .env to a model your key "
                f"can access -- e.g. openai/gpt-oss-20b or openai/gpt-oss-120b "
                f"(llama-3.3-70b-versatile was retired by Groq in Aug 2026). "
                f"Run `python groq_check.py` to list working models. Detail: {body}"
            ) from exc
        raise RuntimeError(f"{cfg['provider']} returned HTTP {exc.code}: {body}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(
            f"Could not reach {cfg['provider']} endpoint at {cfg['base_url']} ({exc})"
        ) from exc

    try:
        return data["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise RuntimeError("Unexpected response shape from LLM endpoint") from exc


def list_available_models() -> list[str]:
    """Ask the configured provider which models this key can use.

    Uses GET {base_url}/models (OpenAI-compatible). Returns [] on any
    error -- this is a diagnostic helper, never load-bearing.
    """
    import json
    import urllib.error
    import urllib.request

    cfg = _llm_config()
    if not cfg["api_key"]:
        return []
    request = urllib.request.Request(
        f"{cfg['base_url']}/models",
        headers={
            "Authorization": f"Bearer {cfg['api_key']}",
            "Accept": "application/json",
            "User-Agent": DEFAULT_HTTP_USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=cfg["timeout"]) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return sorted(m.get("id", "") for m in payload.get("data", []) if m.get("id"))
    except Exception:
        return []


def _sanitize_llm_text(text: str) -> str:
    """Normalise exotic Unicode the model emits (narrow no-break spaces,
    non-breaking hyphens/quotes) into plain ASCII equivalents.

    Some of these characters break Streamlit's text rendering and copy-paste,
    so the summary can appear empty even though the string is full.
    """
    replacements = {
        "\u202f": " ",   # narrow no-break space
        "\u00a0": " ",   # no-break space
        "\u2009": " ",   # thin space
        "\u2011": "-",   # non-breaking hyphen
        "\u2010": "-",   # hyphen
        "\u2013": "-",   # en dash
        "\u2014": "-",   # em dash
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2022": "*",   # bullet
        "\u00ad": "",    # soft hyphen
    }
    for char, plain in replacements.items():
        text = text.replace(char, plain)
    # collapse 3+ blank lines and strip trailing spaces on each line
    lines = [line.rstrip() for line in text.splitlines()]
    cleaned = "\n".join(lines)
    while "\n\n\n" in cleaned:
        cleaned = cleaned.replace("\n\n\n", "\n\n")
    return cleaned.strip()


def _mock_summary(facts: dict[str, Any]) -> str:
    """Deterministic, clearly-labelled summary built only from DB facts."""
    student = facts["student"]
    course = facts["course"]
    checks = {c["name"]: c["status"] for c in facts["checks"]}

    lines = [
        "[MOCK RESPONSE MODE - generated without an LLM]",
        f"Registration summary for {student['student_name']} ({student['student_id']})",
        f"  Course           : {course['course_code']} - {course['course_name']}",
        f"  Time slot        : {course['time_slot']}",
        f"  Prerequisite     : {course['prerequisite'] or 'none'}",
        f"  Seats remaining  : {course['available_seats']}",
        f"  Fee status       : {student['fee_status']}",
        f"  Completed courses: {', '.join(student['completed_courses']) or 'none'}",
        f"  Registered slots : {', '.join(student['registered_slots']) or 'none'}",
        "Validation results : "
        + "; ".join(f"{name}={status}" for name, status in checks.items()),
        f"Outcome on approval: a seat in {course['course_code']} is allocated and "
        f"the student's timetable gains slot {course['time_slot']}.",
        "Action required    : approve to confirm registration, or reject to cancel.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Internal helpers
# --------------------------------------------------------------------------

def _require_text(value: Any, field: str) -> str:
    """Strip and validate a required string input."""
    text = (value or "").strip() if isinstance(value, str) else ""
    if not text:
        raise ValueError(f"{field} must be a non-empty string.")
    return text


def _require_run(run_id: str, db_path: str | Path = db.DB_PATH) -> dict[str, Any]:
    """Fetch a run or raise a ValueError the caller can turn into a result."""
    run = db.get_run(run_id, db_path=db_path)
    if run is None:
        raise ValueError(f"Run {run_id!r} does not exist.")
    return run


def _completed_message(run: dict[str, Any]) -> str:
    return ALREADY_COMPLETED_MESSAGE.format(
        student_id=run["student_id"], course_code=run["course_code"]
    )


def _check_order(run_id: str, db_path: str | Path = db.DB_PATH) -> list[str]:
    """Canonical step names for a run, in execution order.

    Derived from the run's own run_steps rows (so a run seeded or created
    by anything else still resumes correctly); falls back to the global
    canonical pipeline if the rows are somehow missing.
    """
    names = [step["step_name"] for step in db.fetch_run_steps(run_id, db_path=db_path)]
    return names or list(db.CANONICAL_STEP_NAMES)


def _all_checks_completed(run_id: str, db_path: str | Path = db.DB_PATH) -> bool:
    """True when every step except student_confirmation is COMPLETED."""
    validation = [n for n in _check_order(run_id, db_path) if n != "student_confirmation"]
    statuses = {
        s["step_name"]: s["step_status"]
        for s in db.fetch_run_steps(run_id, db_path=db_path)
    }
    return all(statuses.get(name) == "COMPLETED" for name in validation)


# --------------------------------------------------------------------------
# The five deterministic validation checks
# --------------------------------------------------------------------------
# Each check takes (student, course) already loaded from SQLite and returns
# (passed, message) WITHOUT writing anything. _execute_steps() owns all
# persistence, keeping checks pure and easy to unit test.

def _check_prerequisites(student: dict, course: dict) -> tuple[bool, str]:
    required = course.get("prerequisite")
    completed = student.get("completed_courses", [])
    if not required:
        return True, "No prerequisite requirement for this course."
    if required in completed:
        return True, f"Prerequisite {required} already completed."
    return False, (
        f"Prerequisite {required} for {course['course_code']} is not in "
        f"completed_courses {completed or '[]'}."
    )


def _check_fee_status(student: dict, course: dict) -> tuple[bool, str]:
    if student.get("fee_status") == "PAID":
        return True, "Fee status is PAID."
    return False, f"Fee status is {student.get('fee_status')}; registration requires PAID."


def _check_available_seats(student: dict, course: dict) -> tuple[bool, str]:
    seats = course.get("available_seats", 0)
    if isinstance(seats, int) and seats > 0:
        return True, f"{seats} seat(s) available in {course['course_code']}."
    return False, f"No seats available in {course['course_code']} (available_seats={seats})."


def _check_timetable_conflict(student: dict, course: dict) -> tuple[bool, str]:
    slot = course.get("time_slot")
    taken = student.get("registered_slots", [])
    if slot not in taken:
        return True, f"Time slot {slot} is free (registered slots: {taken or '[]'})."
    return False, (
        f"Timetable conflict: slot {slot} is already registered "
        f"(registered slots: {taken})."
    )


# step name -> (check function, human label)
CHECKS: dict[str, tuple[Callable[[dict, dict], tuple[bool, str]], str]] = {
    "verify_student": (
        lambda s, c: (
            True,
            f"Student {s['student_id']} ({s['student_name']}) found in students table.",
        ),
        "Student verified",
    ),
    "check_prerequisites": (_check_prerequisites, "Prerequisite check"),
    "check_fee_status": (_check_fee_status, "Fee check"),
    "check_available_seats": (_check_available_seats, "Seat check"),
    "detect_timetable_conflict": (_check_timetable_conflict, "Timetable check"),
}


def _requeue_interrupted_steps(
    run_id: str, step_names: list[str], db_path: str | Path = db.DB_PATH
) -> None:
    """Heal an edge state left by a crash mid-step.

    A validation step stuck IN_PROGRESS (the process died while running
    it) is put back to PENDING so the normal loop re-executes it. This
    is crash recovery, distinct from a deliberate pause (which marks the
    step PAUSED and is only cleared by resume_run).
    """
    steps = {s["step_name"]: s for s in db.fetch_run_steps(run_id, db_path=db_path)}
    for name in step_names:
        if name == "student_confirmation":
            continue
        if steps.get(name, {}).get("step_status") == "IN_PROGRESS":
            db.update_run_step(
                run_id,
                name,
                {
                    "step_status": "PENDING",
                    "result_message": "Step re-queued after interruption.",
                },
                db_path=db_path,
            )


# --------------------------------------------------------------------------
# Core sequential executor (shared by start, resume, and gate re-entry)
# --------------------------------------------------------------------------

def _execute_steps(
    run_id: str,
    pause_on_step: Optional[str] = None,
    max_steps: Optional[int] = None,
    db_path: str | Path = db.DB_PATH,
) -> dict[str, Any]:
    """Run every validation step from the FIRST non-COMPLETED step onward.

    Guarantees:
      * COMPLETED steps are never re-executed -- the loop skips them, so
        resume always continues from the first non-completed step.
      * Every step writes IN_PROGRESS then COMPLETED/FAILED to run_steps;
        run-level transitions (current_step / run_status /
        pending_approval / updated_at) are written in the SAME SQLite
        transaction, so run and step state can never disagree.
      * A failing check stops the run immediately with
        run_status='FAILED', pending_approval=0. available_seats is NEVER
        touched here -- seats change only inside confirm_registration().
      * After all five checks pass, student_confirmation is opened, the
        run moves to AWAITING_CONFIRMATION with pending_approval=1, and
        execution stops BEFORE any seat change.

    `pause_on_step` is a demo/testing hook: if that step is reached while
    still PENDING, it is marked PAUSED and the run is paused instead of
    executing it.

    `max_steps` limits how many steps are executed in this call (used by
    run_next_step() / the UI's step-by-step mode). When the budget is
    exhausted and validation steps remain, the run stays IN_PROGRESS with
    everything persisted, and the result status is "IN_PROGRESS".
    """
    run = _require_run(run_id, db_path)
    if run["run_status"] == "COMPLETED":
        return _result(False, "COMPLETED", _completed_message(run), run_id)
    if run["run_status"] in ("FAILED", "CANCELLED", "REJECTED"):
        return _result(
            False,
            run["run_status"],
            f"Run {run_id} is {run['run_status']} and cannot proceed. "
            "Start a new run if needed.",
            run_id,
        )
    if run["run_status"] == "PAUSED" and pause_on_step is None:
        return _result(
            False,
            "PAUSED",
            f"Run {run_id} is PAUSED. Call resume_run('{run_id}') to continue.",
            run_id,
        )

    student = db.get_student(run["student_id"], db_path=db_path)
    course = db.get_course(run["course_code"], db_path=db_path)
    if student is None or course is None:
        db.update_run(run_id, {"run_status": "FAILED", "pending_approval": 0}, db_path=db_path)
        return _result(
            False,
            "FAILED",
            f"Run {run_id} references a missing student/course; run marked FAILED.",
            run_id,
        )

    step_names = _check_order(run_id, db_path)
    _requeue_interrupted_steps(run_id, step_names, db_path)
    steps = {s["step_name"]: s for s in db.fetch_run_steps(run_id, db_path=db_path)}

    # A run that was paused at the confirmation gate re-enters through the
    # gate directly -- no validation step is repeated.
    gate = steps.get("student_confirmation", {})
    if gate.get("step_status") in ("IN_PROGRESS", "PAUSED", "PENDING") and _all_checks_completed(
        run_id, db_path
    ):
        if gate.get("step_status") == "PAUSED":
            if pause_on_step is None:
                db.update_run(
                    run_id,
                    {"run_status": "PAUSED", "pending_approval": 1},
                    db_path=db_path,
                )
                return _result(
                    False,
                    "PAUSED",
                    f"Run {run_id} is PAUSED at the human confirmation gate. "
                    "Call resume_run() or confirm_registration().",
                    run_id,
                )
        else:
            db.update_run_with_step(
                run_id,
                {
                    "current_step": "student_confirmation",
                    "run_status": "AWAITING_CONFIRMATION",
                    "pending_approval": 1,
                },
                "student_confirmation",
                {
                    "step_status": "IN_PROGRESS",
                    "result_message": "All five validation checks COMPLETED; awaiting student decision.",
                },
                db_path=db_path,
            )
            return _result(
                True,
                "AWAITING_CONFIRMATION",
                "All validation checks passed; awaiting human confirmation.",
                run_id,
                {"current_step": "student_confirmation", "pending_approval": 1},
            )

    # ---------------------------------------------------------------
    # Sequential execution loop
    # ---------------------------------------------------------------
    executed_here = 0
    for position, step_name in enumerate(step_names, start=1):
        if step_name == "student_confirmation":
            break  # human gate is handled below, after all checks

        step = steps.get(step_name)
        if step is not None and step["step_status"] == "COMPLETED":
            continue  # never repeat a completed step (resume requirement)

        # Step budget exhausted: stop cleanly, run stays IN_PROGRESS.
        if max_steps is not None and executed_here >= max_steps:
            current = db.get_run(run_id, db_path=db_path)
            return _result(
                True,
                "IN_PROGRESS",
                f"Step budget reached; run {run_id} is IN_PROGRESS at {step_name}. "
                "Call run_next_step()/resume_run() to continue.",
                run_id,
                {"current_step": current["current_step"] if current else step_name},
            )
        executed_here += 1

        # Demo/testing hook: pause instead of executing this step.
        if pause_on_step == step_name and (step is None or step["step_status"] == "PENDING"):
            db.update_run_with_step(
                run_id,
                {"current_step": step_name, "run_status": "PAUSED", "pending_approval": 0},
                step_name,
                {
                    "step_status": "PAUSED",
                    "result_message": f"Manually paused before {step_name}; resumable.",
                },
                db_path=db_path,
            )
            return _result(
                True,
                "PAUSED",
                f"Run {run_id} paused at {step_name}. State saved in SQLite; "
                f"resume_run('{run_id}') continues here.",
                run_id,
                {"paused_at": step_name, "step_position": position},
            )

        # ---- step begins (persisted) ----
        check_fn, _label = CHECKS[step_name]
        db.update_run_with_step(
            run_id,
            {"current_step": step_name, "run_status": "IN_PROGRESS", "pending_approval": 0},
            step_name,
            {"step_status": "IN_PROGRESS", "result_message": "Executing..."},
            db_path=db_path,
        )

        try:
            passed, message = check_fn(student, course)
        except Exception as exc:  # defensive: a broken check is a FAILED step, not a crash
            passed, message = False, f"Check raised an unexpected error: {exc}"

        if not passed:
            # ---- check failed: FAILED + stop. Seats untouched. ----
            db.update_run_with_step(
                run_id,
                {"current_step": step_name, "run_status": "FAILED", "pending_approval": 0},
                step_name,
                {"step_status": "FAILED", "result_message": message},
                db_path=db_path,
            )
            return _result(
                False,
                "FAILED",
                f"[{step_name}] {message}",
                run_id,
                {"failed_step": step_name, "step_position": position},
            )

        # ---- check passed: COMPLETED, loop moves to the next step ----
        db.update_run_with_step(
            run_id,
            {"current_step": step_name, "run_status": "IN_PROGRESS", "pending_approval": 0},
            step_name,
            {"step_status": "COMPLETED", "result_message": message},
            db_path=db_path,
        )

    # ---------------------------------------------------------------
    # All five checks passed -> human confirmation gate (BEFORE any seat
    # change). pending_approval=1 is the signal for the UI/agent to stop
    # and ask the student.
    # ---------------------------------------------------------------
    db.update_run_with_step(
        run_id,
        {
            "current_step": "student_confirmation",
            "run_status": "AWAITING_CONFIRMATION",
            "pending_approval": 1,
        },
        "student_confirmation",
        {
            "step_status": "IN_PROGRESS",
            "result_message": "All five validation checks passed; awaiting student confirmation.",
        },
        db_path=db_path,
    )
    return _result(
        True,
        "AWAITING_CONFIRMATION",
        "All validation checks passed. Awaiting human confirmation "
        "(pending_approval=1); no seats have been modified.",
        run_id,
        {"current_step": "student_confirmation", "pending_approval": 1},
    )


# --------------------------------------------------------------------------
# Public API 1: start_registration
# --------------------------------------------------------------------------

def start_registration(
    student_id: str, course_code: str, db_path: str | Path = db.DB_PATH
) -> dict[str, Any]:
    """Start a new registration run and execute checks 1-5 sequentially.

    Returns a result dict whose `status` is one of:
        FAILED                -- bad input / unknown IDs / a check failed
        AWAITING_CONFIRMATION -- all checks passed, waiting for the student
        COMPLETED / PAUSED    -- when a duplicate guard blocks the start

    Bad input and missing records produce clean failure results; this
    function never raises for unknown IDs.
    """
    try:
        student_id = _require_text(student_id, "student_id")
        course_code = _require_text(course_code, "course_code")
    except ValueError as exc:
        return _result(False, "FAILED", str(exc))

    student = db.get_student(student_id, db_path=db_path)
    if student is None:
        return _result(
            False, "FAILED", f"Student {student_id!r} does not exist in the students table."
        )
    course = db.get_course(course_code, db_path=db_path)
    if course is None:
        return _result(
            False, "FAILED", f"Course {course_code!r} does not exist in the courses table."
        )

    # Duplicate-registration guards (re-checked at confirmation time too).
    completed = db.find_completed_run(student_id, course_code, db_path=db_path)
    if completed is not None:
        return _result(
            False,
            "COMPLETED",
            f"{student_id} already completed registration for {course_code} "
            f"(run {completed['run_id']}). Duplicate registration is blocked.",
            completed["run_id"],
        )
    active = db.find_active_run(student_id, course_code, db_path=db_path)
    if active is not None:
        return _result(
            False,
            active["run_status"],
            f"An unfinished run already exists for {student_id} -> {course_code} "
            f"(run {active['run_id']}, status {active['run_status']}). "
            "Resume or finish it instead of starting a new one.",
            active["run_id"],
        )

    run_id = db.create_run(
        student_id, course_code, current_step="verify_student", db_path=db_path
    )
    db.initialize_run_steps(run_id, db.CANONICAL_STEP_NAMES, db_path=db_path)

    result = _execute_steps(run_id, db_path=db_path)
    result["message"] = (
        f"Run {run_id} created for {student['student_name']} ({student_id}) -> "
        f"{course_code} ({course['course_name']}). " + result["message"]
    )
    return result


def create_registration_run(
    student_id: str, course_code: str, db_path: str | Path = db.DB_PATH
) -> dict[str, Any]:
    """Validate inputs and CREATE the run (steps PENDING) WITHOUT executing.

    This is the first half of start_registration(), split out so the UI
    can offer step-by-step execution: create the run, then drive it one
    step at a time with run_next_step().

    Duplicate guards match start_registration(): a COMPLETED run blocks
    re-registration; an unfinished run is reported so the caller resumes
    it instead of creating a parallel one.
    """
    try:
        student_id = _require_text(student_id, "student_id")
        course_code = _require_text(course_code, "course_code")
    except ValueError as exc:
        return _result(False, "FAILED", str(exc))

    student = db.get_student(student_id, db_path=db_path)
    if student is None:
        return _result(
            False, "FAILED", f"Student {student_id!r} does not exist in the students table."
        )
    course = db.get_course(course_code, db_path=db_path)
    if course is None:
        return _result(
            False, "FAILED", f"Course {course_code!r} does not exist in the courses table."
        )

    completed = db.find_completed_run(student_id, course_code, db_path=db_path)
    if completed is not None:
        return _result(
            False,
            "COMPLETED",
            f"{student_id} already completed registration for {course_code} "
            f"(run {completed['run_id']}). Duplicate registration is blocked.",
            completed["run_id"],
        )
    active = db.find_active_run(student_id, course_code, db_path=db_path)
    if active is not None:
        return _result(
            False,
            active["run_status"],
            f"An unfinished run already exists for {student_id} -> {course_code} "
            f"(run {active['run_id']}, status {active['run_status']}). "
            "Resume or finish it instead of starting a new one.",
            active["run_id"],
        )

    run_id = db.create_run(
        student_id, course_code, current_step="verify_student", db_path=db_path
    )
    db.initialize_run_steps(run_id, db.CANONICAL_STEP_NAMES, db_path=db_path)
    return _result(
        True,
        "CREATED",
        f"Run {run_id} created for {student['student_name']} ({student_id}) -> "
        f"{course_code} ({course['course_name']}); all {len(db.CANONICAL_STEP_NAMES)} "
        "steps are PENDING. Use Step Through Mode to execute them one at a time.",
        run_id,
        {"student": student, "course": course},
    )


# --------------------------------------------------------------------------
# Public API 2: pause_run / resume_run / run_next_step
# --------------------------------------------------------------------------

def run_next_step(run_id: str, db_path: str | Path = db.DB_PATH) -> dict[str, Any]:
    """Execute exactly ONE pending validation step (step-by-step mode).

    * Created-but-unstarted / PAUSED runs are flipped to IN_PROGRESS and
      advanced one step.
    * If the next step is the human gate, the run moves to
      AWAITING_CONFIRMATION instead.
    * COMPLETED runs are blocked with the duplicate-registration message.
    """
    run = db.get_run(run_id, db_path=db_path)
    if run is None:
        return _result(False, "FAILED", f"Run {run_id!r} does not exist.", run_id)
    if run["run_status"] == "COMPLETED":
        return _result(False, "COMPLETED", _completed_message(run), run_id)
    if run["run_status"] in ("FAILED", "CANCELLED", "REJECTED"):
        return _result(
            False,
            run["run_status"],
            f"Run {run_id} is {run['run_status']} and cannot proceed.",
            run_id,
        )

    steps = db.fetch_run_steps(run_id, db_path=db_path)
    resume_at = next((s["step_name"] for s in steps if s["step_status"] != "COMPLETED"), None)

    if run["run_status"] == "PAUSED":
        if resume_at == "student_confirmation" and _all_checks_completed(run_id, db_path):
            return resume_run(run_id, db_path=db_path)  # gate resume, no checks repeated
        paused_step = next((s for s in steps if s["step_name"] == resume_at), None)
        if paused_step is not None and paused_step["step_status"] == "PAUSED":
            db.update_run_with_step(
                run_id,
                {"run_status": "IN_PROGRESS", "current_step": resume_at},
                resume_at,
                {"step_status": "PENDING", "result_message": "Step-by-step run resumed."},
                db_path=db_path,
            )
        else:
            db.update_run(
                run_id, {"run_status": "IN_PROGRESS", "current_step": resume_at}, db_path=db_path
            )

    return _execute_steps(run_id, max_steps=1, db_path=db_path)


def _run_pending(run_id: str, db_path: str | Path = db.DB_PATH) -> dict[str, Any]:
    """Continue a CREATED/PAUSED run to completion of its checks.

    Used by the UI's "Run all checks" action on an already-created run.
    A PAUSED run is resumed (PAUSED -> IN_PROGRESS) before continuing;
    otherwise this is identical to resume_run().
    """
    run = db.get_run(run_id, db_path=db_path)
    if run is None:
        return _result(False, "FAILED", f"Run {run_id!r} does not exist.", run_id)
    if run["run_status"] == "PAUSED":
        return resume_run(run_id, db_path=db_path)
    return _execute_steps(run_id, db_path=db_path)

def pause_run(run_id: str, db_path: str | Path = db.DB_PATH) -> dict[str, Any]:
    """Pause an active run; ALL progress stays persisted in SQLite.

    Works while checks are running or at the confirmation gate
    (pending_approval stays 1 when paused at the gate, so the resume goes
    back to the gate rather than re-running checks).
    """
    run = db.get_run(run_id, db_path=db_path)
    if run is None:
        return _result(False, "FAILED", f"Run {run_id!r} does not exist.", run_id)
    if run["run_status"] == "COMPLETED":
        return _result(False, "COMPLETED", _completed_message(run), run_id)
    if run["run_status"] == "PAUSED":
        return _result(True, "PAUSED", f"Run {run_id} is already PAUSED.", run_id)
    if run["run_status"] not in ("IN_PROGRESS", "AWAITING_CONFIRMATION"):
        return _result(
            False,
            run["run_status"],
            f"Run {run_id} is {run['run_status']} and cannot be paused.",
            run_id,
        )

    # Mark the step currently being worked on as PAUSED (never overwrite
    # COMPLETED / FAILED steps).
    paused_at = run["current_step"]
    for step in db.fetch_run_steps(run_id, db_path=db_path):
        if step["step_name"] == run["current_step"] and step["step_status"] in (
            "IN_PROGRESS",
            "PENDING",
        ):
            paused_at = step["step_name"]
            db.update_run_with_step(
                run_id,
                {"run_status": "PAUSED"},
                step["step_name"],
                {"step_status": "PAUSED", "result_message": f"Run paused at {step['step_name']}."},
                db_path=db_path,
            )
            break
    else:
        db.update_run(run_id, {"run_status": "PAUSED"}, db_path=db_path)

    return _result(
        True,
        "PAUSED",
        f"Run {run_id} paused at step {paused_at}. State is saved in SQLite "
        "(registration_runs + run_steps); resume_run() continues from here.",
        run_id,
        {"paused_at": paused_at},
    )


def resume_run(run_id: str, db_path: str | Path = db.DB_PATH) -> dict[str, Any]:
    """Resume a paused run from its FIRST non-completed step.

    COMPLETED steps are skipped, never re-executed. Already-COMPLETED runs
    cannot be resumed (duplicate-registration guard).
    """
    run = db.get_run(run_id, db_path=db_path)
    if run is None:
        return _result(False, "FAILED", f"Run {run_id!r} does not exist.", run_id)
    if run["run_status"] == "COMPLETED":
        return _result(False, "COMPLETED", _completed_message(run), run_id)
    if run["run_status"] in ("FAILED", "CANCELLED", "REJECTED"):
        return _result(
            False,
            run["run_status"],
            f"Run {run_id} is {run['run_status']}; only PAUSED runs can be resumed.",
            run_id,
        )

    steps = db.fetch_run_steps(run_id, db_path=db_path)
    resume_at = next((s["step_name"] for s in steps if s["step_status"] != "COMPLETED"), None)
    if resume_at is None:
        resume_at = "student_confirmation"  # all checks done -> straight to the gate

    # Paused exactly at the gate: return to the gate without repeating checks.
    if resume_at == "student_confirmation" and _all_checks_completed(run_id, db_path):
        db.update_run_with_step(
            run_id,
            {
                "current_step": "student_confirmation",
                "run_status": "AWAITING_CONFIRMATION",
                "pending_approval": 1,
            },
            "student_confirmation",
            {"step_status": "IN_PROGRESS", "result_message": "Resumed at the human confirmation gate."},
            db_path=db_path,
        )
        return _result(
            True,
            "AWAITING_CONFIRMATION",
            f"Run {run_id} resumed at student_confirmation; all checks were already COMPLETED. "
            "Awaiting human confirmation.",
            run_id,
            {"resumed_at": "student_confirmation"},
        )

    # Normal resume: re-queue the paused step and continue from there.
    paused_step = next((s for s in steps if s["step_name"] == resume_at), None)
    if paused_step is not None and paused_step["step_status"] == "PAUSED":
        db.update_run_with_step(
            run_id,
            {"run_status": "IN_PROGRESS", "current_step": resume_at},
            resume_at,
            {"step_status": "PENDING", "result_message": "Resumed; step re-queued."},
            db_path=db_path,
        )
    else:
        db.update_run(
            run_id, {"run_status": "IN_PROGRESS", "current_step": resume_at}, db_path=db_path
        )

    result = _execute_steps(run_id, db_path=db_path)
    result["message"] = f"Resumed run {run_id} at {resume_at}. " + result["message"]
    result["resumed_at"] = resume_at
    return result


def retry_registration(run_id: str, db_path: str | Path = db.DB_PATH) -> dict[str, Any]:
    """Retry a FAILED run by starting a FRESH run for the same student+course.

    Why a new run instead of un-failing the old one:
      * `run_steps` is an audit trail -- it should keep the record that
        attempt N failed and exactly why.
      * FAILED runs never block new attempts, so this is always safe.
        Only COMPLETED runs are a duplicate.

    Typical use: finance marks the fee PAID / seats are freed / the student
    re-enrols in the prerequisite -> the user clicks Retry -> a new run
    re-executes all five checks against the NEW data.

    Returns the new run's result dict (same shape as start_registration).
    """
    old = db.get_run(run_id, db_path=db_path)
    if old is None:
        return _result(False, "FAILED", f"Run {run_id!r} does not exist.", run_id)
    if old["run_status"] != "FAILED":
        return _result(
            False,
            old["run_status"],
            f"Run {run_id} is {old['run_status']}; only FAILED runs can be retried. "
            "Resume paused runs, or start a new run from the form.",
            run_id,
        )

    result = start_registration(old["student_id"], old["course_code"], db_path=db_path)
    result["message"] = (
        f"Retried as a fresh run (old run {run_id} kept as FAILED for the audit "
        f"trail). " + result["message"]
    )
    result["retried_from"] = run_id
    return result


# --------------------------------------------------------------------------
# Public API 3: summary (LLM or clearly-labelled mock) + confirmation gate
# --------------------------------------------------------------------------

def get_registration_summary(
    run_id: str,
    force_mock: bool = False,
    db_path: str | Path = db.DB_PATH,
) -> dict[str, Any]:
    """Build the human-readable summary shown at the confirmation gate.

    Uses the live LLM (Groq by default) only when an API key is configured
    and `force_mock` is False; otherwise (or on ANY API failure/timeout)
    it automatically falls back to a clearly labelled **Mock Response
    Mode** summary built purely from DB facts.

    `summary_source` in the result is one of:
        "live_llm"      -- real Groq/OpenAI-compatible response
        "mock"          -- deterministic mock (no key, or force_mock=True)
        "mock_fallback" -- live call was attempted but failed; mock used
    """
    run = db.get_run(run_id, db_path=db_path)
    if run is None:
        return _result(False, "FAILED", f"Run {run_id!r} does not exist.", run_id)

    student = db.get_student(run["student_id"], db_path=db_path)
    course = db.get_course(run["course_code"], db_path=db_path)
    if student is None or course is None:
        return _result(False, "FAILED", "Run references a missing student or course.", run_id)

    facts: dict[str, Any] = {
        "run": run,
        "student": student,
        "course": course,
        "checks": [
            {"name": s["step_name"], "status": s["step_status"], "message": s["result_message"]}
            for s in db.fetch_run_steps(run_id, db_path=db_path)
        ],
    }

    llm_status = get_llm_mode_status(force_mock=force_mock)
    mode_status = llm_status
    if llm_status["mode"] == "LIVE":
        check_lines = "\n".join(
            f"  - {c['name']}: {c['status']}"
            + (f" ({c['message']})" if c["message"] else "")
            for c in facts["checks"]
        )
        fact_text = "\n".join(
            [
                "STUDENT",
                f"  ID: {student['student_id']}",
                f"  Name: {student['student_name']}",
                f"  Fee status: {student['fee_status']}",
                f"  Completed courses: {', '.join(student['completed_courses']) or 'none'}",
                f"  Already registered slots: {', '.join(student['registered_slots']) or 'none'}",
                "COURSE",
                f"  Code: {course['course_code']}",
                f"  Name: {course['course_name']}",
                f"  Time slot: {course['time_slot']}",
                f"  Prerequisite: {course['prerequisite'] or 'none'}",
                f"  Seats remaining: {course['available_seats']}",
                "VALIDATION CHECKS (all five must pass before approval)",
                check_lines,
                "RUN",
                f"  Status: {run['run_status']}",
                f"  Pending approval: {run['pending_approval']}",
            ]
        )
        try:
            summary_text = _sanitize_llm_text(_call_llm(_llm_config()["prompt"], fact_text))
            source = "live_llm"
        except Exception as exc:  # network/API problems -> labelled mock fallback
            summary_text = (
                f"[MOCK RESPONSE MODE - live LLM call failed: {exc}]\n\n" + _mock_summary(facts)
            )
            source = "mock_fallback"
            mode_status = {**llm_status, "mode": "MOCK_FALLBACK", "reason": "api_error"}
    else:
        summary_text = _mock_summary(facts)
        source = "mock"

    return _result(
        True,
        run["run_status"],
        summary_text,
        run_id,
        {
            "summary_source": source,
            "llm_status": mode_status,
            "llm_mode": mode_status["mode"],
            "model": mode_status.get("model"),
            "provider": mode_status.get("provider"),
            "facts": facts,
        },
    )


def confirm_registration(
    run_id: str, approved: bool, db_path: str | Path = db.DB_PATH
) -> dict[str, Any]:
    """Human decision at the confirmation gate.

    approved=True -- ONE transaction via db.allocate_registration():
        available_seats -= 1 (guarded, never below 0), the student's
        registered_slots gains the course slot, student_confirmation ->
        COMPLETED, pending_approval = 0, run -> COMPLETED.
    approved=False:
        run -> CANCELLED, pending_approval = 0, seats untouched.

    Guard rails:
      * COMPLETED runs are blocked with a clear duplicate message.
      * A PAUSED run must be resumed first (no finalising out of band).
      * Confirmation requires ALL five checks COMPLETED; if any remain,
        they are executed first -- a run can never skip checks.
    """
    run = db.get_run(run_id, db_path=db_path)
    if run is None:
        return _result(False, "FAILED", f"Run {run_id!r} does not exist.", run_id)
    if run["run_status"] == "COMPLETED":
        return _result(False, "COMPLETED", _completed_message(run), run_id)
    if run["run_status"] in ("FAILED", "CANCELLED", "REJECTED"):
        return _result(
            False,
            run["run_status"],
            f"Run {run_id} is {run['run_status']}; nothing to confirm.",
            run_id,
        )
    if run["run_status"] == "PAUSED":
        return _result(
            False,
            "PAUSED",
            f"Run {run_id} is PAUSED. Resume it first (resume_run) and confirm at the gate.",
            run_id,
        )

    # If checks are not all done yet, finish them deterministically.
    if not _all_checks_completed(run_id, db_path):
        pre = _execute_steps(run_id, db_path=db_path)
        if pre["status"] != "AWAITING_CONFIRMATION":
            return {
                **pre,
                "message": "Cannot confirm: validation is not complete. " + pre["message"],
            }

    student = db.get_student(run["student_id"], db_path=db_path)
    course = db.get_course(run["course_code"], db_path=db_path)
    if student is None or course is None:
        return _result(False, "FAILED", "Run references a missing student or course.", run_id)

    if not approved:
        db.finalize_rejection(
            run_id,
            "student_confirmation",
            "Student rejected the registration at the confirmation gate; no changes were made.",
            run_status="CANCELLED",
            db_path=db_path,
        )
        return _result(
            False,
            "CANCELLED",
            f"Registration cancelled for {student['student_id']} -> {course['course_code']}. "
            f"Seat count unchanged ({course['available_seats']}).",
            run_id,
            {"available_seats": course["available_seats"]},
        )

    try:
        allocation = db.allocate_registration(
            run_id,
            student["student_id"],
            course["course_code"],
            "student_confirmation",
            db_path=db_path,
        )
    except db.AllocationError as exc:
        db.update_run(run_id, {"run_status": "FAILED", "pending_approval": 0}, db_path=db_path)
        return _result(False, "FAILED", str(exc), run_id)

    return _result(
        True,
        "COMPLETED",
        f"Registration COMPLETED for {student['student_id']} -> {course['course_code']}. "
        f"Seat allocated; {allocation['available_seats']} seat(s) remain; "
        f"slot {allocation['time_slot']} added to the student's timetable.",
        run_id,
        {
            "available_seats": allocation["available_seats"],
            "time_slot": allocation["time_slot"],
            "registered_slots": allocation["registered_slots"],
        },
    )


# --------------------------------------------------------------------------
# Read helpers for the UI / dashboards
# --------------------------------------------------------------------------

def get_run_status(run_id: str, db_path: str | Path = db.DB_PATH) -> dict[str, Any]:
    """Run row plus its full step list (everything the UI needs)."""
    run = db.get_run(run_id, db_path=db_path)
    if run is None:
        return _result(False, "FAILED", f"Run {run_id!r} does not exist.", run_id)
    return _result(
        True,
        run["run_status"],
        f"Run {run_id} is {run['run_status']}.",
        run_id,
        {"run": run, "steps": db.fetch_run_steps(run_id, db_path=db_path)},
    )


def get_resumable_runs(db_path: str | Path = db.DB_PATH) -> list[dict[str, Any]]:
    """All PAUSED runs, for the resume dashboard."""
    return db.fetch_runs_by_status("PAUSED", db_path=db_path)


def get_pending_approvals(db_path: str | Path = db.DB_PATH) -> list[dict[str, Any]]:
    """All runs waiting at the human confirmation gate."""
    return db.fetch_runs_by_status("AWAITING_CONFIRMATION", db_path=db_path)


def _demo_pause_on_step(
    run_id: str, step_name: str, db_path: str | Path = db.DB_PATH
) -> dict[str, Any]:
    """DEMO/TESTING ONLY: pause a run just before `step_name`.

    Not part of the production API. It exists so the "pause mid-pipeline
    and resume later" scenario can be shown deterministically without
    racing a background thread; internally it is the same executor with
    its pause hook enabled.
    """
    try:
        step_name = _require_text(step_name, "step_name")
    except ValueError as exc:
        return _result(False, "FAILED", str(exc))
    if step_name not in db.CANONICAL_STEP_NAMES:
        return _result(False, "FAILED", f"Unknown step {step_name!r}.")
    return _execute_steps(run_id, pause_on_step=step_name, db_path=db_path)


# --------------------------------------------------------------------------
# Self-test / demo:  python workflow.py
# --------------------------------------------------------------------------

def _demo() -> None:
    """End-to-end scenario walkthrough on a THROWAWAY database copy.

    The real course_registration.db is never modified by this demo.
    """
    import shutil
    import tempfile

    import seed_db

    db.init_db()
    if db.is_empty():
        seed_db.seed()  # fixtures are idempotent; needed for a fresh checkout

    tmp_dir = Path(tempfile.mkdtemp(prefix="reg_demo_"))
    demo_db = tmp_dir / "demo.db"
    shutil.copyfile(db.DB_PATH, demo_db)
    db.init_db(demo_db)

    def banner(title: str) -> None:
        print(f"\n{'=' * 74}\n{title}\n{'=' * 74}")

    def seats(code: str) -> int:
        return db.get_course(code, db_path=demo_db)["available_seats"]

    print(f"Demo database (copy): {demo_db}")
    llm = get_llm_mode_status()
    print(f"LLM mode: {llm['mode']} - {llm['detail']}")

    # 1. Successful registration ------------------------------------------------
    banner("SCENARIO 1: successful registration (S001 -> CS102)")
    r = start_registration("S001", "CS102", db_path=demo_db)
    print("start   ->", r["status"], "|", r["message"])
    print("summary ->", get_registration_summary(r["run_id"], db_path=demo_db)["message"].splitlines()[0])
    before = seats("CS102")
    c = confirm_registration(r["run_id"], approved=True, db_path=demo_db)
    print("confirm ->", c["status"], f"| seats {before} -> {seats('CS102')}")
    print("again   ->", confirm_registration(r["run_id"], approved=True, db_path=demo_db)["message"])

    # 2-5. Failure scenarios ----------------------------------------------------
    banner("SCENARIOS 2-5: one failing check each (seats never change)")
    for student, course, label in [
        ("S004", "CS301", "missing prerequisite"),  # fails at check_prerequisites (CS201 missing)
        ("S004", "CS102", "unpaid fees"),
        ("S003", "CS301", "no available seats"),
        ("S005", "CS102", "timetable conflict"),
    ]:
        res = start_registration(student, course, db_path=demo_db)
        print(f"{label:<22}{student} -> {course}: {res['status']:<10}{res['message'][-95:]}")

    banner("GUARD: starting a run that already exists is blocked (S002 -> CS102 = RUN-PAUSED01)")
    print("start   ->", start_registration("S002", "CS102", db_path=demo_db)["message"])

    # 6a. Pause at the gate, resume, confirm ------------------------------------
    banner("SCENARIO 6a: pause at the confirmation gate -> resume -> confirm (S001 -> CS205)")
    r6a = start_registration("S001", "CS205", db_path=demo_db)
    print("start   ->", r6a["status"])
    p = pause_run(r6a["run_id"], db_path=demo_db)
    print("pause   ->", p["status"], "|", p["message"])
    rr = resume_run(r6a["run_id"], db_path=demo_db)
    print("resume  ->", rr["status"], "|", rr["message"])
    before = seats("CS205")
    cc = confirm_registration(r6a["run_id"], approved=True, db_path=demo_db)
    print("confirm ->", cc["status"], f"| seats {before} -> {seats('CS205')}")

    # 6b. Rejection at the gate ---------------------------------------------------
    banner("SCENARIO 6b: rejection at the gate (S005 -> CS302), seats unchanged")
    r6b = start_registration("S005", "CS302", db_path=demo_db)
    print("start   ->", r6b["status"])
    before = seats("CS302")
    rej = confirm_registration(r6b["run_id"], approved=False, db_path=demo_db)
    print("reject  ->", rej["status"], f"| seats {before} -> {seats('CS302')}")

    # 6c. Deterministic mid-pipeline pause ---------------------------------------
    banner("SCENARIO 6c: mid-pipeline pause at check_available_seats (S003 -> CS205)")
    run6c = db.create_run("S003", "CS205", db_path=demo_db)
    db.initialize_run_steps(run6c, db.CANONICAL_STEP_NAMES, db_path=demo_db)
    d = _demo_pause_on_step(run6c, "check_available_seats", db_path=demo_db)
    print("pause   ->", d["status"], "| paused_at:", d.get("paused_at"))
    print("steps   ->", [(s["step_name"], s["step_status"]) for s in db.fetch_run_steps(run6c, db_path=demo_db)])
    rr6c = resume_run(run6c, db_path=demo_db)
    print("resume  ->", rr6c["status"], "| resumed_at:", rr6c.get("resumed_at"), "|", rr6c["message"][-80:])
    print("confirm ->", confirm_registration(run6c, approved=True, db_path=demo_db)["status"])

    # Seeded PAUSED runs ----------------------------------------------------------
    banner("SEEDED SCENARIO 6d: resume RUN-PAUSED02 (S003 -> CS302) -> gate -> confirm")
    print("state   ->", db.get_run("RUN-PAUSED02", db_path=demo_db)["run_status"],
          "| pending_approval:", db.get_run("RUN-PAUSED02", db_path=demo_db)["pending_approval"])
    print("resume  ->", resume_run("RUN-PAUSED02", db_path=demo_db)["message"][:110])
    before = seats("CS302")
    print("confirm ->", confirm_registration("RUN-PAUSED02", approved=True, db_path=demo_db)["status"],
          f"| seats {before} -> {seats('CS302')}")

    banner("SEEDED SCENARIO 6e: resume RUN-PAUSED01 (S002 -> CS301); the queued prereq check still fails")
    print("resume  ->", resume_run("RUN-PAUSED01", db_path=demo_db)["message"][-110:])
    print("run     ->", db.get_run("RUN-PAUSED01", db_path=demo_db)["run_status"])

    ok, problems = db.validate_db(demo_db)
    banner(f"Final integrity check: {'OK' if ok else problems}")
    print(f"(throwaway demo DB left at {demo_db}; the real course_registration.db is untouched)")


if __name__ == "__main__":
    _demo()
