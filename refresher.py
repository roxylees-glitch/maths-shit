#!/usr/bin/env python3
"""Maths refresher (exam prep edition for 11 January 2027).

Preserves all existing state.json progress (sessions, stability, last, history)
while prioritising lowest-recall due questions across distinct weeks/topics
and capping scheduled review intervals before the exam.

Usage:
    python3 refresher.py [--tier essential] [--weak-only]
    python3 refresher.py next [--tier essential] [--weak-only] [--email]
    python3 refresher.py reveal
    python3 refresher.py rate blank|struggled|fine
    python3 refresher.py seen WEEK [--days-ago N]
    python3 refresher.py stats
"""
import argparse
import base64
import json
import math
import os
import smtplib
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).parent
BANK = HERE / "questions.json"
STATE = HERE / "state.json"

EXAM_DATE = date(2027, 1, 11)
TARGET = 0.7              # question is due once estimated recall falls to this
START_STABILITY = 10.0    # days, for a question seen once on a problem sheet
LATEST_WEEK = 9           # most recent problem sheet for initial seeding
REFRESHED = {1: 7}        # sheet number: days ago you last revised it
REFRESH_STABILITY = 14.0  # a second exposure sticks a little longer
UPDATE = {"blank": 0.5, "struggled": 1.15, "fine": 1.5}
MIN_STABILITY = 2.0
DAILY_TARGET = 2


def load_bank():
    return {q["id"]: q for q in json.loads(BANK.read_text(encoding="utf-8"))}


def _remote():
    """(token, repo) when progress is stored in a GitHub repo, else None."""
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPO")
    return (tok, repo) if tok and repo else None


def _gh(method, body=None):
    tok, repo = _remote()
    base = os.environ.get("GITHUB_API", "https://github.com")
    path = os.environ.get("STATE_PATH", "state.json")
    branch = os.environ.get("GITHUB_BRANCH", "main")
    url = f"{base}/repos/{repo}/contents/{path}"
    if method == "GET":
        url += f"?ref={branch}"
    else:
        body = {**body, "branch": branch}
    req = urllib.request.Request(
        url, method=method, data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Bearer {tok}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "Content-Type": "application/json",
                 "User-Agent": "maths-refresher"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def _remote_read():
    """Return (state, sha) from the data repo, or None if no file exists yet."""
    try:
        got = _gh("GET")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise RuntimeError(f"GitHub returned {e.code} when reading progress")
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"could not reach GitHub: {e}")
    return json.loads(base64.b64decode(got["content"]).decode("utf-8")), got["sha"]


def _new_state(bank):
    today = date.today()
    state = {"sessions": 0, "last_topic": None, "last_week": None, "pending": None, "items": {}}
    for qid, q in bank.items():
        seen = today - timedelta(days=(LATEST_WEEK - q["week"]) * 7 + 4)
        stability = START_STABILITY
        if q["week"] in REFRESHED:
            seen = today - timedelta(days=REFRESHED[q["week"]])
            stability = REFRESH_STABILITY
        state["items"][qid] = {"last": seen.isoformat(),
                               "stability": stability,
                               "history": []}
    return state


def _infer_last_week(state, bank):
    """Derive last_week from existing session history if state.json predates this field."""
    if state.get("last_week") is not None:
        return state["last_week"]
    latest = None
    for qid, item in state["items"].items():
        if qid not in bank:
            continue
        for entry in item.get("history", []):
            if entry.get("rating") in UPDATE:
                stamp = entry.get("date", "")
                if latest is None or stamp >= latest[0]:
                    latest = (stamp, bank[qid]["week"])
    return latest[1] if latest else None


def load_state(bank):
    state = None
    if _remote():
        got = _remote_read()
        if got:
            state = got[0]
            state["_sha"] = got[1]
    elif STATE.exists():
        state = json.loads(STATE.read_text(encoding="utf-8"))
    if state is None:
        state = _new_state(bank)
    for qid in bank:  # keep existing entries untouched; only add new questions
        state["items"].setdefault(qid, {"last": date.today().isoformat(),
                                        "stability": START_STABILITY,
                                        "history": []})
    state.setdefault("last_week", _infer_last_week(state, bank))
    return state


def save_state(state, message="Update refresher progress"):
    data = {k: v for k, v in state.items() if k != "_sha"}
    text = json.dumps(data, indent=2)
    if not _remote():
        STATE.write_text(text, encoding="utf-8")
        return
    body = {"message": message, "content": base64.b64encode(text.encode()).decode()}
    for attempt in (1, 2):
        if state.get("_sha"):
            body["sha"] = state["_sha"]
        try:
            res = _gh("PUT", body)
            state["_sha"] = res["content"]["sha"]
            return
        except urllib.error.HTTPError as e:
            if e.code in (409, 422) and attempt == 1:
                got = _remote_read()
                state["_sha"] = got[1] if got else None
                body.pop("sha", None)
                continue
            raise RuntimeError(f"GitHub returned {e.code} when saving progress")
        except (urllib.error.URLError, TimeoutError) as e:
            raise RuntimeError(f"could not reach GitHub: {e}")


