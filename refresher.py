#!/usr/bin/env python3
"""Maths refresher: serves the question you have only just forgotten.

Usage:
    python3 refresher.py            (one full interactive session)
    python3 refresher.py next [--tier essential] [--email]
    python3 refresher.py reveal
    python3 refresher.py rate blank|struggled|fine
    python3 refresher.py seen WEEK [--days-ago N]
    python3 refresher.py stats

Each question has an estimated memory 'stability' S (in days). Estimated recall
after t days is exp(-t / S). A question becomes due when recall drops to TARGET,
and among due questions the one that has only just crossed the line is served.
Every third session the most neglected question is revived instead, so nothing
is left behind for ever.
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

TARGET = 0.7           # question is due once estimated recall falls to this
RESCUE_BELOW = 0.2     # a question this forgotten is eligible for a rescue session
RESCUE_EVERY = 3       # every nth session is a rescue session
START_STABILITY = 10.0 # days, for a question seen once on a problem sheet
LATEST_WEEK = 9        # most recent problem sheet; sheet n counts as seen
                       # (LATEST_WEEK - n) * 7 + 4 days before the first run
REFRESHED = {1: 7}     # sheet number: days ago you last revised it (sheet 1, last week)
REFRESH_STABILITY = 14.0  # a second exposure is assumed to stick a little longer
UPDATE = {"blank": 0.5, "struggled": 1.3, "fine": 2.2}
MIN_STABILITY = 2.0


def load_bank():
    return {q["id"]: q for q in json.loads(BANK.read_text(encoding="utf-8"))}


def _remote():
    """(token, repo) when progress is stored in a GitHub repo, else None.

    Set GITHUB_TOKEN and GITHUB_REPO ("owner/name") to switch this on. Optional:
    GITHUB_BRANCH (default main) and STATE_PATH (default state.json).
    """
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPO")
    return (tok, repo) if tok and repo else None


def _gh(method, body=None):
    tok, repo = _remote()
    base = os.environ.get("GITHUB_API", "https://api.github.com")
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
    state = {"sessions": 0, "last_topic": None, "pending": None, "items": {}}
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
    for qid in bank:  # pick up questions added to the bank later
        state["items"].setdefault(qid, {"last": date.today().isoformat(),
                                        "stability": START_STABILITY,
                                        "history": []})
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
            if e.code in (409, 422) and attempt == 1:   # file changed under us: refresh sha, retry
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


def pull_state():
    """Fetch progress saved from another device. Returns (ok, message)."""
    if _remote():
        return True, ""   # progress is read straight from the data repo
    try:
        r = _git("pull", "--ff-only")
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return r.returncode == 0, "" if r.returncode == 0 else _msg(r)


def sync_state(message="Update refresher progress"):
    """Commit state.json and push it to GitHub. Returns (ok, message)."""
    if _remote():
        return True, ""   # save_state already wrote it to the data repo
    try:
        a = _git("add", "state.json")
        if a.returncode != 0:
            return False, _msg(a)
        c = _git("commit", "-m", message, "--", "state.json")
        if c.returncode != 0 and "nothing to commit" not in (c.stdout + c.stderr):
            return False, _msg(c)
        p = _git("push")
        if p.returncode != 0:  # remote moved on: rebase once, then retry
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


def pick(state, bank, today, tier=None, exclude=()):
    allowed = [(recall(it, today), qid) for qid, it in state["items"].items()
               if tier is None or bank[qid]["tier"] == tier]
    scored = [s for s in allowed if s[1] not in exclude] or allowed
    if state["sessions"] % RESCUE_EVERY == RESCUE_EVERY - 1:
        worst = min(scored)
        if worst[0] < RESCUE_BELOW:
            return worst[1]
    due = [s for s in scored if s[0] <= TARGET] or [min(scored)]
    fresh = [s for s in due if bank[s[1]]["topic"] != state["last_topic"]] or due
    return max(fresh)[1]  # highest recall among due = just forgotten


def question_block(q):
    return (f"Week {q['week']}, Problem {q['number']}  [{q['tier']}]  Topic: {q['topic']}\n\n"
            f"{q['text']}")


def apply_rating(state, qid, rating, note=""):
    item = state["items"][qid]
    item["stability"] = max(MIN_STABILITY, item["stability"] * UPDATE[rating])
    item["last"] = date.today().isoformat()
    entry = {"date": item["last"], "rating": rating}
    if note:
        entry["first_move"] = note
    item["history"].append(entry)
    return item["stability"] * -math.log(TARGET)


def session(tier=None):
    """Whole refresher in one go: question, your first move, reveal, rating.

    From Python:  from refresher import session; session()
    """
    bank = load_bank()
    state = load_state(bank)
    qid = pick(state, bank, date.today(), tier)
    q = bank[qid]
    state["sessions"] += 1
    state["last_topic"] = q["topic"]
    state["pending"] = None
    print(question_block(q))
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


def render(q):
    return (question_block(q) + "\n\n"
            "Before you reveal anything: write down your first move and the tool "
            "or theorem you would reach for. Then run: python3 refresher.py reveal")


def send_email(subject, body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ["REFRESHER_USER"]
    msg["To"] = os.environ.get("REFRESHER_TO", os.environ["REFRESHER_USER"])
    msg.set_content(body)
    host = os.environ.get("REFRESHER_SMTP_HOST", "smtp.gmail.com")
    with smtplib.SMTP_SSL(host, 465) as s:
        s.login(os.environ["REFRESHER_USER"], os.environ["REFRESHER_PASS"])
        s.send_message(msg)


def cmd_next(args):
    bank = load_bank()
    state = load_state(bank)
    qid = pick(state, bank, date.today(), args.tier)
    q = bank[qid]
    state["pending"] = qid
    state["sessions"] += 1
    state["last_topic"] = q["topic"]
    save_state(state)
    text = render(q)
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
    print("Week  questions  avg est. recall  due now")
    for w in sorted({q["week"] for q in bank.values()}):
        rs = [recall(state["items"][qid], today) for qid, q in bank.items() if q["week"] == w]
        due = sum(r <= TARGET for r in rs)
        print(f"{w:>4}  {len(rs):>9}  {sum(rs) / len(rs):>15.2f}  {due:>7}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    n = sub.add_parser("next")
    n.add_argument("--tier", choices=["essential", "optional", "self-control"])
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
        session()  # no command given: run one full interactive session
    else:
        args.fn(args)


if __name__ == "__main__":
    main()
