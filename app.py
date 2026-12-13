"""
app.py
======
Streamlit UI for the Course Registration Agentic Workflow.

Thin presentation layer over three modules -- all state lives in SQLite:
    db.py        schema + safe data access (the only SQL)
    seed_db.py   fictional fixture data + scenario cheat-sheet
    workflow.py  the deterministic state machine (start/pause/resume/confirm)

Run with:
    streamlit run app.py        (uses .streamlit/config.toml light theme)

LLM modes
---------
* Live LLM Mode       -- an API key is configured; summaries come from Groq's
                         OpenAI-compatible endpoint.
* Mock Response Mode  -- no key, or the sidebar toggle is on; summaries are
                         built deterministically from DB facts.

UI safety rules
---------------
* Confirming a registration is IRREVERSIBLE (it decrements seats), so it
  requires an explicit checkbox inside an st.form.
* Re-seeding is destructive and lives behind a confirm checkbox.
"""

from __future__ import annotations

import html
from typing import Any, Optional

# python-dotenv is optional; workflow.py already loads .env when available.
try:  # pragma: no cover - trivial import shim
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
except ImportError:  # pragma: no cover
    pass

import streamlit as st

import db
import seed_db
import workflow as wf

# --------------------------------------------------------------------------
# Page config & constants
# --------------------------------------------------------------------------

