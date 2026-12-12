Prompt 1 - Initial Idea & Workflow Rules

"i need to build a course registration agentic workflow in python and streamlit with sqlite. basically when a student tries to register for a course, it should check student exist or not, prereq completed, fees paid, seats available, and no timetable clash one by one. dont deduct seats yet, pause for human confirmation first and only update db after confirm. also support pause and resume from sqlite so progress isnt lost. keep the logic deterministic in python not random llm decisions."


Prompt 2 - Layered Project Structure

"can you split this cleanly into db.py, seed_db.py, workflow.py, and app.py? i want all sql queries only inside db.py, state machine and step checks in workflow.py, and streamlit ui in app.py. also add .env.example and .gitignore so we never push secrets or .venv."


Prompt 3 - SQLite Schema & Constraints

"create the sqlite schema for course_registration.db with tables students, courses, registration_runs, and run_steps. add foreign keys (PRAGMA foreign_keys = ON), check constraints so available_seats can never go below 0, and a unique constraint on (run_id, step_name) so duplicate steps cant get inserted."


Prompt 4 - Sample Data & Paused Runs Fixture

"write seed_db.py with 5 fictional students (S001 to S005), 6 courses (CS101 to CS302, CS205), and test cases covering valid registration, missing prereq, unpaid fees, 0 seats, and timetable conflict. also pre-seed two paused runs (RUN-PAUSED01 and RUN-PAUSED02) and print a small scenario cheat sheet in terminal."


Prompt 5 - Sequential Checks & Stop on Failure

"implement the 5 validation steps in workflow.py in exact order: verify_student, check_prerequisites, check_fee_status, check_available_seats, and detect_timetable_conflict. if any step fails mark that step FAILED and set the run status to FAILED immediately without touching available_seats or registered_slots."


Prompt 6 - Pause, Resume & Duplicate Guard

"when a workflow is paused or restarted, resume it from the first non-completed step without repeating steps that are already COMPLETED. also if a run is already COMPLETED, block re-running or double-deducting seats."


Prompt 7 - Fixing Checkbox Inside st.form() Not Enabling Confirm Button

"bro in app.py when i tick the 'i have reviewed the summary' checkbox inside the confirmation form, streamlit doesnt rerun immediately so the confirm registration button stays disabled or weird. how do i fix that cleanly so checking the box updates the button right away and still submits safely?"


Prompt 8 - Fixing State Reset on Streamlit Reruns

"every time i click a button in streamlit the script reruns and my workflow progress in variables gets wiped or out of sync. make sure registration_runs and run_steps in sqlite is the single source of truth on every rerun, including updated_at timestamps."


Prompt 9 - Fixing Atomic Seat Deduction & Partial Update Risk

"when confirming a registration, updating courses.available_seats and students.registered_slots and marking the run COMPLETED needs to happen together safely. update allocate_registration() in db.py to use a single atomic transaction with WHERE available_seats > 0 so two confirmations can never make seats negative."


Prompt 10 - Groq API + Mock Response Mode

"add llm summary generation for the human confirmation gate using groq's chat completions api with env vars (GROQ_API_KEY / LLM_API_KEY, LLM_BASE_URL, LLM_MODEL). if no api key is set or user toggles 'force mock response mode' in the sidebar, fall back to a clearly labelled mock summary so the app works offline too."


Prompt 11 - Dark UI Polish & SQLite Inspector Tabs

"style the streamlit app with a clean dark theme that isnt pitch-black harsh dark contrast, add kpi cards at top, runtime controls (pause, resume, run next step), and a tab/section to inspect the raw sqlite tables (students, courses, registration_runs, run_steps)."


Prompt 12 - Automated Test Script for All Scenarios

"write a test script test_ui_flow.py that tests valid registration, missing prerequisite, unpaid fees, zero seats, timetable clash, pause/resume without repeating completed steps, duplicate completion guard, and mock vs live summary mode, and prints clear pass/fail results."
