#!/usr/bin/env python3
"""Factory status report (YED-564, design §4): one picture of the factory, in two places.

The same report feeds:
  hook      SessionStart hook. Prints a status block at the start of every Claude session, on any machine. It reads
            Linear (factory:* labels) and the mini's heartbeat issue on GitHub, so it needs no SSH and works even
            when the mini is off. Always exits 0 and never blocks a session.
  prompt    UserPromptSubmit hook. Silent unless the day's build cap is used up while issues wait to build;
            then, once per session per day, it tells the session to ask Alex whether to raise the cap. Only his
            yes leads to `factory_dispatch.py raise-cap`. Reads the heartbeat (cached 5 min), and Linear only when
            the cap is used up. Always exits 0.
  digest    The 05:30 Slack DM, run on the mini by run-job.sh. Same content plus the last 24 h from runs.sqlite,
            also written as JSON (--out). Exit 7 = no SLACK_WEBHOOK_URL, 12 = Slack refused the post.

Usage:
  factory_report.py hook
  factory_report.py prompt
  factory_report.py text
  factory_report.py digest [--out PATH] [--no-slack]
  factory_report.py --selftest

Python 3.9, stdlib only. Never prints a key.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import factory_dispatch as fd  # noqa: E402

HEARTBEAT_STALE = timedelta(hours=2)
BUILDING_STALE = timedelta(hours=2)
PR_STALE = timedelta(days=3)
QUOTA_STALE = timedelta(hours=24)
RUNNER_ENV = os.path.expanduser("~/Developer/Empire_State_Events_Pipeline_Take_3/.env")
CACHE = os.path.expanduser("~/.cache/factory-report")
HEARTBEAT_CACHE = timedelta(minutes=5)
RAISE_CMD = "ssh esep-mini '/usr/bin/python3 ~/Developer/alex-factory/factory/factory_dispatch.py raise-cap {n}'"

# What each flagged state means and the one action that fixes it.
ACTIONS = {
    "factory:needs-human": "read the factory's comment on the issue, fix the cause, then add factory:build again",
    "factory:failed": "3 attempts failed: read the attempt list in its comment, sharpen the brief, add factory:build again",
    "factory:quota-wait": "waiting over a day for Claude usage to reset: check the subscription",
    "factory:building": "building for over 2 h: on the mini, run factory_dispatch.py status",
    "factory:pr-open": "PR open over 3 days: review it or close it",
}


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def age_text(td):
    s = int(td.total_seconds())
    if s < 3600:
        return f"{max(s // 60, 0)} min"
    if s < 172800:
        return f"{s // 3600} h"
    return f"{s // 86400} days"


# ---------------------------------------------------------------- inputs

def fetch_json(url, headers=None, timeout=4):
    req = urllib.request.Request(url, headers=dict({"User-Agent": "factory-report"}, **(headers or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def heartbeat_from_body(body):
    """The JSON block the mini writes into the heartbeat issue (factory_dispatch.heartbeat_body)."""
    try:
        blob = json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])
    except (IndexError, ValueError, AttributeError):
        return None
    return blob if isinstance(blob, dict) else None


def read_heartbeat(fetch=fetch_json):
    cfg = fd.REPOS[fd.DEFAULT_REPO]
    n = cfg.get("heartbeat_issue")
    if not n:
        return {"error": "heartbeat not set up yet"}
    try:
        issue = fetch(f"https://api.github.com/repos/{cfg['github']}/issues/{n}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"error": f"GitHub unreadable ({type(exc).__name__})"}
    blob = heartbeat_from_body(issue.get("body") or "")
    if not blob or not blob.get("at"):
        return {"error": "no heartbeat written yet"}
    return blob


def linear_key():
    key = os.environ.get("LINEAR_API_KEY")
    if key:
        return key
    for path in (os.path.join(fd.PRIVATE, "factory-builder.env"), RUNNER_ENV):
        key = fd.read_env_file(path, ("LINEAR_API_KEY",)).get("LINEAR_API_KEY")
        if key:
            return key
    return None


FLAG_QUERY = ("query($t: String!, $l: [String!]) { issues(first: 50, filter: {team: {key: {eq: $t}}, "
              "labels: {name: {in: $l}}}) { nodes { identifier title url updatedAt labels { nodes { name } } "
              "comments(first: 20) { nodes { body createdAt } } } } }")


def read_flagged(key, gql=None):
    """Issues carrying a factory status label. Returns (issues, error)."""
    if not key:
        return [], "no LINEAR_API_KEY, so factory issues aren't shown"
    lin = fd.Linear(key)
    try:
        data = (gql or lin._data)(FLAG_QUERY, {"t": fd.REPOS[fd.DEFAULT_REPO]["team"],
                                                "l": list(fd.STATUS_LABELS.values()) + [fd.LABEL_TRIGGER,
                                                                                      fd.LABEL_REVISE]})
    except fd.Retry as exc:
        return [], f"Linear unreadable ({str(exc)[:80]})"
    return data["issues"]["nodes"], None


# ---------------------------------------------------------------- the report

def waiting_count(issues):
    """Issues that would build if the cap allowed: labeled factory:build and not yet claimed, labeled
    factory:revise (its PR stays pr-open until the revise is claimed), or claimed and sitting in building (at
    the cap no attempt can start, so every one of those is waiting)."""
    n = 0
    for issue in issues:
        names = {x["name"] for x in issue["labels"]["nodes"]}
        status = names & set(fd.STATUS_LABELS.values())
        if ("factory:building" in names or fd.LABEL_REVISE in names
                or (fd.LABEL_TRIGGER in names and not status)):
            n += 1
    return n


def cap_flag(heartbeat, issues):
    """A flag when today's cap is used up and issues wait, else None. Needs a fresh heartbeat with a cap."""
    cap = heartbeat.get("cap") if "error" not in heartbeat else None
    if not cap or cap.get("used", 0) < cap.get("limit", 1):
        return None
    waiting = waiting_count(issues)
    if not waiting:
        return None
    return {"kind": "cap", "waiting": waiting, "day": cap.get("day"),
            "text": f"⏸ daily build cap used up ({cap['used']}/{cap['limit']} today); {waiting} issue(s) wait until "
                    "midnight.\n    → ask Alex whether to raise today's cap. Only on his yes: "
                    + RAISE_CMD.format(n=waiting)}


