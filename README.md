# 🎓 Course Registration Agentic Workflow — Full Project Explainers

A complete walkthrough of what this project is, how every piece connects, and
exactly what happens — in the database — at every click in the UI.

---

## 1. What this project is

A **course registration system** where a "registration" is not one database
write; it is a **multi-step workflow** that plays out over several steps,
survives restarts, can be paused and resumed, and stops for a **human
decision** before the irreversible action (taking a seat).

Three ideas define the design:

1. **The database is the state machine.** Every step's status is written to
   SQLite (`run_steps`) and every run-level status to `registration_runs`
   *before the next step begins*. Kill the app mid-run, restart it — nothing
   is lost. There are no in-memory variables holding workflow progress.
2. **Checks are deterministic.** Whether you may register is decided by plain
   Python + SQL against the DB — never by an LLM. The LLM only writes the
   human-readable summary at the gate. Same data, same outcome, every time.
3. **One gate, one atomic commit.** All five validation checks can pass, but
   the seat is only taken when a human clicks **Confirm** — and that final
   action (decrement seat + update timetable + close the run) is **one SQLite
   transaction**.

---

## 2. The files

| File | Role |
|---|---|
| `db.py` | The **only** place SQL lives. Schema, connection handling, safe parameterized queries, `updated_at` stamps, atomic allocation, validation/reset utilities. |
| `seed_db.py` | Creates fictional sample data: 5 students, 6 courses, and 2 pre-paused demo runs designed to trigger every scenario. |
| `workflow.py` | The **state machine**: `start_registration`, `pause_run`, `resume_run`, `confirm_registration`, `get_registration_summary`, plus the LLM layer (Groq / Mock). |
| `app.py` | Streamlit UI — a thin layer that calls `workflow.py` and never writes SQL itself. |
| `test_ui_flow.py` | Headless test harness: 26 checks covering every UI action (no browser needed). |
| `.streamlit/config.toml` | Slate-dark theme. |
| `.env` / `.env.example` | LLM keys (Groq) — never committed. |
| `course_registration.db` | The SQLite database (created/seeded automatically). |

Layering: **app.py → workflow.py → db.py → SQLite**. Each layer only talks to
the one below it.

---

## 3. The database (4 tables)

### `students`
| column | meaning |
|---|---|
| `student_id` | PK, e.g. `S001` |
| `student_name` | e.g. Aarav Mehta |
| `fee_status` | `PAID` / `UNPAID` — gates registration |
| `completed_courses` | JSON list, e.g. `["CS101"]` — prerequisite check |
| `registered_slots` | JSON list, e.g. `["A","B"]` — timetable clash check |
| `created_at`, `updated_at` | audit stamps |

### `courses`
| column | meaning |
|---|---|
| `course_code` | PK, e.g. `CS102` |
| `course_name` | e.g. Object-Oriented Programming |
| `prerequisite` | another course code or NULL |
| `available_seats` | INTEGER — can never go below 0 (CHECK constraint) |
| `time_slot` | `A`–`E`; two courses clash if they share a slot |

### `registration_runs` — one row per attempt
| column | meaning |
|---|---|
| `run_id` | PK, e.g. `RUN-553B762F` |
| `student_id`, `course_code` | what this run is trying to do |
| `current_step` | which step is being worked on right now |
| `run_status` | `IN_PROGRESS` / `PAUSED` / `AWAITING_CONFIRMATION` / `COMPLETED` / `FAILED` / `CANCELLED` |
| `pending_approval` | 0 or 1 — **1 means "a human must decide"** |
| `updated_at` | when the run last changed |

### `run_steps` — one row per step per run
| column | meaning |
|---|---|
| `step_id` | autoincrement |
| `run_id` | FK → the run |
| `step_name` | one of the 6 canonical steps |
| `step_status` | `PENDING` / `IN_PROGRESS` / `COMPLETED` / `FAILED` / `PAUSED` |
| `result_message` | human-readable reason ("Fee status is UNPAID", …) |

`UNIQUE(run_id, step_name)` — exactly one row per step per run, updated in
place as the step progresses.

---

## 4. The workflow: 6 steps

```
verify_student → check_prerequisites → check_fee_status
      → check_available_seats → detect_timetable_conflict
      → student_confirmation   ← HUMAN GATE (pending_approval = 1)
```

| # | Step | Check | Fails when |
|---|---|---|---|
| 1 | `verify_student` | student row exists | never (start validates first) |
| 2 | `check_prerequisites` | required course ∈ `completed_courses` | prereq missing |
| 3 | `check_fee_status` | `fee_status == "PAID"` | unpaid fees |
| 4 | `check_available_seats` | `available_seats > 0` | course full |
| 5 | `detect_timetable_conflict` | course `time_slot` ∉ `registered_slots` | clash |
| 6 | `student_confirmation` | **human clicks Confirm** | rejection → CANCELLED |

### The run state machine

```
                     ┌────────────── pause_run() ◄────────────┐
                     ▼                                        │
  start ──► IN_PROGRESS ──(any check fails)──► FAILED          │
                     │                                        │
                     └─(all 5 pass)─► AWAITING_CONFIRMATION ──┤ resume_run()
                                          │        (pending_approval=1)
                                          ├─ Confirm ──► COMPLETED  (seat −1)
                                          └─ Reject  ──► CANCELLED  (seats untouched)
```