st.set_page_config(
    page_title="Course Registration Workflow",
    page_icon="🎓",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Light dashboard polish on top of .streamlit/config.toml:
# soft gray canvas, white rounded cards, indigo accent, readable pills.
st.markdown(
    """
    <style>
    /* =================================================================
       SLATE-DARK THEME — intermediate grays only, never pure black.
       Deliberately self-sufficient: canvas, sidebar, cards, inputs,
       tables, captions and every text level are colored explicitly, so
       the UI looks right even if the Streamlit theme config is missing.
       ================================================================= */
    :root {
        --bg:         #1E222A;   /* canvas */
        --surface:    #262C36;   /* cards / sidebar */
        --surface-2:  #2E3542;   /* inputs / hover */
        --border:     #3A4250;
        --text:       #D7DFE9;   /* body */
        --text-strong:#EEF2F7;   /* headings */
        --text-muted: #9AA6B5;   /* captions */
        --accent:     #6B7CFF;
        --accent-strong: #8494FF;
    }

    /* ---- global canvas & base text ---- */
    html, body { background: var(--bg) !important; }
    .stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] {
        background: var(--bg) !important;
        color: var(--text);
    }
    .block-container {
        padding-top: 2.2rem !important;
        padding-bottom: 4rem;
        padding-left: 2.6rem;
        padding-right: 2.6rem;
        max-width: 1240px;
    }
    /* consistent vertical rhythm between cards/sections */
    [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"] {
        margin-bottom: 1.15rem;
    }
    /* equal-height columns + aligned controls */
    [data-testid="stHorizontalBlock"] { gap: 1rem; align-items: stretch; }
    [data-testid="stHorizontalBlock"] > div { min-width: 0; }
    /* statistics row: same height cards */
    [data-testid="stHorizontalBlock"] .stat-card { height: 100%; min-height: 150px; }
    /* tidy subheaders inside cards */
    [data-testid="stVerticalBlockBorderWrapper"] h3 { margin-top: 0.1rem; margin-bottom: 0.15rem; }
    [data-testid="stVerticalBlockBorderWrapper"] [data-testid="stCaptionContainer"] { margin-bottom: 0.6rem; }

    /* every text element gets an explicit, readable color */
    h1, h2, h3, h4, h5, h6,
    [data-testid="stMarkdownContainer"] p,
    [data-testid="stMarkdownContainer"] li,
    [data-testid="stMarkdownContainer"] span,
    label, .stMarkdown { color: var(--text) !important; }
    h1 { font-size: 2rem !important; letter-spacing: -0.02em; color: var(--text-strong) !important; }
    h2, h3 { letter-spacing: -0.01em; color: var(--text-strong) !important; }
    [data-testid="stCaptionContainer"], .stCaption,
    [data-testid="stCaptionContainer"] p { color: var(--text-muted) !important; }
    a { color: var(--accent-strong) !important; }
    code {
        background: #12151B !important; color: #C7D2FE !important;
        border-radius: 5px; padding: 0.08rem 0.34rem;
    }

    /* ---- sidebar ---- */
    [data-testid="stSidebar"], [data-testid="stSidebar"] > div {
        background: var(--surface) !important;
        border-right: 1px solid var(--border);
    }
    [data-testid="stSidebar"] * { color: var(--text); }
    [data-testid="stSidebar"] [data-testid="stCaptionContainer"] p { color: var(--text-muted) !important; }
    [data-testid="stSidebar"] hr { border-color: var(--border); }
    [data-testid="stSidebar"] > div:first-child { padding-top: 2.4rem; }

    /* ---- slate cards (st.container(border=True)) ---- */
    div[data-testid="stVerticalBlockBorderWrapper"] {
        background: var(--surface);
        border: 1px solid var(--border) !important;
        border-radius: 16px;
        padding: 1.15rem 1.35rem 1.25rem;
        box-shadow: 0 10px 26px -22px rgba(0,0,0,0.9);
    }
    /* nested cards (e.g. summary) shouldn't add a second heavy padding ring */
    div[data-testid="stVerticalBlockBorderWrapper"] div[data-testid="stVerticalBlockBorderWrapper"] {
        background: var(--surface-2) !important;
        box-shadow: none;
        padding: 1rem 1.2rem;
    }

    /* ---- inputs: selectbox / multiselect / text ---- */
    div[data-baseweb="select"] > div,
    div[data-baseweb="input"] > div,
    .stTextInput input {
        background: var(--surface-2) !important;
        border-color: var(--border) !important;
        color: var(--text) !important;
        border-radius: 10px !important;
    }
    div[data-baseweb="select"] svg { fill: var(--text-muted); }
    div[data-baseweb="popover"] [role="listbox"],
    div[data-baseweb="popover"] li { background: var(--surface-2) !important; color: var(--text) !important; }
    div[data-baseweb="popover"] li:hover { background: #38414F !important; }

    /* radio & checkbox labels + widget labels */
    .stRadio label, .stCheckbox label, [data-testid="stWidgetLabel"] p {
        color: var(--text) !important;
    }

    /* ---- buttons ---- */
    .stButton > button, .stFormSubmitButton > button {
        border-radius: 10px; font-weight: 600;
        background: var(--surface-2); color: var(--text);
        border: 1px solid var(--border);
    }
    .stButton > button:hover, .stFormSubmitButton > button:hover {
        border-color: var(--accent); color: var(--text-strong);
    }
    .stButton > button[kind="primary"], .stFormSubmitButton > button[kind="primary"],
    .stButton > button[kind="primary"] p, .stFormSubmitButton > button[kind="primary"] p {
        background: var(--accent) !important;
        border: 1px solid var(--accent) !important;
        color: #0B0E14 !important;
        box-shadow: 0 8px 18px -12px rgba(107,124,255,0.9);
    }
    .stButton > button[kind="primary"]:hover, .stFormSubmitButton > button[kind="primary"]:hover {
        background: var(--accent-strong) !important;
        border-color: var(--accent-strong) !important;
        color: #0B0E14 !important;
    }
    .stButton > button:disabled, .stFormSubmitButton > button:disabled {
        background: var(--surface-2) !important; color: #7C8794 !important;
        border-color: var(--border) !important; box-shadow: none;
    }

    /* ---- dataframe / tables ---- */
    [data-testid="stDataFrame"] { border-radius: 12px; overflow: hidden; border: 1px solid var(--border); }
    [data-testid="stDataFrame"] [role="columnheader"] { background: var(--surface-2) !important; }
    [data-testid="stDataFrame"] [role="gridcell"] { color: var(--text) !important; }

    /* ---- alerts: readable body text ---- */
    [data-testid="stAlert"] p { color: var(--text) !important; }

    /* ---- tabs ---- */
    .stTabs [data-baseweb="tab-list"] { gap: 0.35rem; }
    .stTabs [data-baseweb="tab"] {
        background: var(--surface-2); border-radius: 10px 10px 0 0;
        color: var(--text-muted); padding: 0.4rem 0.9rem;
    }
    .stTabs [aria-selected="true"] { background: var(--surface); color: var(--text-strong) !important; }
    .stTabs [data-baseweb="tab-highlight"] { background: var(--accent); }
    .stTabs [data-baseweb="tab-border"] { background: var(--border); }

    /* ---- expander ---- */
    [data-testid="stExpander"] { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; }
    [data-testid="stExpander"] summary { color: var(--text-strong) !important; }

    /* ---- status pills ---- */
    .pill {
        display: inline-block;
        padding: 0.14rem 0.62rem;
        border-radius: 999px;
        font-size: 0.74rem;
        font-weight: 700;
        letter-spacing: 0.02em;
        border: 1px solid transparent;
        margin: 0 0.32rem 0.22rem 0;
        vertical-align: middle;
    }
    .pill-live   { background: rgba(74,222,128,0.14);  color: #7EE7A2; border-color: rgba(74,222,128,0.38); }
    .pill-mock   { background: rgba(251,191,36,0.14);  color: #F5C64F; border-color: rgba(251,191,36,0.38); }
    .pill-blue   { background: rgba(107,124,255,0.16); color: #A7B4FF; border-color: rgba(107,124,255,0.40); }
    .pill-purple { background: rgba(183,156,255,0.15); color: #CBB4FF; border-color: rgba(183,156,255,0.38); }
    .pill-grey   { background: rgba(154,166,181,0.12); color: #B6C0CC; border-color: rgba(154,166,181,0.30); }
    .pill-red    { background: rgba(248,113,113,0.14); color: #FCA5A5; border-color: rgba(248,113,113,0.38); }

    /* ---- dashboard stat / hero cards ---- */
    .stat-card {
        background: var(--surface);
        border: 1px solid var(--border);
        border-radius: 16px;
        padding: 1.05rem 1.2rem;
        height: 158px;
        min-height: 158px;
        max-height: 158px;
        overflow: hidden;
        display: flex; flex-direction: column; justify-content: space-between;
        box-sizing: border-box;
    }
    .stat-card .label { font-size: 0.85rem; font-weight: 600; color: var(--text-muted); }
    .stat-card .value { font-size: 2rem; font-weight: 800; color: var(--text-strong); line-height: 1.1; }
    .stat-card .sub   { font-size: 0.76rem; color: var(--text-muted); line-height: 1.25;
                        white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .stat-card .delta { font-size: 0.72rem; font-weight: 700; padding: 0.1rem 0.5rem;
                        border-radius: 999px; display: inline-block; margin-top: 0.35rem; }
    .hero-indigo .sub, .hero-slate .sub { margin-bottom: 0.15rem; }
    .delta-green { background: rgba(74,222,128,0.14); color: #7EE7A2; }
    .delta-amber { background: rgba(251,191,36,0.14); color: #F5C64F; }
    .delta-grey  { background: rgba(154,166,181,0.12); color: #B6C0CC; }

    .hero-indigo {
        background: linear-gradient(135deg, #5A6BFF 0%, #4756E8 70%, #3D4AD1 100%);
        border: none; color: #F4F6FF;
    }
    .hero-indigo .label, .hero-indigo .sub { color: rgba(244,246,255,0.82); }
    .hero-indigo .value { color: #FFFFFF; }
    .hero-indigo .delta { background: rgba(255,255,255,0.18); color: #FFFFFF; }

    .hero-slate {
        background: linear-gradient(135deg, #343B49 0%, #2A303C 100%);
        border: none; color: #E8EDF4;
    }
    .hero-slate .label, .hero-slate .sub { color: rgba(232,237,244,0.78); }
    .hero-slate .value { color: #FFFFFF; }
    .hero-slate .delta { background: rgba(255,255,255,0.16); color: #FFFFFF; }

    .bars { display: flex; align-items: flex-end; gap: 4px; height: 34px; }
    .bars span { width: 7px; border-radius: 3px; display: inline-block; }
    .hero-indigo .bars span { background: rgba(255,255,255,0.55); }
    .hero-slate  .bars span { background: rgba(255,255,255,0.40); }
    .stat-card .bars span { background: #3E4654; }

    /* ---- compact key-value strip (run details) ---- */
    .kv-row { display: flex; gap: 12px; margin: 0.5rem 0 1rem; flex-wrap: wrap; }
    .kv-item {
        flex: 1 1 150px;
        background: var(--surface-2);
        border: 1px solid var(--border);
        border-radius: 12px;
        padding: 0.55rem 0.85rem;
    }
    .kv-label {
        font-size: 0.68rem; font-weight: 700; color: var(--text-muted);
        text-transform: uppercase; letter-spacing: 0.05em;
    }
    .kv-value { font-size: 1rem; font-weight: 700; color: var(--text-strong); margin-top: 2px; }

    /* ---- detail cards (student / course facts) ---- */
    .detail-card {
        background: var(--surface-2);
        border: 1px solid var(--border);
        border-radius: 12px;
        padding: 0.85rem 1rem;
        height: 100%;
    }
    .detail-title { font-weight: 800; font-size: 0.95rem; color: var(--text-strong); margin-bottom: 0.45rem; }
    .detail-row {
        display: flex; justify-content: space-between;
        font-size: 0.85rem; color: var(--text-muted);
        padding: 0.22rem 0; border-bottom: 1px dashed var(--border);
    }
    .detail-row b { color: var(--text-strong); font-weight: 600; }
    .detail-note { font-size: 0.75rem; color: var(--text-muted); margin-top: 0.5rem; }

    /* ---- compact mode badge ---- */
    .mode-line { font-size: 0.86rem; color: var(--text); margin-top: 0.2rem; }
    .mode-line code { color: #C7D2FE !important; }
    .mode-dot { height: 9px; width: 9px; border-radius: 50%; display: inline-block; margin-right: 6px; }

    /* ---- summary block: readable prose, not a cramped terminal ---- */
    .summary-box {
        font-size: 0.95rem;
        white-space: pre-wrap;
        background: var(--surface-2);
        border: 1px solid var(--border);
        border-radius: 14px;
        padding: 1.3rem 1.5rem;
        line-height: 1.75;
        color: var(--text);
        letter-spacing: 0.005em;
        max-width: 100%;
    }
    .summary-label {
        font-size: 0.72rem; font-weight: 700; color: var(--text-muted);
        text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 0.4rem;
    }
    /* equal-height student/course detail cards */
    [data-testid="stHorizontalBlock"] .detail-card { height: 100%; }

    /* ---- remove the useless top header bar & chrome ---- */
    header[data-testid="stHeader"] {
        display: none !important;
        height: 0 !important;
        background: transparent !important;
    }
    [data-testid="stToolbar"], [data-testid="stDecoration"], #MainMenu { display: none !important; }
    [data-testid="stAppDeployButton"] { display: none !important; }
    /* reclaim the space the header used to take */
    .stApp > header + div, [data-testid="stAppViewContainer"] { padding-top: 0; }
    .block-container { padding-top: 2.2rem !important; }

    /* ---- sidebar brand ---- */
    .brand-title { font-size: 1.05rem; font-weight: 800; color: var(--text-strong); letter-spacing: -0.01em; }
    .brand-sub   { font-size: 0.7rem; font-weight: 700; color: var(--text-muted);
                   letter-spacing: 0.24em; text-transform: uppercase; }
    </style>
    """,
    unsafe_allow_html=True,
)


STATUS_ICONS = {
    "IN_PROGRESS": "🔵",
    "PAUSED": "⏸️",
    "AWAITING_CONFIRMATION": "🟡",
    "COMPLETED": "✅",
    "FAILED": "❌",
    "CANCELLED": "⚪",
    "REJECTED": "⚪",
    "CREATED": "⚪",
    "PENDING": "⚪",
}
STATUS_PILL_CLASS = {
    "IN_PROGRESS": "pill-blue",
    "PAUSED": "pill-grey",
    "AWAITING_CONFIRMATION": "pill-purple",
    "COMPLETED": "pill-live",
    "FAILED": "pill-red",
    "CANCELLED": "pill-grey",
    "REJECTED": "pill-grey",
}
STEP_ICONS = {
    "PENDING": "⚪",
    "IN_PROGRESS": "🔄",
    "COMPLETED": "✅",
    "FAILED": "❌",
    "PAUSED": "⏸️",
}
# Plain-language remedy for each failing check, shown with a Retry button.
FAILURE_HINTS = {
    "check_prerequisites": (
        "The prerequisite course has not been completed. Enrol the student "
        "in the prerequisite first (or have an advisor update "
        "`completed_courses`), then retry."
    ),
    "check_fee_status": (
        "Fees are UNPAID. Once finance confirms payment and "
        "`students.fee_status` becomes PAID, retry — no other data changes."
    ),
    "check_available_seats": (
        "The course is full (0 seats). Wait for a seat to free up, pick "
        "another slot/course, or raise the quota, then retry."
    ),
    "detect_timetable_conflict": (
        "The student already has a course in this time slot. Choose a course "
        "in a free slot, or drop the clashing course first."
    ),
    "verify_student": (
        "The student record could not be verified. Fix the student data, then "
        "retry."
    ),
}

STEP_LABELS = {
    "verify_student": "1 · Verify student",
    "check_prerequisites": "2 · Check prerequisites",
    "check_fee_status": "3 · Check fee status",
    "check_available_seats": "4 · Check available seats",
    "detect_timetable_conflict": "5 · Detect timetable conflict",
    "student_confirmation": "6 · Student confirmation",
}


def icon(status: Optional[str]) -> str:
    """Return the small glyph that represents a run or step status.

    Unknown or empty statuses fall back to a neutral bullet so the table
    never shows a blank cell.
    """
    return STATUS_ICONS.get(status or "", "•")


def pill(status: Optional[str], label: Optional[str] = None) -> str:
    """Render an HTML status pill for run/step statuses."""
    cls = STATUS_PILL_CLASS.get(status or "", "pill-grey")
    text = label or (status or "—")
    return f'<span class="pill {cls}">{icon(status)} {text}</span>'


def stash_feedback(result: dict[str, Any]) -> None:
    """Turn a workflow result dict into a pending UI message."""
    status = result.get("status", "")
    message = result.get("message", "")
    if status == "COMPLETED":
        st.session_state["flash"] = ("success", f"✅ {message}")
    elif status == "CANCELLED":
        st.session_state["flash"] = ("warning", f"⚪ {message}")
    elif status == "FAILED":
        st.session_state["flash"] = ("error", f"❌ {message}")
    elif status == "PAUSED":
        st.session_state["flash"] = ("warning", f"⏸️ {message}")
    elif status in ("AWAITING_CONFIRMATION", "IN_PROGRESS"):
        st.session_state["flash"] = ("info", f"ℹ️ {message}")
    else:
        st.session_state["flash"] = ("info", message)
    if result.get("run_id"):
        st.session_state["selected_run"] = result["run_id"]


def render_flash() -> None:
    """Show (once) any pending message left by the previous interaction."""
    pending = st.session_state.pop("flash", None)
    if pending:
        kind, message = pending
        getattr(st, kind)(message)


# --------------------------------------------------------------------------
# Session state: the Mock Mode toggle lives here
# --------------------------------------------------------------------------

def mock_mode_active() -> bool:
    """True when the user has forced Mock Response Mode from the sidebar."""
    return bool(st.session_state.get("force_mock_mode", False))


# --------------------------------------------------------------------------
# Data access shims (cached reads, no cached writes)
# --------------------------------------------------------------------------

@st.cache_data(ttl=3, show_spinner=False)
def cached_students() -> list[dict[str, Any]]:
    """Return every student row, read fresh from SQLite on each call.

    Kept as a thin wrapper so the UI has one stable entry point per table.
    """
    return db.fetch_all_students()


@st.cache_data(ttl=3, show_spinner=False)
def cached_courses() -> list[dict[str, Any]]:
    """Return every course row, including live available_seats values."""
    return db.fetch_all_courses()


@st.cache_data(ttl=3, show_spinner=False)
def cached_runs() -> list[dict[str, Any]]:
    """Return every registration run, newest first, for the inspector list."""
    return db.fetch_all_runs()


@st.cache_data(ttl=3, show_spinner=False)
def cached_run(run_id: str) -> Optional[dict[str, Any]]:
    """Return one run by id, or None when the id no longer exists."""
    return db.get_run(run_id)


@st.cache_data(ttl=3, show_spinner=False)
def cached_steps(run_id: str) -> list[dict[str, Any]]:
    """Return the persisted step ledger for a run, in workflow order."""
    return db.fetch_run_steps(run_id)


def refresh_all() -> None:
    """Drop cached reads after a mutation (workflow call, reseed, reset)."""
    st.cache_data.clear()


def db_ready() -> bool:
    """Make sure the database exists; offer a one-click seed if empty."""
    try:
        db.init_db()
    except Exception as exc:  # corrupt file, permissions, etc.
        st.error(f"Could not open `{db.DB_PATH}`: {exc}")
        return False
    if db.is_empty():
        st.warning("The database is empty. Seed the sample data to begin.")
        if st.button("🌱 Seed sample data now", type="primary"):
            seed_db.seed()
            refresh_all()
            st.rerun()
        return False
    return True


# --------------------------------------------------------------------------
# Stat / hero card helpers
# --------------------------------------------------------------------------

def _bars(heights: list[int]) -> str:
    """Render the tiny inline bar-chart markup used by the KPI cards.

    Every height is supplied by the caller, so the markup carries no logic
    and no styling decisions of its own.
    """
    return '<div class="bars">' + "".join(
        f'<span style="height:{h}px"></span>' for h in heights
    ) + "</div>"


def stat_card(
    label: str,
    value: Any,
    sub: str = "",
    variant: str = "",          # "" | "hero-indigo" | "hero-slate"
    delta: str = "",
    delta_class: str = "delta-grey",
    bars: Optional[list[int]] = None,
) -> str:
    """One dashboard card as HTML (white by default, or a colored hero)."""
    delta_html = f'<span class="delta {delta_class}">{delta}</span>' if delta else ""
    bars_html = _bars(bars) if bars else ""
    return f"""
    <div class="stat-card {variant}">
        <div>
            <div class="label">{label}</div>
            <div class="value">{value}</div>
        </div>
        <div style="display:flex; align-items:flex-end; justify-content:space-between;">
            <div>
                {f'<div class="sub">{sub}</div>' if sub else ""}
                {delta_html}
            </div>
            {bars_html}
        </div>
    </div>
    """


# --------------------------------------------------------------------------
# 1. Sidebar & header
# --------------------------------------------------------------------------

def render_sidebar(llm: dict[str, Any]) -> None:
    """Brand, mode toggle, and testing tools."""
    with st.sidebar:
        st.markdown(
            '<div class="brand-title">🎓 Course Registration</div>'
            '<div class="brand-sub">Agentic Workflow</div>',
            unsafe_allow_html=True,
        )
        st.write("")

        st.markdown("##### LLM mode")
        if llm["llm_configured"]:
            st.toggle(
                "Force Mock Response Mode",
                key="force_mock_mode",
                help="Offline demo switch: summaries are generated from DB facts "
                "and the live endpoint is never called.",
            )
        else:
            st.checkbox(
                "Force Mock Response Mode",
                value=True,
                disabled=True,
                help="No API key configured, so Mock Response Mode is already active.",
            )

        if llm["mock"]:
            st.markdown(pill("PAUSED", "Mock Response Mode"), unsafe_allow_html=True)
            st.caption("Summaries generated locally from database facts.")
        else:
            st.markdown(
                f'{pill("COMPLETED", "Live LLM Mode")} '
                f'<span class="pill pill-grey">{llm["provider"]}</span>',
                unsafe_allow_html=True,
            )
            st.caption(f"Model `{llm['model']}`")

        st.divider()
        st.markdown("##### Testing tools")
        st.caption(
            "Re-seeding wipes **all** rows and recreates the fictional fixtures "
            "and the two demo PAUSED runs."
        )
        confirm = st.checkbox(
            "I understand this deletes all current data", key="reseed_confirm"
        )
        if st.button("🌱 Re-seed sample data", disabled=not confirm, width="stretch"):
            seed_db.seed(reset=True)
            refresh_all()
            st.session_state.pop("selected_run", None)
            st.session_state["flash"] = ("success", "🌱 Database re-seeded with sample data.")
            st.rerun()
        if st.button("🗑️ Wipe DB (empty)", disabled=not confirm, width="stretch"):
            db.reset_db()
            refresh_all()
            st.session_state.pop("selected_run", None)
            st.session_state["flash"] = ("warning", "🗑️ All rows deleted; schema kept.")
            st.rerun()
        if st.button("✅ Validate DB integrity", width="stretch"):
            ok, problems = db.validate_db()
            if ok:
                st.session_state["flash"] = ("success", "✅ Database integrity check passed.")
            else:
                st.session_state["flash"] = ("error", "❌ " + "; ".join(problems))
            st.rerun()

        st.divider()
        counts = db.get_table_counts()
        st.caption(
            f"{counts['students']} students · {counts['courses']} courses · "
            f"{counts['registration_runs']} runs · {counts['run_steps']} steps  \n"
            "SQLite is the single source of truth."
        )


def render_header(llm: dict[str, Any]) -> None:
    """Draw the page title row together with the current LLM-mode badge.

    The badge reads from ``llm`` only, so it can never display a key or a
    raw endpoint URL.
    """
    col_title, col_mode = st.columns([2.6, 1.4])
    with col_title:
        st.title("Overview")
        st.caption("Deterministic, SQLite-persisted course registration pipeline.")
    with col_mode:
        st.write("")
        if llm["mock"]:
            label = "Mock Response Mode"
            if llm["reason"] == "forced":
                label += " · forced"
            st.markdown(
                f'<div class="mode-line" style="text-align:right;">'
                f'<span class="mode-dot" style="background:#D29922;"></span>'
                f'<strong>{label}</strong></div>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                f'<div class="mode-line" style="text-align:right;">'
                f'<span class="mode-dot" style="background:#2DA44E;"></span>'
                f'<strong>Live LLM Mode</strong> · {llm["provider"]} · '
                f'<code>{llm["model"]}</code></div>',
                unsafe_allow_html=True,
            )


# --------------------------------------------------------------------------
# 2. Dashboard stats
# --------------------------------------------------------------------------

def render_dashboard_stats(runs: list[dict[str, Any]], counts: dict[str, int]) -> None:
    """Hero + stat cards mirroring the reference dashboard layout."""
    completed = sum(r["run_status"] == "COMPLETED" for r in runs)
    awaiting = sum(r["run_status"] == "AWAITING_CONFIRMATION" for r in runs)
    paused = sum(r["run_status"] == "PAUSED" for r in runs)
    active = sum(r["run_status"] == "IN_PROGRESS" for r in runs)
    total = len(runs)

    completed_pct = f"{completed} of {total} completed" if total else "no runs yet"

    col1, col2, col3, col4 = st.columns(4, gap="medium")
    with col1:
        st.markdown(
            stat_card(
                "Total registration runs",
                total,
                sub="across all students",
                variant="hero-indigo",
                delta=completed_pct,
                bars=[10, 18, 13, 24, 16, 28, 20, 30, 22],
            ),
            unsafe_allow_html=True,
        )
    with col2:
        st.markdown(
            stat_card(
                "Completed",
                completed,
                sub="seats allocated",
                delta="✅ registered",
                delta_class="delta-green",
                bars=[6, 10, 8, 14, 12, 18, 16, 22, 20],
            ),
            unsafe_allow_html=True,
        )
    with col3:
        st.markdown(
            stat_card(
                "Awaiting confirmation",
                awaiting,
                sub="human decision needed",
                delta="🟡 at the gate",
                delta_class="delta-amber",
                bars=[4, 8, 6, 12, 9, 14, 11, 16, 13],
            ),
            unsafe_allow_html=True,
        )
    with col4:
        st.markdown(
            stat_card(
                "Paused · in progress",
                f"{paused} · {active}",
                sub="resumable from SQLite",
                variant="hero-slate",
                delta="⏸️ saved state",
                bars=[14, 9, 18, 12, 22, 15, 26, 18, 30],
            ),
            unsafe_allow_html=True,
        )

    st.caption(
        f"👩‍🎓 {counts.get('students', 0)} students · 📚 {counts.get('courses', 0)} courses · "
        f"🧾 {counts.get('run_steps', 0)} persisted step rows"
    )


# --------------------------------------------------------------------------
# 3. Start a new run
# --------------------------------------------------------------------------

def render_start_section() -> None:
    """Draw the start-a-run form and hand the selection to the workflow.

    Creating a run never touches seats; it only records the run and its
    first step, so a failure here is always safe to repeat.
    """
    with st.container(border=True):
        st.subheader("Start a new registration run")

        students = cached_students()
        courses = cached_courses()
        if not students or not courses:
            st.info("No students/courses available — seed the sample data first.")
            return

        student_map = {s["student_id"]: s for s in students}
        course_map = {c["course_code"]: c for c in courses}

        col_s, col_c = st.columns(2, gap="large")
        with col_s:
            student_id = st.selectbox(
                "Student",
                options=list(student_map),
                format_func=lambda sid: (
                    f"{sid} — {student_map[sid]['student_name']} "
                    f"({student_map[sid]['fee_status']})"
                ),
            )
            s = student_map[student_id]
            fee_pill = pill("COMPLETED", "PAID") if s["fee_status"] == "PAID" else pill("FAILED", "UNPAID")
            st.markdown(
                fee_pill
                + f'<span class="pill pill-grey">completed: {", ".join(s["completed_courses"]) or "—"}</span>'
                + f'<span class="pill pill-grey">slots: {", ".join(s["registered_slots"]) or "—"}</span>',
                unsafe_allow_html=True,
            )
        with col_c:
            course_code = st.selectbox(
                "Course",
                options=list(course_map),
                format_func=lambda cc: (
                    f"{cc} — {course_map[cc]['course_name']} "
                    f"[slot {course_map[cc]['time_slot']}, "
                    f"{course_map[cc]['available_seats']} seats]"
                ),
            )
            c = course_map[course_code]
            seats_class = "pill-live" if c["available_seats"] > 0 else "pill-red"
            st.markdown(
                f'<span class="pill {seats_class}">seats: {c["available_seats"]}</span>'
                f'<span class="pill pill-grey">slot: {c["time_slot"]}</span>'
                f'<span class="pill pill-grey">prereq: {c["prerequisite"] or "none"}</span>',
                unsafe_allow_html=True,
            )

        mode = st.radio(
            "Execution mode",
            ["⚡ Run all checks (optional pause)", "🐢 Step through one step at a time"],
            horizontal=True,
        )

        pause_after: Optional[str] = None
        if mode.startswith("⚡"):
            pause_enabled = st.checkbox("Pause after a specific step (for pause/resume testing)")
            if pause_enabled:
                pause_choices = ["After run creation (before verify_student)"] + [
                    f"Before {STEP_LABELS[n]}" for n in db.CANONICAL_STEP_NAMES[1:]
                ]
                pause_label = st.selectbox("Pause point", pause_choices)
                pause_after = db.CANONICAL_STEP_NAMES[pause_choices.index(pause_label)]

        if st.button("▶️ Start workflow", type="primary", width="stretch"):
            if mode.startswith("⚡"):
                created = wf.create_registration_run(student_id, course_code)
                refresh_all()
                if created["status"] != "CREATED":
                    stash_feedback(created)
                    st.rerun()
                run_id = created["run_id"]
                result = (
                    wf._demo_pause_on_step(run_id, pause_after)
                    if pause_after
                    else wf._run_pending(run_id)
                )
            else:
                result = wf.create_registration_run(student_id, course_code)
                st.session_state["step_through_run"] = result.get("run_id")
            stash_feedback(result)
            refresh_all()
            st.rerun()


# --------------------------------------------------------------------------
# 4. Runs explorer + pause / resume / step controls
# --------------------------------------------------------------------------

def get_selected_run_id(runs: list[dict[str, Any]]) -> Optional[str]:
    """Resolve the currently selected run, defaulting to the newest."""
    ids = [r["run_id"] for r in runs]
    selected = st.session_state.get("selected_run")
    if selected not in ids:
        selected = ids[0] if ids else None
    return selected


def render_step_table(run_id: str) -> None:
    """Render the six-row step ledger exactly as SQLite stores it.

    The table is read-only: it mirrors persisted state rather than any
    in-memory progress, so a browser refresh cannot desynchronise it.
    """
    steps = cached_steps(run_id)
    rows = [
        {
            "Step": STEP_LABELS.get(s["step_name"], s["step_name"]),
            "Status": f"{STEP_ICONS.get(s['step_status'], '•')} {s['step_status']}",
            "Result": s["result_message"] or "—",
            "Updated": s["updated_at"],
        }
        for s in steps
    ]
    st.dataframe(rows, width="stretch", hide_index=True)


def realtime_controls(run_id: str, run: dict[str, Any]) -> None:
    """Pause / Resume / Step buttons with dead-end guard rails."""
    status = run["run_status"]
    at_gate = status == "AWAITING_CONFIRMATION" and run["pending_approval"] == 1

    st.markdown("**Runtime controls**")
    col_p, col_r, col_next = st.columns(3)

    if col_p.button(
        "⏸️ Pause run",
        disabled=status != "IN_PROGRESS",
        help="Only IN_PROGRESS runs can pause. Progress stays in SQLite.",
        width="stretch",
    ):
        stash_feedback(wf.pause_run(run_id))
        refresh_all()
        st.rerun()

    if col_r.button(
        "▶️ Resume run",
        disabled=status != "PAUSED",
        help="Continues from the first non-completed step.",
        width="stretch",
    ):
        stash_feedback(wf.resume_run(run_id))
        refresh_all()
        st.rerun()

    if col_next.button(
        "⏭️ Run next step",
        disabled=status not in ("IN_PROGRESS", "PAUSED"),
        help="Execute exactly one pending step (step-through mode).",
        width="stretch",
    ):
        stash_feedback(wf.run_next_step(run_id))
        refresh_all()
        st.rerun()

    if at_gate:
        st.info("🟡 Ready for student decision — use the confirmation gate section below.")


def render_run_inspector() -> Optional[str]:
    """Draw the run list, the step viewer and the pause/resume controls.

    Returns the currently selected run id so later sections can render the
    same run without re-reading the widget state.
    """
    with st.container(border=True):
        st.subheader("Registration runs")
        st.caption("Inspect any run, pause/resume it, or advance one step at a time.")

        runs = cached_runs()
        if not runs:
            st.info("No runs yet — start one above.")
            return None

        labels = {r["run_id"]: r for r in runs}
        default = get_selected_run_id(runs)
        selected = st.selectbox(
            "Select run",
            options=[r["run_id"] for r in runs],
            index=[r["run_id"] for r in runs].index(default) if default else 0,
            format_func=lambda rid: (
                f"{rid} · {labels[rid]['student_id']} → {labels[rid]['course_code']} "
                f"· {labels[rid]['run_status']}"
            ),
        )
        st.session_state["selected_run"] = selected

        run = cached_run(selected)
        if run is None:
            st.error(f"Run {selected!r} vanished from the database.")
            return None

        updated_display = run["updated_at"].replace("T", " ").replace("Z", " UTC")
        st.markdown(
            f"""
            <div class="kv-row">
                <div class="kv-item"><div class="kv-label">Current step</div>
                    <div class="kv-value">{html.escape(run["current_step"])}</div></div>
                <div class="kv-item"><div class="kv-label">Run status</div>
                    <div class="kv-value">{pill(run["run_status"])}</div></div>
                <div class="kv-item"><div class="kv-label">Pending approval</div>
                    <div class="kv-value">{"1 — yes" if run["pending_approval"] else "0 — no"}</div></div>
                <div class="kv-item"><div class="kv-label">Last updated</div>
                    <div class="kv-value">{updated_display}</div></div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        st.markdown(
            f"**Run** `{run['run_id']}` {pill(run['run_status'])} · student "
            f"`{run['student_id']}` · course `{run['course_code']}` · created "
            f"`{run['created_at']}`",
            unsafe_allow_html=True,
        )
        st.markdown("**Step ledger (live from `run_steps`)**")
        render_step_table(selected)

        realtime_controls(selected, run)

        if run["run_status"] == "COMPLETED":
            st.success(
                f"✅ Run **{selected}** is COMPLETED — {run['student_id']} is registered for "
                f"{run['course_code']}. Starting it again is blocked by the duplicate-"
                "registration guard (prevents seat double-deduction)."
            )
        elif run["run_status"] == "FAILED":
            failed_step = run["current_step"]
            reason = next(
                (
                    s["result_message"]
                    for s in cached_steps(selected)
                    if s["step_name"] == failed_step
                ),
                "",
            )
            st.error(
                f"❌ Run **{selected}** FAILED at `{failed_step}`. "
                "No seats were changed — nothing was registered."
            )
            if reason:
                st.markdown(f"**Why:** {reason}")
            st.info("**What to do:** " + FAILURE_HINTS.get(failed_step, "Fix the cause, then retry."))
        elif run["run_status"] in ("CANCELLED", "REJECTED"):
            st.warning(f"⚪ Run **{selected}** was cancelled at the confirmation gate.")
        elif run["run_status"] == "PAUSED":
            resumable = db.fetch_runs_by_status("PAUSED")
            st.warning(
                f"⏸️ Run **{selected}** is PAUSED at `{run['current_step']}` "
                f"({len(resumable)} paused run(s) in total). Click **Resume run** to "
                "continue from the first non-completed step — completed steps are not repeated."
            )

        return selected


# --------------------------------------------------------------------------
# 5. Human confirmation screen
# --------------------------------------------------------------------------

def render_confirmation_section() -> None:
    """Draw the human gate: LLM summary, DB facts, then confirm or reject.

    Nothing is written until the acknowledgement checkbox is ticked, which
    keeps the irreversible seat decrement behind a deliberate action.
    """
    with st.container(border=True):
        st.subheader("Human confirmation gate")
        st.caption("Shown only while a run is AWAITING_CONFIRMATION with pending_approval = 1.")

        pending_runs = db.fetch_runs_by_status("AWAITING_CONFIRMATION")
        if not pending_runs:
            st.info(
                "No runs are awaiting confirmation right now. A run appears here when "
                "all five validation checks pass."
            )
            return

        run_ids = [r["run_id"] for r in pending_runs]
        run_id = st.selectbox(
            "Run awaiting your decision",
            options=run_ids,
            format_func=lambda rid: next(
                f"{rid} · {r['student_id']} → {r['course_code']}" for r in pending_runs if r["run_id"] == rid
            ),
            key="gate_run_selector",
        )

        run = cached_run(run_id)
        if run is None:
            st.error("That run no longer exists — refresh.")
            return

        student = db.get_student(run["student_id"])
        course = db.get_course(run["course_code"])
        summary = wf.get_registration_summary(run_id, force_mock=mock_mode_active())

        st.markdown(f"### Summary for `{run_id}`")
        source = summary.get("summary_source", "mock")
        badge = {
            "mock": ("pill-mock", "🧪 Mock Response Mode"),
            "mock_fallback": ("pill-mock", "🧪 Mock fallback (live LLM unavailable)"),
            "live_llm": ("pill-live", "🔌 Live LLM summary"),
        }.get(source, ("pill-grey", source))
        st.markdown(
            f'<span class="pill {badge[0]}">{badge[1]}</span>'
            f'<span class="pill pill-grey">{summary.get("provider") or "n/a"} · '
            f'{summary.get("model") or "n/a"}</span>',
            unsafe_allow_html=True,
        )
        st.markdown(
            '<div class="summary-label">Registration summary for your review</div>',
            unsafe_allow_html=True,
        )
        # Render inside a bordered card. st.markdown() collapses multi-paragraph
        # raw HTML (it went empty), so the text itself is rendered by st.text()
        # which preserves whitespace/newlines exactly.
        with st.container(border=True):
            st.text(summary["message"])

        if student and course:
            fee_badge = pill("COMPLETED", "PAID") if student["fee_status"] == "PAID" else pill("FAILED", "UNPAID")
            seats_badge = (
                f'<span class="pill pill-live">seats: {course["available_seats"]}</span>'
                if course["available_seats"] > 0
                else '<span class="pill pill-red">seats: 0</span>'
            )
            col1, col2 = st.columns(2)
            with col1:
                st.markdown(
                    f"""
                    <div class="detail-card">
                        <div class="detail-title">👩‍🎓 Student {fee_badge}</div>
                        <div class="detail-row"><span>ID</span><b>{html.escape(student["student_id"])}</b></div>
                        <div class="detail-row"><span>Name</span><b>{html.escape(student["student_name"])}</b></div>
                        <div class="detail-row"><span>Completed</span><b>{", ".join(student["completed_courses"]) or "—"}</b></div>
                        <div class="detail-row"><span>Registered slots</span><b>{", ".join(student["registered_slots"]) or "—"}</b></div>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
            with col2:
                st.markdown(
                    f"""
                    <div class="detail-card">
                        <div class="detail-title">📚 Course {seats_badge}</div>
                        <div class="detail-row"><span>Code</span><b>{html.escape(course["course_code"])}</b></div>
                        <div class="detail-row"><span>Name</span><b>{html.escape(course["course_name"])}</b></div>
                        <div class="detail-row"><span>Prerequisite</span><b>{html.escape(course["prerequisite"] or "none")}</b></div>
                        <div class="detail-row"><span>Time slot</span><b>{html.escape(course["time_slot"])}</b></div>
                        <div class="detail-note">On approval: seats −1 and slot {course["time_slot"]} is added to the timetable.</div>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )

        # IMPORTANT: the acknowledgement checkbox lives OUTSIDE the form.
        # Widgets inside st.form() do not trigger reruns, so a checkbox inside
        # the form could never re-enable the submit buttons (classic Streamlit
        # gotcha that made Confirm un-clickable).
        st.markdown("**Final decision** — this action updates `courses.available_seats`.")
        acknowledged = st.checkbox(
            "I have reviewed the summary above and want to act on this registration.",
            key=f"ack_{run_id}",
        )

        with st.form(f"confirm_form_{run_id}", clear_on_submit=False):
            col_yes, col_no = st.columns(2)
            approve_clicked = col_yes.form_submit_button(
                "✅ Confirm registration",
                type="primary",
                disabled=not acknowledged,
                width="stretch",
            )
            reject_clicked = col_no.form_submit_button(
                "🛑 Cancel / Reject", disabled=not acknowledged, width="stretch"
            )

        if approve_clicked:
            stash_feedback(wf.confirm_registration(run_id, approved=True))
            refresh_all()
            st.rerun()
        if reject_clicked:
            stash_feedback(wf.confirm_registration(run_id, approved=False))
            refresh_all()
            st.rerun()


# --------------------------------------------------------------------------
# 6. Database records inspector
# --------------------------------------------------------------------------

RUN_STATUS_ORDER = [
    "IN_PROGRESS", "PAUSED", "AWAITING_CONFIRMATION",
    "COMPLETED", "FAILED", "CANCELLED", "REJECTED",
]


def render_inspector() -> None:
    """Draw the raw-table viewer used to verify state after every action."""
    with st.container(border=True):
        st.subheader("Database records")
        st.caption("Raw contents of `course_registration.db` — verify state after every action.")

        tabs = st.tabs(["👩‍🎓 students", "📚 courses", "🏃 registration_runs", "🧾 run_steps"])

        with tabs[0]:
            students = cached_students()
            if students:
                st.dataframe(students, width="stretch", hide_index=True)
            else:
                st.info("No students yet.")

        with tabs[1]:
            courses = cached_courses()
            if courses:
                st.dataframe(courses, width="stretch", hide_index=True)
            else:
                st.info("No courses yet.")

        with tabs[2]:
            runs = cached_runs()
            if runs:
                status_filter = st.multiselect(
                    "Filter by run_status", options=RUN_STATUS_ORDER,
                    default=[], key="runs_filter",
                    help="Leave empty to show every run.",
                )
                shown = runs if not status_filter else [r for r in runs if r["run_status"] in status_filter]
                st.dataframe(shown, width="stretch", hide_index=True)
            else:
                st.info("No registration runs yet.")

        with tabs[3]:
            runs = cached_runs()
            if runs:
                run_choice = st.selectbox(
                    "Steps for run", options=["(all runs)"] + [r["run_id"] for r in runs],
                    key="steps_filter",
                )
                steps = db.fetch_all_steps() if run_choice == "(all runs)" else cached_steps(run_choice)
                if steps:
                    st.dataframe(steps, width="stretch", hide_index=True)
                else:
                    st.info("No steps for this run.")
            else:
                st.info("No run steps yet.")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> None:
    """Compose the whole page: sidebar, header, KPIs, forms and inspector.

    Streamlit re-runs this function top to bottom on every interaction, so
    it deliberately holds no state of its own -- SQLite does.
    """
    llm = wf.get_llm_mode_status(force_mock=mock_mode_active())
    render_sidebar(llm)
    render_header(llm)

    if not db_ready():
        st.stop()

    render_flash()
    render_dashboard_stats(cached_runs(), db.get_table_counts())

    render_start_section()
    render_run_inspector()
    render_confirmation_section()
    render_inspector()

    with st.expander("🗺️ Scenario cheat-sheet (what to click for each demo case)"):
        for name, student, course, expectation in seed_db.SCENARIOS:
            st.markdown(f"- **{name}** — `{student} → {course}`: {expectation}")


if __name__ == "__main__":
    main()