def ask_text(flag):
    return ("## Factory: build cap reached (YED-564)\n\n"
            f"Today's build cap on the mini is used up and {flag['waiting']} issue(s) are waiting to build until "
            "midnight. Alex asked to be offered an override while he is working. Ask him once, in a paragraph of its "
            f"own at the end of your reply: raise today's cap by {flag['waiting']} so the waiting issues build "
            "today? Run the command only if his reply says yes (he may name another number, 1 to 20):\n\n"
            f"    {RAISE_CMD.format(n=flag['waiting'])}\n\n"
            "If he says no or doesn't answer, don't raise it and don't ask again in this session. The raise ends "
            "at the mini's midnight on its own.")

def build(heartbeat, issues, linear_error, at=None):
    """Pure: inputs in, report dict out. Every line in `flags` is something Alex should act on."""
    at = at or datetime.now(timezone.utc)
    flags, counts = [], {}
    hb = {"ok": False, "text": heartbeat.get("error", "")}
    if "at" in heartbeat and "error" not in heartbeat:
        age = at - parse_ts(heartbeat["at"])
        hb = {"ok": age <= HEARTBEAT_STALE, "age_s": int(age.total_seconds()), "stopped": bool(heartbeat.get("stopped")),
              "text": f"mini heartbeat {age_text(age)} ago"}
        if not hb["ok"]:
            flags.append({"kind": "heartbeat", "text": f"🔴 mini silent for {age_text(age)}: it may be off, "
                          "asleep or locked at the FileVault screen. Check it."})
        elif hb["stopped"]:
            flags.append({"kind": "stopped", "text": "⏸ factory is paused (STOP file on the mini). "
                          "Remove ~/Developer/esep-private/factory/STOP to resume."})
    else:
        flags.append({"kind": "heartbeat", "text": f"🔴 mini heartbeat unknown: {hb['text']}"})
    if hb["ok"] and not hb.get("stopped"):
        flag = cap_flag(heartbeat, issues)
        if flag:
            flags.append(flag)
    for issue in issues:
        names = {n["name"] for n in issue["labels"]["nodes"]}
        label = next((l for l in fd.STATUS_LABELS.values() if l in names), None)
        if not label:
            continue
        counts[label] = counts.get(label, 0) + 1
        age = at - parse_ts(issue["updatedAt"])
        stale = {"factory:needs-human": True, "factory:failed": True, "factory:quota-wait": age > QUOTA_STALE,
                 "factory:building": age > BUILDING_STALE, "factory:pr-open": age > PR_STALE}[label]
        if not stale:
            continue
        comments = sorted(issue.get("comments", {}).get("nodes", []), key=lambda c: c["createdAt"])
        reason = comments[-1]["body"].strip().splitlines()[0][:140] if comments else ""
        flags.append({"kind": label, "issue": issue["identifier"], "url": issue["url"],
                      "text": f"{issue['identifier']} {label.split(':')[1]} ({age_text(age)}): {issue['title'][:80]}"
                              + (f" — {reason}" if reason else "") + f"\n    → {ACTIONS[label]}"})
    return {"at": fd.iso(at), "heartbeat": hb, "counts": counts, "flags": flags, "linear_error": linear_error}