Key rule: **`available_seats` never changes during steps 1–5**. Seats are only
touched inside `confirm_registration(approved=True)`, in one transaction.

---

## 5. What happens on each click (the part that confused you)

### "▶️ Start workflow" → run-all mode
1. Inputs validated (student + course exist). Bad IDs → `st.error`, no run created.
2. Duplicate guards: already COMPLETED for this student+course → blocked.
   An unfinished run exists → tell you to resume it instead.
3. `registration_runs` row created (IN_PROGRESS), 6 `run_steps` rows created (PENDING).
4. Steps 1–5 run back-to-back; each writes IN_PROGRESS then COMPLETED/FAILED.
5. **Everything passes** → run goes `AWAITING_CONFIRMATION`,
   `pending_approval = 1`, and the app stops. No seat changed yet.
6. **A check fails** → that step is FAILED, run is `FAILED`, and the app stops.

### "🐢 Step through one step at a time"
Same, but only the run is created. Each click of **⏭️ Run next step** executes
exactly one step and shows you the state after it. After 5 clicks (all checks
COMPLETED), the 6th click moves the run to the gate.

### "⏸️ Pause run"
Marks the current step `PAUSED` and the run `PAUSED` — everything stays in
SQLite. If paused **at the gate**, `pending_approval` stays 1.

### "▶️ Resume run"
Continues from the **first non-COMPLETED step**. Already-COMPLETED steps are
**never re-executed** (proven by unchanged `updated_at` timestamps).

### The Human Confirmation Gate 🧑‍⚖️
Shown only when `run_status = AWAITING_CONFIRMATION` and `pending_approval = 1`.

- You see a **summary** (from Groq if configured, otherwise clearly-labelled
  Mock Response Mode) plus Student/Course fact cards.
- To act you must **tick the acknowledgement checkbox**, which enables:
  - **✅ Confirm registration** → one atomic transaction:
    `available_seats −1` (guarded so it can never go negative),
    course `time_slot` appended to `registered_slots`,
    `student_confirmation` → COMPLETED, `pending_approval` → 0,
    run → `COMPLETED`.
  - **🛑 Cancel / Reject** → run → `CANCELLED`, `pending_approval` → 0,
    **seats untouched**.

> **Bug you hit and why it's fixed:** the checkbox used to sit *inside* the
> `st.form(...)`. Streamlit widgets inside a form do not trigger reruns, so
> `disabled=not acknowledged` never re-evaluated — the Confirm button stayed
> greyed out forever. The checkbox now lives outside the form; ticking it
> reruns the script and properly enables both buttons. Verified in a real
> browser: tíck → click → seat went 10 → 9, run COMPLETED.

---

## 6. LLM / Groq layer (summaries only)

- Key lookup: `LLM_API_KEY` → `GROQ_API_KEY` → `OPENAI_API_KEY` (first non-empty).
- Endpoint: `LLM_BASE_URL`, default `https://api.groq.com/openai/v1`.
- Model: `LLM_MODEL`, default `openai/gpt-oss-20b`
  (`llama-3.3-70b-versatile` was retired by Groq on 16 Aug 2026).
- Calls `/chat/completions` with plain `urllib` + a timeout. No SDK needed.
- **Mock Response Mode** is used when: no key, `force_mock=True` (the sidebar
  toggle), or the API call fails/times out. The output is explicitly labelled
  `[MOCK RESPONSE MODE ...]`.
- The LLM **never** decides pass/fail — only the wording of the summary.

---

## 7. The seeded demo scenarios

| Scenario | Try | Expected |
|---|---|---|
| ✅ Success | `S001 → CS102` | checks pass → gate → confirm → COMPLETED, seat 10→9 |
| ❌ Missing prereq | `S004 → CS301` | FAILED at `check_prerequisites` |
| ❌ Unpaid fees | `S004 → CS102` | FAILED at `check_fee_status` |
| ❌ No seats | `S003 → CS301` | FAILED at `check_available_seats` (0 seats) |
| ❌ Timetable clash | `S005 → CS102` | FAILED at `detect_timetable_conflict` (slot B taken) |
| ⏸️ Paused → resume | `RUN-PAUSED01` / `RUN-PAUSED02` in the run list | PAUSED → **Resume run** → continues at saved step |

Failed runs never change seats — you can verify that in the **Database records**
tab before and after.

---

## 8. How to run and verify

```bash
pip install streamlit python-dotenv      # once
streamlit run app.py                     # opens the UI

python seed_db.py --reset                # restore demo data anytime
python test_ui_flow.py                   # 26 headless checks
python workflow.py                       # CLI scenario walkthrough
```

Suggested demo order (good for screenshots):

1. Start `S001 → CS102` → gate appears → tick → **Confirm** → Database tab
   shows seat 9, run COMPLETED, `registered_slots = ["B"]`.
2. Start `S004 → CS102` (unpaid) → FAILED at fee check, run_steps shows why.
3. Select `RUN-PAUSED02` → **Resume run** → gate → confirm or reject.
4. Inspect `registration_runs` / `run_steps` tabs to show every status lives in SQLite.