def _git(*args):
    return subprocess.run(["git", *args], cwd=HERE, capture_output=True, text=True, timeout=45)


def _msg(r):
    return (r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else "unknown error"


def sync_state(message="Update refresher progress"):
    """Commit state.json and push it to GitHub. Returns (ok, message)."""
    if _remote():
        return True, ""
    try:
        a = _git("add", "state.json")
        if a.returncode != 0:
            return False, _msg(a)
        c = _git("commit", "-m", message, "--", "state.json")
        if c.returncode != 0 and "nothing to commit" not in (c.stdout + c.stderr):
            return False, _msg(c)
        p = _git("push")
        if p.returncode != 0:
            pl = _git("pull", "--rebase", "--autostash")
            if pl.returncode != 0:
                _git("rebase", "--abort")
                return False, "progress saved locally, but GitHub has conflicting changes: " + _msg(pl)
            p = _git("push")
        return p.returncode == 0, "" if p.returncode == 0 else _msg(p)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def recall(item, today):
    elapsed = (today - date.fromisoformat(item["last"])).days
    return math.exp(-elapsed / item["stability"])


def _rated_today(state, today):
    iso = today.isoformat()
    return sum(
        1
        for item in state["items"].values()
        for entry in item.get("history", [])
        if entry.get("date") == iso and entry.get("rating") in UPDATE
    )


def _slot_banner(state, today):
    done = _rated_today(state, today)
    days_left = (EXAM_DATE - today).days
    countdown = f"{days_left}d to exam" if days_left >= 0 else "post-exam"
    if done == 0:
        mode = "Slot 1 of 2 — FULL SOLVE (write the full solution on paper)"
    elif done == 1:
        mode = "Slot 2 of 2 — SKELETON SOLVE (setup, theorem, first 3-4 lines)"
    else:
        mode = f"Extra session #{done + 1} today — SKELETON SOLVE recommended"
    return f"[{countdown} | session #{state['sessions'] + 1}] {mode}"


def _was_weak(item):
    return any(e.get("rating") in ("blank", "struggled") for e in item.get("history", []))


def pick(state, bank, today, tier=None, exclude=(), weak_only=False):
    allowed = [
        (recall(it, today), qid)
        for qid, it in state["items"].items()
        if qid in bank
        and (tier is None or bank[qid]["tier"] == tier)
        and (not weak_only or _was_weak(it))
    ]
    if not allowed and weak_only:
        allowed = [
            (recall(it, today), qid)
            for qid, it in state["items"].items()
            if qid in bank and (tier is None or bank[qid]["tier"] == tier)
        ]
    scored = [s for s in allowed if s[1] not in exclude] or allowed
    due = [s for s in scored if s[0] <= TARGET] or [min(scored)]
    fresh = [s for s in due if bank[s[1]]["topic"] != state.get("last_topic")] or due
    last_week = _infer_last_week(state, bank)
    other_week = [s for s in fresh if bank[s[1]]["week"] != last_week] or fresh
    return min(other_week)[1]  # lowest recall due item, rotating topic and week


def question_block(q, banner=None):
    head = f"{banner}\n" if banner else ""
    return (f"{head}Week {q['week']}, Problem {q['number']}  [{q['tier']}]  Topic: {q['topic']}\n\n"
            f"{q['text']}")


def apply_rating(state, qid, rating, note=""):
    today = date.today()
    item = state["items"][qid]
    item["stability"] = max(MIN_STABILITY, item["stability"] * UPDATE[rating])
    raw_days = item["stability"] * -math.log(TARGET)
    days_to_exam = (EXAM_DATE - today).days
    if days_to_exam > 2:
        # Cap stability so a single 'fine' doesn't push review past 9 Jan
        max_interval = max(1.0, days_to_exam - 2)
        if raw_days > max_interval:
            item["stability"] = max(MIN_STABILITY, max_interval / -math.log(TARGET))
            raw_days = max_interval
item["last"] = today.isoformat()
entry = {"date": item["last"], "rating": rating}
if note:
entry["first_move"] = note
item["history"].append(entry)
return raw_days
def session(tier=None, weak_only=False):
"""Whole refresher in one go: question, your first move, reveal, rating."""
today = date.today()
bank = load_bank()
state = load_state(bank)
banner = _slot_banner(state, today)
qid = pick(state, bank, today, tier=tier, weak_only=weak_only)
q = bank[qid]
state["sessions"] += 1
state["last_topic"] = q["topic"]
state["last_week"] = q["week"]
state["pending"] = None
print(question_block(q, banner))
note = input("\nYour first move and the tool you would reach for: ").strip()
input("\nPress Enter to reveal...")
print(f"\nKey idea: {q['key_idea']}")
if q.get("solution"):
print(f"\nSolution:\n{q['solution']}")
rating = ""
while rating not in UPDATE:
rating = input("\nRate it (blank / struggled / fine): ").strip().lower()
days = apply_rating(state, qid, rating, note)
save_state(state)
print(f"Saved. This one will be due again in about {days:.0f} days.")
ok, msg = sync_state(f"Rated {qid}: {rating}")
print("Synced to GitHub." if ok else f"(Not synced: {msg})")
def render(q, banner=None):
return (question_block(q, banner) + "\n\n"
"Before you reveal anything: write down your first move and the tool "
"or theorem you would reach for. Then run: python3 refresher.py reveal")
def send_email(subject, body):
msg = EmailMessage()
msg["Subject"] = subject
msg["From"] = os.environ["REFRESHER_USER"]
msg["To"] = os.environ.get("REFRESHER_TO", os.environ["REFRESHER_USER"])
msg.set_content(body)
host = os.environ.get("REFRESHER_SMTP_HOST", "gmail.com")
with smtplib.SMTP_SSL(host, 465) as s:
s.login(os.environ["REFRESHER_USER"], os.environ["REFRESHER_PASS"])
s.send_message(msg)
def cmd_next(args):
today = date.today()
bank = load_bank()
state = load_state(bank)
banner = _slot_banner(state, today)
qid = pick(state, bank, today, tier=args.tier, weak_only=args.weak_only)
q = bank[qid]
state["pending"] = qid
state["sessions"] += 1
state["last_topic"] = q["topic"]
state["last_week"] = q["week"]
save_state(state)
text = render(q, banner)
print(text)
if args.email:
send_email(f"Maths refresher: {q['topic']} (W{q['week']} P{q['number']})", text)
def cmd_reveal(_):
bank = load_bank()
state = load_state(bank)
if not state["pending"]:
sys.exit("No question pending. Run: python3 refresher.py next")
q = bank[state["pending"]]
print(f"Key idea: {q['key_idea']}")
if q.get("solution"):
print(f"\nSolution:\n{q['solution']}")
else:
print("\n(No solution stored for this question yet. Check your own copy.)")
print("\nNow rate it: python3 refresher.py rate blank|struggled|fine")
def cmd_rate(args):
bank = load_bank()
state = load_state(bank)
qid = state["pending"]
if not qid:
sys.exit("No question pending. Run: python3 refresher.py next")
nxt = apply_rating(state, qid, args.rating)
state["pending"] = None
save_state(state)
print(f"{qid} rated '{args.rating}'. It will be due again in about {nxt:.0f} days.")
ok, msg = sync_state(f"Rated {qid}: {args.rating}")
print("Synced to GitHub." if ok else f"(Not synced: {msg})")
def cmd_seen(args):
"""Record that you revised a whole sheet outside the system."""
bank = load_bank()
state = load_state(bank)
when = date.today() - timedelta(days=args.days_ago)
n = 0
for qid, q in bank.items():
if q["week"] == args.week:
item = state["items"][qid]
item["last"] = when.isoformat()
item["stability"] = max(item["stability"], REFRESH_STABILITY)
item["history"].append({"date": item["last"], "rating": "revised"})
n += 1
save_state(state)
print(f"Marked {n} questions from week {args.week} as revised {args.days_ago} days ago.")
def cmd_stats(_):
bank = load_bank()
state = load_state(bank)
today = date.today()
rated = sum(
1
for it in state["items"].values()
for e in it.get("history", [])
if e.get("rating") in UPDATE
)
print(f"Sessions recorded: {state['sessions']}  |  Ratings logged: {rated}  |  Rated today: {_rated_today(state, today)}/{DAILY_TARGET}\n")
print("Week  questions  avg est. recall  due now  weak")
for w in sorted({q["week"] for q in bank.values()}):
qids = [qid for qid, q in bank.items() if q["week"] == w]
rs = [recall(state["items"][qid], today) for qid in qids]
due = sum(r <= TARGET for r in rs)
weak = sum(_was_weak(state["items"][qid]) for qid in qids)
print(f"{w:>4}  {len(rs):>9}  {sum(rs) / len(rs):>15.2f}  {due:>7}  {weak:>4}")
def main():
p = argparse.ArgumentParser(description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument("--tier", choices=["essential", "optional", "self-control"])
p.add_argument("--weak-only", action="store_true",
help="prioritise questions previously rated blank or struggled")
sub = p.add_subparsers(dest="cmd")
n = sub.add_parser("next")
n.add_argument("--tier", choices=["essential", "optional", "self-control"])
n.add_argument("--weak-only", action="store_true")
n.add_argument("--email", action="store_true")
n.set_defaults(fn=cmd_next)
sub.add_parser("reveal").set_defaults(fn=cmd_reveal)
r = sub.add_parser("rate")
r.add_argument("rating", choices=list(UPDATE))
r.set_defaults(fn=cmd_rate)
sn = sub.add_parser("seen")
sn.add_argument("week", type=int)
sn.add_argument("--days-ago", type=int, default=0)
sn.set_defaults(fn=cmd_seen)
sub.add_parser("stats").set_defaults(fn=cmd_stats)
args = p.parse_args()
if args.cmd is None:
session(tier=args.tier, weak_only=args.weak_only)
else:
args.fn(args)
if name == "main":
main()