def render(report):
    hb, c = report["heartbeat"], report["counts"]
    busy = ", ".join(f"{n} {k.split(':')[1]}" for k, n in sorted(c.items()))
    if not report["flags"]:
        line = f"🟢 Factory OK · {hb['text']} · " + (busy or "nothing in flight")
        return line + (f"\n  ({report['linear_error']})" if report["linear_error"] else "")
    lines = [f"🏭 Factory: {len(report['flags'])} thing(s) need you" + (f" · in flight: {busy}" if busy else "")]
    lines += ["  " + f["text"] for f in report["flags"]]
    if report["linear_error"]:
        lines.append(f"  ({report['linear_error']})")
    return "\n".join(lines)


def gather():
    key = linear_key()
    issues, err = read_flagged(key)
    return build(read_heartbeat(), issues, err)


# ---------------------------------------------------------------- outputs

def session_id():
    """The hook's session id from its stdin JSON; '' when there is none (run by hand)."""
    try:
        if sys.stdin.isatty():
            return ""
        return str(json.loads(sys.stdin.read() or "{}").get("session_id") or "")
    except (ValueError, OSError):
        return ""


def asked_path(day, sid, cache=CACHE):
    safe = "".join(ch for ch in sid if ch.isalnum() or ch == "-")[:80] or "none"
    return os.path.join(cache, "cap-asked", f"{day}-{safe}")


def mark_asked(day, sid, cache=CACHE):
    if not sid:
        return
    path = asked_path(day, sid, cache)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()


def cmd_hook():
    sid = session_id()
    extra = ""
    try:
        report = gather()
        text = render(report)
        flag = next((f for f in report["flags"] if f["kind"] == "cap"), None)
        if flag:
            extra = "\n\n" + ask_text(flag)
            mark_asked(flag["day"], sid)
    except Exception as exc:   # a status block must never stop a session
        text = f"🏭 Factory status unavailable ({type(exc).__name__})"
    print(json.dumps({"systemMessage": text,
                      "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext":
                                             "## Factory status (alex-factory, YED-564)\n\n" + text + extra}}))
    return 0


