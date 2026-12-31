"""Friendly web UI for the maths refresher.  Run with:  streamlit run app.py"""
import html
from datetime import date
from pathlib import Path

import streamlit as st

import refresher as R

st.set_page_config(page_title="Maths refresher", page_icon="🧮", layout="centered")

if "pull_msg" not in st.session_state:
    if hasattr(R, "pull_state"):
        with st.spinner("Fetching your latest progress from GitHub..."):
            ok, msg = R.pull_state()
        st.session_state.pull_msg = None if ok else msg
    else:
        st.session_state.pull_msg = None

IMG_DIR = Path(__file__).parent / "images"
bank = R.load_bank()
state = R.load_state(bank)
TIERS = ["all", "essential", "optional", "self-control"]


def current_tier():
    choice = st.session_state.get("tier_choice", "all")
    return None if choice == "all" else choice


def weak_only():
    return bool(st.session_state.get("weak_only", False))


def bedtime_mode():
    return bool(st.session_state.get("bedtime_mode", False))


def reset_inputs():
    st.session_state.note = ""
    st.session_state.saved_note = ""
    st.session_state.stage = "attempt"


def next_question(skip=False):
    s = R.load_state(bank)
    if skip:
        st.session_state.skipped.append(st.session_state.qid)
    else:
        st.session_state.skipped = []
    st.session_state.qid = R.pick(
        s,
        bank,
        date.today(),
        current_tier(),
        tuple(st.session_state.skipped),
        weak_only=weak_only(),
        bedtime=bedtime_mode(),
    )
    reset_inputs()


def reveal():
    # Streamlit drops a widget's value once it is no longer on screen, so copy it.
    st.session_state.saved_note = st.session_state.get("note", "")
    st.session_state.stage = "revealed"


def rate(rating):
    s = R.load_state(bank)
    qid = st.session_state.qid
    days = R.apply_rating(
        s,
        qid,
        rating,
        st.session_state.saved_note.strip(),
        bank=bank,
    )
    s["sessions"] += 1
    s["last_topic"] = bank[qid]["topic"]
    s["last_week"] = bank[qid]["week"]
    st.session_state.days = days
    st.session_state.commit_msg = f"Rated {qid}: {rating}"
    st.session_state.synced = None
    try:
        R.save_state(s, st.session_state.commit_msg)
    except RuntimeError as e:
        st.session_state.synced = (False, str(e))
    st.session_state.stage = "done"


def boxed(text, accent=False):
    border = "2px solid #4c8bf5" if accent else "1px solid rgba(128,128,128,0.4)"
    st.markdown(
        f'<div style="border:{border};border-radius:10px;padding:1rem 1.2rem;'
        f'white-space:pre-wrap;line-height:1.6">{html.escape(text)}</div>',
        unsafe_allow_html=True,
    )


def show_question(q):
    """The question as printed on the sheet; plain text if no image exists."""
    img = IMG_DIR / f"{q['id']}.png"
    if img.exists():
        st.image(str(img))
        with st.expander("Show as plain text"):
            boxed(q["text"])
    else:
        boxed(q["text"])


if "qid" not in st.session_state:
    st.session_state.skipped = []
    # A long pause can start a new session, so reuse the question in the URL.
    saved_qid = st.query_params.get("q")
    st.session_state.qid = saved_qid if saved_qid in bank else R.pick(
        state,
        bank,
        date.today(),
        current_tier(),
        weak_only=weak_only(),
        bedtime=bedtime_mode(),
    )
    reset_inputs()

# ---- sidebar: filters and progress ----
st.sidebar.selectbox("Question type", TIERS, key="tier_choice")
st.sidebar.checkbox("Bedtime mode (solvable without notes)", key="bedtime_mode")
st.sidebar.checkbox("Weak items only (blank / struggled)", key="weak_only")
today = date.today()
st.sidebar.caption(
    f"Sessions completed: {state['sessions']}  |  Today: {R._rated_today(state, today)}/{R.DAILY_TARGET}"
)
rows = []
for w in sorted({q["week"] for q in bank.values()}):
    qids = [i for i, q in bank.items() if q["week"] == w]
    rs = [R.recall(state["items"][i], today) for i in qids]
    rows.append({
        "Week": w,
        "Avg recall": round(sum(rs) / len(rs), 2),
        "Due now": sum(r <= R.TARGET for r in rs),
        "Weak": sum(R._was_weak(state["items"][i]) for i in qids),
    })
st.sidebar.dataframe(rows, hide_index=True, height="content")
if st.session_state.pull_msg:
    st.sidebar.warning(f"Could not fetch latest progress: {st.session_state.pull_msg}")

# ---- main ----
st.title("Maths refresher")
st.info(R._slot_banner(state, today, bedtime=bedtime_mode()))
q = bank[st.session_state.qid]
stage = st.session_state.stage

# Remember the question until it has been rated.
if stage == "done":
    st.query_params.pop("q", None)
else:
    st.query_params["q"] = st.session_state.qid

if stage != "done":
    st.caption(f"Week {q['week']}, Problem {q['number']}  |  {q['tier']}  |  {q['topic']}")
    show_question(q)

if stage == "attempt":
    st.text_area(
        "Your first move, and the tool or theorem you would reach for",
        key="note",
        height=120,
    )
    c1, c2 = st.columns([3, 1])
    c1.button("Reveal", type="primary", on_click=reveal)
    c2.button("Skip", on_click=next_question, args=(True,))

elif stage == "revealed":
    if st.session_state.saved_note.strip():
        st.markdown("**Your first move**")
        boxed(st.session_state.saved_note)
    st.markdown("**Key idea**")
    boxed(q["key_idea"], accent=True)
    if q.get("solution"):
        st.markdown("**Solution**")
        boxed(q["solution"])
    st.markdown("**How did that go?**")
    a, b, c = st.columns(3)
    a.button("Blank", on_click=rate, args=("blank",))
    b.button("Struggled", on_click=rate, args=("struggled",))
    c.button("Fine", on_click=rate, args=("fine",), type="primary")

else:
    st.success(f"Saved. This one will be due again in about {st.session_state.days:.0f} days.")
    if st.session_state.synced is None:
        with st.spinner("Syncing to GitHub..."):
            st.session_state.synced = R.sync_state(st.session_state.commit_msg)
    ok, msg = st.session_state.synced
    if ok:
        st.caption("Synced to GitHub.")
    else:
        st.warning(f"Not synced to GitHub: {msg}")
    st.button("Another question", type="primary", on_click=next_question)
