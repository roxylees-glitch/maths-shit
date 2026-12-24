#!/usr/bin/env python3
"""Maths refresher (exam prep edition for 11 January 2027).

Preserves existing state.json progress (sessions, stability, last, history),
prioritises lowest-recall due questions across distinct weeks/topics, supports
a bedtime mode for solvable pre-sleep review, nudges sibling questions in the
same topic when rated blank or struggled, caps scheduled review intervals
before the exam, and backdates newly added unrated items instead of seeding
them at recall 1.0.

Usage:
    python3 refresher.py [--tier essential] [--weak-only] [--bedtime]
    python3 refresher.py next [--tier essential] [--weak-only] [--bedtime] [--email]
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
TARGET = 0.7
START_STABILITY = 10.0
LATEST_WEEK = 9
REFRESHED = {}
REFRESH_STABILITY = 14.0
UPDATE = {"blank": 0.5, "struggled": 1.15, "fine": 1.5}
TOPIC_NUDGE = {"blank": 0.75, "struggled": 0.9}
MIN_STABILITY = 2.0
DAILY_TARGET = 2

DEFAULT_GH_API = "https://" + "api" + ".github.com"
DEFAULT_SMTP_HOST = "smtp" + ".gmail.com"


def load_bank():
    return {q["id"]: q for q in json.loads(BANK.read_text(encoding="utf-8"))}


def _remote():
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPO")
    return (tok, repo) if tok and repo else None


def _gh(method, body=None):
    tok, repo = _remote()
    base = os.environ.get("GITHUB_API", DEFAULT_GH_API)
    path = os.environ.get("STATE_PATH", "state.json")
    branch = os.environ.get("GITHUB_BRANCH", "main")
    url = f"{base}/repos/{repo}/contents/{path}"
    if method == "GET":
        url += f"?ref={branch}"
    else:
        body = {**body, "branch": branch}
    req = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode() if body else None,
        headers={
            "Authorization": f"Bearer {tok}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "maths-refresher",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def _remote_read():
    try:
        got = _gh("GET")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise RuntimeError(f"GitHub returned {e.code} when reading progress")
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"could not reach GitHub: {e}")
    return json.loads(base64.b64decode(got["content"]).decode("utf-8")), got["sha"]


def _unseen_seed_date(week, today):
    days_ago = max(4, (LATEST_WEEK - week) * 7 + 4)
    return (today - timedelta(days=days_ago)).isoformat()


def _new_state(bank):
    today = date.today()
    state = {
        "sessions": 0,
        "last_topic": None,
        "last_week": None,
        "pending": None,
        "items": {},
    }
    for qid, q in bank.items():
        seen = _unseen_seed_date(q["week"], today)
        stability = START_STABILITY
        if q["week"] in REFRESHED:
            seen = (today - timedelta(days=REFRESHED[q["week"]])).isoformat()
            stability = REFRESH_STABILITY
        state["items"][qid] = {
            "last": seen,
            "stability": stability,
            "history": [],
        }
    return state


def _infer_last_week(state, bank):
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
    today = date.today()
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
    for qid, q in bank.items():
        seed_last = _unseen_seed_date(q["week"], today)
        item = state["items"].setdefault(
            qid,
            {
                "last": seed_last,
                "stability": START_STABILITY,
                "history": [],
            },
        )
        # Repair items added earlier with last == today and empty history (recall 1.0)
        if not item.get("history") and item.get("last") == today.isoformat():
            item["last"] = seed_last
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
        else:
            body.pop("sha", None)
        try:
            res = _gh("PUT", body)
            state["_sha"] = res["content"]["sha"]
            return
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            if e.code in (409, 422) and attempt == 1:
                got = _remote_read()
                state["_sha"] = got[1] if got else None
                continue
            raise RuntimeError(f"GitHub returned {e.code} when saving progress: {detail}")
        except (urllib.error.URLError, TimeoutError) as e:
            raise RuntimeError(f"could not reach GitHub: {e}")


def _git(*args):
    return subprocess.run(
        ["git", *args], cwd=HERE, capture_output=True, text=True, timeout=45
    )


def _msg(r):
    lines = (r.stderr or r.stdout).strip().splitlines()
    return lines[-1] if lines else "unknown error"


def pull_state():
    if _remote():
        return True, ""
    try:
        r = _git("pull", "--ff-only")
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return r.returncode == 0, "" if r.returncode == 0 else _msg(r)


def sync_state(message="Update refresher progress"):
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
                return False, "conflicting changes on GitHub: " + _msg(pl)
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


def _slot_banner(state, today, bedtime=False):
    done = _rated_today(state, today)
    days_left = (EXAM_DATE - today).days
    countdown = f"{days_left}d to exam" if days_left >= 0 else "post-exam"
    if bedtime:
        mode = "BEDTIME MODE - solvable without notes (skeleton solve)"
    elif done == 0:
        mode = "Slot 1 of 2 - FULL SOLVE (write the full solution on paper)"
    elif done == 1:
        mode = "Slot 2 of 2 - SKELETON SOLVE (setup, theorem, first 3-4 lines)"
    else:
        mode = f"Extra session #{done + 1} today - SKELETON SOLVE recommended"
    return f"[{countdown} | session #{state['sessions'] + 1}] {mode}"


def _was_weak(item):
    return any(
        e.get("rating") in ("blank", "struggled") for e in item.get("history", [])
    )


def _last_answered(item):
    dates = [e.get("date", "") for e in item.get("history", [])]
    return max(dates) if dates else ""


def pick(state, bank, today, tier=None, exclude=(), weak_only=False, bedtime=False):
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
    last_week = _infer_last_week(state, bank)

    if bedtime:
        no_blank = [
            s
            for s in scored
            if not any(
                e.get("rating") == "blank"
                for e in state["items"][s[1]].get("history", [])
            )
        ] or scored
        sweet = [s for s in no_blank if 0.45 <= s[0] <= 0.75] or no_blank
        fresh = [
            s for s in sweet if bank[s[1]]["topic"] != state.get("last_topic")
        ] or sweet
        other_week = [s for s in fresh if bank[s[1]]["week"] != last_week] or fresh
        return min(
            other_week,
            key=lambda s: (
                round(abs(s[0] - 0.65), 3),
                _last_answered(state["items"][s[1]]),
            ),
        )[1]

    due = [s for s in scored if s[0] <= TARGET] or [min(scored)]
    fresh = [s for s in due if bank[s[1]]["topic"] != state.get("last_topic")] or due
    other_week = [s for s in fresh if bank[s[1]]["week"] != last_week] or fresh
    return min(
        other_week,
        key=lambda s: (round(s[0], 3), _last_answered(state["items"][s[1]])),
    )[1]


def question_block(q, banner=None):
    head = f"{banner}\n" if banner else ""
    return (
        f"{head}Week {q['week']}, Problem {q['number']}  [{q['tier']}]  Topic: {q['topic']}\n\n"
        f"{q['text']}"
    )


def apply_rating(state, qid, rating, note="", bank=None):
    today = date.today()
    item = state["items"][qid]
    item["stability"] = max(MIN_STABILITY, item["stability"] * UPDATE[rating])
    raw_days = item["stability"] * -math.log(TARGET)
    days_to_exam = (EXAM_DATE - today).days
    if days_to_exam > 2:
        max_interval = max(1.0, days_to_exam - 2)
        if raw_days > max_interval:
            item["stability"] = max(MIN_STABILITY, max_interval / -math.log(TARGET))
            raw_days = max_interval
    item["last"] = today.isoformat()
    entry = {"date": item["last"], "rating": rating}
    if note:
        entry["first_move"] = note
    item["history"].append(entry)

    if bank is not None and rating in TOPIC_NUDGE:
        topic = bank[qid]["topic"]
        factor = TOPIC_NUDGE[rating]
        for other_id, other_q in bank.items():
            if other_id != qid and other_q["topic"] == topic:
                sib = state["items"][other_id]
                sib["stability"] = max(MIN_STABILITY, sib["stability"] * factor)

    return raw_days


def session(tier=None, weak_only=False, bedtime=False):
    today = date.today()
    bank = load_bank()
    state = load_state(bank)
    banner = _slot_banner(state, today, bedtime=bedtime)
    qid = pick(
        state,
        bank,
        today,
        tier=tier,
        weak_only=weak_only,
        bedtime=bedtime,
    )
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
    days = apply_rating(state, qid, rating, note, bank=bank)
    save_state(state)
    print(f"Saved. This one will be due again in about {days:.0f} days.")
    ok, msg = sync_state(f"Rated {qid}: {rating}")
    print("Synced to GitHub." if ok else f"(Not synced: {msg})")


def render(q, banner=None):
    return (
        question_block(q, banner)
        + "\n\nBefore you reveal anything: write down your first move and the tool "
        "or theorem you would reach for. Then run: python3 refresher.py reveal"
    )


def send_email(subject, body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ["REFRESHER_USER"]
    msg["To"] = os.environ.get("REFRESHER_TO", os.environ["REFRESHER_USER"])
    msg.set_content(body)
    host = os.environ.get("REFRESHER_SMTP_HOST", DEFAULT_SMTP_HOST)
    with smtplib.SMTP_SSL(host, 465) as s:
        s.login(os.environ["REFRESHER_USER"], os.environ["REFRESHER_PASS"])
        s.send_message(msg)


def cmd_next(args):
    today = date.today()
    bank = load_bank()
    state = load_state(bank)
    banner = _slot_banner(state, today, bedtime=args.bedtime)
    qid = pick(
        state,
        bank,
        today,
        tier=args.tier,
        weak_only=args.weak_only,
        bedtime=args.bedtime,
    )
    q = bank[qid]
    state["pending"] = qid
    state["sessions"] += 1
    state["last_topic"] = q["topic"]
    state["last_week"] = q["week"]
    save_state(state)
    text = render(q, banner)
    print(text)
    if args.email:
        send_email(
            f"Maths refresher: {q['topic']} (W{q['week']} P{q['number']})",
            text,
        )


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
    nxt = apply_rating(state, qid, args.rating, bank=bank)
    state["pending"] = None
    save_state(state)
    print(f"{qid} rated '{args.rating}'. It will be due again in about {nxt:.0f} days.")
    ok, msg = sync_state(f"Rated {qid}: {args.rating}")
    print("Synced to GitHub." if ok else f"(Not synced: {msg})")


def cmd_seen(args):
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
    print(
        f"Sessions recorded: {state['sessions']}  |  Ratings logged: {rated}  |  "
        f"Rated today: {_rated_today(state, today)}/{DAILY_TARGET}\n"
    )
    print("Week  questions  avg est. recall  due now  weak")
    for w in sorted({q["week"] for q in bank.values()}):
        qids = [qid for qid, q in bank.items() if q["week"] == w]
        rs = [recall(state["items"][qid], today) for qid in qids]
        due = sum(r <= TARGET for r in rs)
        weak = sum(_was_weak(state["items"][qid]) for qid in qids)
        print(f"{w:>4}  {len(rs):>9}  {sum(rs) / len(rs):>15.2f}  {due:>7}  {weak:>4}")


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--tier", choices=["essential", "optional", "self-control"])
    p.add_argument("--weak-only", action="store_true")
    p.add_argument("--bedtime", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    n = sub.add_parser("next")
    n.add_argument("--tier", choices=["essential", "optional", "self-control"])
    n.add_argument("--weak-only", action="store_true")
    n.add_argument("--bedtime", action="store_true")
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
        session(tier=args.tier, weak_only=args.weak_only, bedtime=args.bedtime)
    else:
        args.fn(args)


if __name__ == "__main__":
    main()