def cached_heartbeat(cache=CACHE, at=None, read=read_heartbeat):
    """read_heartbeat, at most once per HEARTBEAT_CACHE: this runs on every prompt, and unauthenticated GitHub
    allows 60 reads an hour."""
    at = at or datetime.now(timezone.utc)
    path = os.path.join(cache, "heartbeat.json")
    try:
        with open(path) as f:
            saved = json.load(f)
        if at - parse_ts(saved["read_at"]) < HEARTBEAT_CACHE:
            return saved["heartbeat"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    hb = read()
    if "error" not in hb:
        os.makedirs(cache, exist_ok=True)
        with open(path, "w") as f:
            json.dump({"read_at": fd.iso(at), "heartbeat": hb}, f)
    return hb


def prompt_check(sid, cache=CACHE, at=None, read=read_heartbeat, flagged=None):
    """The text to add to this prompt, or None. Cheap when nothing is capped: no Linear call."""
    at = at or datetime.now(timezone.utc)
    hb = cached_heartbeat(cache, at, read)
    cap = hb.get("cap") if "error" not in hb else None
    if not cap or cap.get("used", 0) < cap.get("limit", 1) or hb.get("stopped"):
        return None
    if at - parse_ts(hb["at"]) > HEARTBEAT_STALE or os.path.exists(asked_path(cap.get("day"), sid, cache)):
        return None
    issues, err = (flagged or (lambda: read_flagged(linear_key())))()
    flag = None if err else cap_flag(hb, issues)
    if not flag:
        return None
    mark_asked(flag["day"], sid, cache)
    return ask_text(flag)


def cmd_prompt():
    try:
        text = prompt_check(session_id())
    except Exception:   # never block or slow a prompt with an error
        text = None
    if text:
        print(json.dumps({"systemMessage": "🏭 Factory: today's build cap is used up and issues are waiting.",
                          "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}))
    return 0


def last_24h(store_path, at):
    if not os.path.exists(store_path):
        return None
    store = fd.Store(store_path)
    since = fd.iso(at - timedelta(days=1))
    rows = store.db.execute("SELECT state, outcome FROM runs WHERE updated_at >= ?", (since,)).fetchall()
    out = {"runs_touched": len(rows), "merged": sum(1 for r in rows if r["outcome"] == "merged"),
           "closed": sum(1 for r in rows if r["outcome"] == "closed"),
           "attempts": store.db.execute("SELECT COUNT(*) FROM attempts WHERE started_at >= ?", (since,)).fetchone()[0]}
    return out


def post_slack(url, text):
    req = urllib.request.Request(url, data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "factory-report"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status


def cmd_digest(args):
    report = gather()
    report["last_24h"] = last_24h(os.path.join(fd.factory_dir(), "runs.sqlite"), parse_ts(report["at"]))
    text = render(report)
    d = report["last_24h"]
    if d:
        text += (f"\n  Last 24 h: {d['attempts']} build attempt(s), {d['merged']} merged, {d['closed']} closed "
                 f"unmerged, {d['runs_touched']} run(s) moved.")
    report["text"] = text
    if "--out" in args:
        out = args[args.index("--out") + 1]
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        with open(out, "w") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
    print(text)
    if "--no-slack" in args:
        return 0
    url = fd.read_env_file(RUNNER_ENV, ("SLACK_WEBHOOK_URL",)).get("SLACK_WEBHOOK_URL")
    if not url:
        print("factory-report: no SLACK_WEBHOOK_URL in the runner .env")
        return 7
    try:
        post_slack(url, "*Factory, 05:30*\n" + text)
    except (urllib.error.URLError, OSError) as exc:
        print(f"factory-report: Slack post failed: {type(exc).__name__}")
        return 12
    return 0


# ---------------------------------------------------------------- selftest

def selftest():
    failed, n = [0], [0]

    def check(name, cond, detail=""):
        n[0] += 1
        if not cond:
            failed[0] += 1
            print(f"  FAIL {name} {detail}")

    t = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    ago = lambda **kw: fd.iso(t - timedelta(**kw))   # noqa: E731

    def issue(key, label, **age):
        return {"identifier": key, "title": "Do a thing", "url": "https://linear.app/x/" + key, "updatedAt": ago(**age),
                "labels": {"nodes": [{"name": label}, {"name": "Track: Shared"}]},
                "comments": {"nodes": [{"body": "older", "createdAt": ago(days=9)},
                                       {"body": "Builder refused: path denied\nmore", "createdAt": ago(hours=1)}]}}

    fresh = {"at": ago(minutes=12), "stopped": False}
    r = build(fresh, [issue("YED-1", "factory:pr-open", hours=5), issue("YED-2", "factory:building", minutes=30)], None, t)
    out = render(r)
    check("healthy: one line", not r["flags"] and out.count("\n") == 0 and "🟢" in out and "12 min ago" in out, out)
    check("healthy: counts in flight", "1 building" in out and "1 pr-open" in out, out)

    r = build({"at": ago(hours=3)}, [], None, t)
    check("stale heartbeat flagged red", r["flags"] and "🔴 mini silent for 3 h" in render(r), render(r))
    r = build({"error": "heartbeat not set up yet"}, [], None, t)
    check("missing heartbeat flagged", "heartbeat unknown: heartbeat not set up yet" in render(r), render(r))
    r = build(dict(fresh, stopped=True), [], None, t)
    check("STOP shown", "paused" in render(r), render(r))

    r = build(fresh, [issue("YED-3", "factory:needs-human", minutes=5), issue("YED-4", "factory:failed", days=1),
                      issue("YED-5", "factory:quota-wait", hours=2), issue("YED-6", "factory:quota-wait", hours=30),
                      issue("YED-7", "factory:building", hours=3), issue("YED-8", "factory:pr-open", days=4)], None, t)
    keys = [f.get("issue") for f in r["flags"]]
    check("flags: needs-human, failed, old quota, slow build, old PR", keys == ["YED-3", "YED-4", "YED-6", "YED-7", "YED-8"],
          keys)
    out = render(r)
    check("flags: latest comment is the reason", "— Builder refused: path denied" in out and "more" not in out, out)
    check("flags: each has its action", out.count("→") == 5, out)
    r = build(fresh, [], "no LINEAR_API_KEY, so factory issues aren't shown", t)
    check("no key: still healthy line, says why", "🟢" in render(r) and "no LINEAR_API_KEY" in render(r), render(r))

    # Cap: asks only when the cap is used up and something waits.
    capped = dict(fresh, cap={"day": "2026-12-28", "used": 8, "limit": 8})
    trig = lambda k: {"identifier": k, "title": "t", "url": "u", "updatedAt": ago(minutes=5),   # noqa: E731
                      "labels": {"nodes": [{"name": "factory:build"}]}, "comments": {"nodes": []}}
    r = build(capped, [trig("YED-20"), issue("YED-21", "factory:building", minutes=20)], None, t)
    cf = [f for f in r["flags"] if f["kind"] == "cap"]
    check("cap: flagged with waiting count", cf and cf[0]["waiting"] == 2 and "raise-cap 2" in cf[0]["text"], r["flags"])
    check("cap: not flagged with room left", not [f for f in build(dict(fresh, cap={"day": "d", "used": 7, "limit": 8}),
                                                   [trig("YED-20")], None, t)["flags"]])
    check("cap: not flagged when nothing waits", not build(capped, [issue("YED-1", "factory:pr-open", hours=1)],
                                                         None, t)["flags"])
    check("cap: a triggered issue already in pr-open isn't waiting",
          waiting_count([{"labels": {"nodes": [{"name": "factory:build"}, {"name": "factory:pr-open"}]}}]) == 0)
    check("cap: a revise waiting on its open PR counts",
          waiting_count([{"labels": {"nodes": [{"name": "factory:revise"}, {"name": "factory:pr-open"}]}}]) == 1)
    check("cap: not flagged when paused", not [f for f in build(dict(capped, stopped=True), [trig("YED-20")], None,
                                                              t)["flags"] if f["kind"] == "cap"])
    import tempfile
    with tempfile.TemporaryDirectory() as cdir:
        reads = []
        rd = lambda: reads.append(1) or capped   # noqa: E731
        fl = lambda: ([trig("YED-20")], None)    # noqa: E731
        first = prompt_check("s1", cdir, t, rd, fl)
        check("prompt: asks once", first and "raise-cap 1" in first, first)
        check("prompt: not again in the same session", prompt_check("s1", cdir, t, rd, fl) is None)
        check("prompt: a new session asks", prompt_check("s2", cdir, t, rd, fl) is not None)
        check("prompt: heartbeat read once per 5 min", len(reads) == 1, reads)
        quiet = lambda: (_ for _ in ()).throw(AssertionError("Linear read with room left"))   # noqa: E731
        roomy = lambda: dict(fresh, cap={"day": "d", "used": 3, "limit": 8})                 # noqa: E731
        check("prompt: room left is silent, no Linear call",
              prompt_check("s3", cdir + "/x", t, roomy, quiet) is None)
        old = lambda: dict(capped, at=ago(hours=3))   # noqa: E731
        check("prompt: stale heartbeat is silent", prompt_check("s4", cdir + "/y", t, old, fl) is None)
        check("prompt: Linear error is silent",
              prompt_check("s5", cdir + "/z", t, rd, lambda: ([], "Linear unreadable")) is None)

    body = fd.heartbeat_body({"at": ago(minutes=1), "stopped": False, "open": {}})
    check("heartbeat body round-trips", heartbeat_from_body(body)["at"] == ago(minutes=1))
    check("garbage body is None", heartbeat_from_body("hello") is None and heartbeat_from_body("```json\n[1]\n```") is None)

    saved = fd.REPOS[fd.DEFAULT_REPO].get("heartbeat_issue")
    try:
        fd.REPOS[fd.DEFAULT_REPO]["heartbeat_issue"] = 9
        hb = read_heartbeat(lambda url: {"body": body})
        check("read_heartbeat parses", hb.get("at") == ago(minutes=1), hb)

        def down(url):
            raise urllib.error.URLError("offline")
        check("read_heartbeat offline is an error, not a crash", "GitHub unreadable" in read_heartbeat(down)["error"])
        check("read_heartbeat empty body", read_heartbeat(lambda url: {"body": None})["error"] == "no heartbeat written yet")
        fd.REPOS[fd.DEFAULT_REPO]["heartbeat_issue"] = None
        check("read_heartbeat not set up", read_heartbeat(lambda url: {})["error"] == "heartbeat not set up yet")
    finally:
        fd.REPOS[fd.DEFAULT_REPO]["heartbeat_issue"] = saved

    got = read_flagged("k", gql=lambda q, v: {"issues": {"nodes": [issue("YED-9", "factory:failed", hours=1)]}})
    check("read_flagged passes nodes", got[1] is None and got[0][0]["identifier"] == "YED-9", got)

    def bad(q, v):
        raise fd.Retry("Linear HTTP 500")
    check("read_flagged error is reported", read_flagged("k", gql=bad)[1].startswith("Linear unreadable"))
    check("read_flagged without key", "no LINEAR_API_KEY" in read_flagged(None)[1])

    print(f"factory_report selftest: {'FAILED ' + str(failed[0]) if failed[0] else 'passed'} ({n[0]} cases)")
    return 1 if failed[0] else 0


def main():
    args = sys.argv[1:]
    if args == ["--selftest"]:
        return selftest()
    if args == ["hook"]:
        return cmd_hook()
    if args == ["prompt"]:
        return cmd_prompt()
    if args == ["text"]:
        print(render(gather()))
        return 0
    if args[:1] == ["digest"]:
        return cmd_digest(args[1:])
    print(__doc__.split("Usage:")[1].split("Python 3.9")[0].rstrip())
    return 2


if __name__ == "__main__":
    sys.exit(main())
