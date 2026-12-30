#!/usr/bin/env python3
"""factory_dispatch: turn a Linear `factory:build` issue into a PR, on the mini, as Alex (YED-564, M3).

One tick, every 10 minutes from launchd (ESEP run-job.sh `build-dispatch`):

  1. Take the dispatcher lock; stop quietly if another tick holds it.
  2. Stop if the kill switch file exists (esep-private/factory/STOP).
  3. Reconcile every unfinished run (design doc §3), then pick up at most one new
     issue. At most one build attempt runs per tick.

The builder is factory-build, run as claugemdex through sudo with only the
Claude token. Everything that holds a GitHub or Linear token happens here, and
nothing here executes what the builder wrote: build_manifest.apply checks its
edits as hostile data, and the commit is made with the GitHub Git Data API.

Recovery rule: a run's state is written to SQLite before each external write
and every external write is idempotent (deterministic commit, create-only ref,
PR looked up by head across all states, Linear comments with a fixed ID). A
lookup error means "unknown, retry next tick", never "absent".

Learning capture (§6): the brief, each attempt with its outcome and usage, the
checker's refusal, and when the PR closes, the diff between what the builder
proposed and what was merged.

Usage:
  factory_dispatch.py tick            one tick (launchd)
  factory_dispatch.py status          runs that need attention, from SQLite
  factory_dispatch.py setup-labels    create the factory:* labels in Linear (once)
  factory_dispatch.py raise-cap N [NOTE]  raise today's build cap by N, until local midnight. Run only on
                                      Alex's explicit yes (the session hook asks him; see factory_report.py)
  factory_dispatch.py --selftest      offline: fake GitHub, Linear and builder, real git and SQLite

Python 3.9 compatible, stdlib only. Never prints a token.
"""
import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_manifest  # noqa: E402

PRIVATE = os.path.expanduser(os.environ.get("ESEP_PRIVATE") or "~/Developer/esep-private")
RUNS_ROOT = "/Users/claugemdex/runs"
BUILDER_CMD = ["sudo", "-H", "-n", "-u", "claugemdex", "/usr/local/factory/bin/factory-build"]

MAX_ATTEMPTS = 3
DAILY_CAP = 8                 # attempts started per local day (the mini's midnight), counted in SQLite so a
                              # restart can't reset it. Alex can raise it for the rest of the day: raise-cap.
MAX_RAISE = 20                # the most one raise-cap call adds
MAX_TURNS = 40
QUOTA_WAIT = timedelta(hours=1)
BUILDER_TIMEOUT_S = 50 * 60   # the wrapper's own limit is 45 min
MAX_EDIT_DIFF = 200_000
MAX_BRIEF = 20_000            # the wrapper refuses longer briefs
MAX_RETRIES = 36              # ticks in a row a run may fail to move (~6 h) before it goes to needs_human
HEARTBEAT_EVERY = timedelta(minutes=25)   # the cloud check alerts at 2 h; one edit per ~30 min is plenty

# Per-repo settings. Changing one is a reviewed PR, like any other rule here.
REPOS = {
    "esep": {
        "github": "AlexYedi/Empire_State_Events_Pipeline_Take_3",
        "team": "YED",
        "base": "main",
        # ESEP's code lives in .claude/scripts; its other .claude folders stay closed.
        "allow_claude": [".claude/scripts/**"],
        # Privacy guards and data contracts (ESEP CLAUDE.md, rule 1): never edited by a build.
        "extra_deny": [
            ".claude/scripts/*pii*", ".claude/scripts/spine_client.py", ".claude/scripts/spine_write.py",
            ".claude/scripts/*_write*.py", ".claude/scripts/spine_boundary.py", ".claude/scripts/inbox_boundary.py",
            ".claude/scripts/output_checks.py", ".claude/scripts/vault.py", ".claude/scripts/*gate*",
            ".claude/scripts/lint_*", ".claude/scripts/check_*", ".claude/scripts/notion_*",
            ".claude/scripts/test_*boundary*", ".claude/scripts/test_*pii*", ".claude/scripts/*boundary*",
            ".claude/scripts/*auth*", ".claude/scripts/slack_*", ".claude/scripts/email_channel.py",
            "**/*pii*", "**/*allowlist*", "**/*denylist*",
            "supabase/**", "**/*.sql", "ops/mini-runner/run-job.sh", "ops/mini-runner/*.plist",
        ],
        # The GitHub issue whose body the mini rewrites as its heartbeat (design §4). None = heartbeat off.
        "heartbeat_issue": 541,
    },
}
DEFAULT_REPO = "esep"

LABEL_TRIGGER = "factory:build"
LABEL_CANCEL = "factory:cancel"
STATUS_LABELS = {
    "building": "factory:building",
    "quota_wait": "factory:quota-wait",
    "pr_open": "factory:pr-open",
    "needs_human": "factory:needs-human",
    "failed": "factory:failed",
}
ALL_LABELS = [LABEL_TRIGGER, LABEL_CANCEL] + list(STATUS_LABELS.values())

ACTIVE = ("claimed", "building", "quota_wait", "validated", "committed", "pushed", "pr_open")
TERMINAL = ("done", "failed", "needs_human", "canceled")
PRE_PUSH = ("claimed", "building", "quota_wait", "validated")   # cancellable: no branch can exist yet

AGENT_NAME = "alexyedi-agent"
AGENT_EMAIL = "356495641+alexyedi-agent@users.noreply.github.com"

BRIEF_HEADING = re.compile(r"^##\s+Build brief\s*$", re.I | re.M)
BRIEF_PARTS = [
    ("change", re.compile(r"^\s*(?:[-*]\s*)?(?:#+\s*)?\**\s*(?:change|what)\s*\**\s*[:\n]", re.I | re.M),
     "what should change"),
    ("verify", re.compile(r"^\s*(?:[-*]\s*)?(?:#+\s*)?\**\s*(?:verify|test|check)\s*\**\s*[:\n]", re.I | re.M),
     "how to verify it (a test, selftest or command that proves it works)"),
    ("where", re.compile(r"^\s*(?:[-*]\s*)?(?:#+\s*)?\**\s*(?:where|files?)\s*\**\s*[:\n]", re.I | re.M),
     "where in the code (the file or module to start from)"),
]


class Retry(Exception):
    """A lookup or write failed in a way that means "unknown": try again next tick."""


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def local_day(at=None):
    """The cap's day: the mini's local date, and that midnight in UTC. A raise lasts until the next midnight."""
    local = (at or now()).astimezone()
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return local.strftime("%Y-%m-%d"), start.astimezone(timezone.utc)


def ulid():
    """26-char Crockford base32: 48 bits of milliseconds, 80 random bits. Sorts by creation time."""
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    value = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    return "".join(alphabet[(value >> (5 * i)) & 31] for i in reversed(range(26)))


def comment_id(run_id, kind):
    """Linear accepts a client ID with the v4 shape; the same run and kind always give the same ID."""
    return str(uuid.UUID(bytes=hashlib.sha256(f"{run_id}:{kind}".encode()).digest()[:16], version=4))


def read_env_file(path, names):
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k in names:
                    out[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- brief

def extract_brief(description):
    """The `## Build brief` section only, up to the next heading of level 1 or 2. None if absent."""
    if not description:
        return None
    m = BRIEF_HEADING.search(description)
    if not m:
        return None
    rest = description[m.end():]
    nxt = re.search(r"^#{1,2}\s", rest, re.M)
    brief = (rest[:nxt.start()] if nxt else rest).strip()
    return brief or None


def check_brief(brief):
    """Return None if the brief says what, how to verify and where; else one specific question."""
    if brief is None:
        return ("This issue has no `## Build brief` section, so the factory can't build it. Add one with three "
                "lines, `Change:`, `Verify:` and `Where:`, then add `factory:build` again.")
    if len(brief) > MAX_BRIEF:
        return f"The build brief is over {MAX_BRIEF:,} characters. Shorten it, then add `factory:build` again."
    missing = [desc for _, pattern, desc in BRIEF_PARTS if not pattern.search(brief)]
    if not missing:
        return None
    return ("The build brief doesn't say " + " or ".join(missing) + ". Add a line for it (`Change:`, `Verify:`, "
            "`Where:`), then add `factory:build` again. No build attempt was used.")


# ---------------------------------------------------------------- clients

class GitHub:
    """The GitHub calls the dispatcher makes, as alexyedi-agent. Every error that isn't a clear answer raises Retry."""

    def __init__(self, repo, token):
        self.repo, self.token = repo, token

    def _call(self, method, path, body=None, accept="application/vnd.github+json", ok=(200, 201)):
        url = f"https://api.github.com/repos/{self.repo}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Accept": accept, "Authorization": f"Bearer {self.token}", "User-Agent": "factory-dispatch",
            "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return r.status, (raw.decode("utf-8") if accept.endswith("diff") else json.loads(raw or b"null"))
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read() or b"null")
            except ValueError:
                detail = None
            return e.code, detail
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise Retry(f"GitHub {method} {path}: {type(e).__name__}")

    def base_sha(self, branch):
        code, body = self._call("GET", f"/git/ref/heads/{branch}")
        if code != 200:
            raise Retry(f"GitHub base ref {branch}: HTTP {code}")
        return body["object"]["sha"]

    def commit_tree(self, sha):
        code, body = self._call("GET", f"/git/commits/{sha}")
        if code != 200:
            raise Retry(f"GitHub commit {sha[:7]}: HTTP {code}")
        return body["tree"]["sha"]

    def make_commit(self, base_sha, base_tree, entries, message, date):
        """Tree on the base tree, then a commit with fixed author and committer dates: the same inputs give the
        same SHA, so redoing this after a crash can't produce a second, different commit."""
        code, tree = self._call("POST", "/git/trees", {"base_tree": base_tree, "tree": entries})
        if code != 201:
            raise Retry(f"GitHub create tree: HTTP {code}")
        who = {"name": AGENT_NAME, "email": AGENT_EMAIL, "date": date}
        code, commit = self._call("POST", "/git/commits", {
            "message": message, "tree": tree["sha"], "parents": [base_sha], "author": who, "committer": who})
        if code != 201:
            raise Retry(f"GitHub create commit: HTTP {code}")
        return commit["sha"]

    def ref_sha(self, branch):
        """The branch's SHA, or None only when GitHub says 404. Anything else is unknown."""
        code, body = self._call("GET", f"/git/ref/heads/{branch}")
        if code == 404:
            return None
        if code != 200 or not isinstance(body, dict) or body.get("ref") != f"refs/heads/{branch}":
            raise Retry(f"GitHub ref lookup {branch}: HTTP {code}")
        return body["object"]["sha"]

    def create_ref(self, branch, sha):
        """Create-only. Returns False when the ref already exists (the caller then looks it up)."""
        code, _ = self._call("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})
        if code == 201:
            return True
        if code == 422:
            return False
        raise Retry(f"GitHub create ref: HTTP {code}")

    def delete_ref(self, branch):
        """Delete a branch. Already gone (404/422) counts as done, so a redo after a crash is harmless."""
        code, _ = self._call("DELETE", f"/git/refs/heads/{branch}", ok=(204,))
        if code in (204, 404, 422):
            return
        raise Retry(f"GitHub delete ref {branch}: HTTP {code}")

    def set_issue_body(self, number, body):
        code, _ = self._call("PATCH", f"/issues/{number}", {"body": body})
        if code != 200:
            raise Retry(f"GitHub issue #{number} edit: HTTP {code}")

    def find_pr(self, branch):
        owner = self.repo.split("/")[0]
        code, body = self._call("GET", f"/pulls?state=all&head={owner}:{branch}&per_page=10")
        if code != 200 or not isinstance(body, list):
            raise Retry(f"GitHub PR lookup: HTTP {code}")
        exact = [p for p in body if p.get("head", {}).get("ref") == branch]
        return exact[0] if exact else None

    def create_pr(self, branch, base, title, body):
        code, pr = self._call("POST", "/pulls", {"head": branch, "base": base, "title": title, "body": body})
        if code != 201:
            raise Retry(f"GitHub create PR: HTTP {code}")
        return pr

    def get_pr(self, number):
        code, pr = self._call("GET", f"/pulls/{number}")
        if code != 200:
            raise Retry(f"GitHub PR #{number}: HTTP {code}")
        return pr

    def compare_diff(self, base, head):
        code, text = self._call("GET", f"/compare/{base}...{head}", accept="application/vnd.github.diff")
        if code != 200:
            raise Retry(f"GitHub compare: HTTP {code}")
        return text

    def check_runs(self, sha):
        code, body = self._call("GET", f"/commits/{sha}/check-runs?per_page=100")
        if code != 200:
            raise Retry(f"GitHub check runs: HTTP {code}")
        return {c["name"]: c.get("conclusion") for c in body.get("check_runs", [])}


class Linear:
    URL = "https://api.linear.app/graphql"

    def __init__(self, key):
        self.key = key

    def _gql(self, query, variables):
        data = json.dumps({"query": query, "variables": variables}).encode()
        req = urllib.request.Request(self.URL, data=data, headers={
            "Content-Type": "application/json", "Authorization": self.key, "User-Agent": "factory-dispatch"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out = json.load(r)
        except urllib.error.HTTPError as e:
            try:
                out = json.loads(e.read() or b"null") or {}
            except ValueError:
                raise Retry(f"Linear HTTP {e.code}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise Retry(f"Linear: {type(e).__name__}")
        return out

    def _data(self, query, variables):
        out = self._gql(query, variables)
        if out.get("errors") or not out.get("data"):
            raise Retry(f"Linear error: {str(out.get('errors'))[:200]}")
        return out["data"]

    ISSUE_FIELDS = "id identifier title description state { type } labels { nodes { id name } }"

    def labels(self, team):
        q = ("query($t: String!) { issueLabels(first: 100, filter: {name: {startsWith: \"factory:\"}, "
             "or: [{team: {key: {eq: $t}}}, {team: {null: true}}]}) { nodes { id name } } }")
        return {n["name"]: n["id"] for n in self._data(q, {"t": team})["issueLabels"]["nodes"]}

    def create_label(self, team_key, name):
        team = self._data("query($k: String!) { teams(filter: {key: {eq: $k}}) { nodes { id } } }",
                          {"k": team_key})["teams"]["nodes"][0]["id"]
        self._data("mutation($i: IssueLabelCreateInput!) { issueLabelCreate(input: $i) { success } }",
                   {"i": {"name": name, "teamId": team, "color": "#6B7280"}})

    def triggered(self, team):
        q = ("query($t: String!, $l: String!) { issues(first: 20, filter: {team: {key: {eq: $t}}, "
             "labels: {name: {eq: $l}}}) { nodes { " + self.ISSUE_FIELDS + " } } }")
        return self._data(q, {"t": team, "l": LABEL_TRIGGER})["issues"]["nodes"]

    def issue(self, issue_id):
        q = "query($id: String!) { issue(id: $id) { " + self.ISSUE_FIELDS + " } }"
        return self._data(q, {"id": issue_id})["issue"]

    def add_label(self, issue_id, label_id):
        self._data("mutation($i: String!, $l: String!) { issueAddLabel(id: $i, labelId: $l) { success } }",
                   {"i": issue_id, "l": label_id})

    def remove_label(self, issue_id, label_id):
        self._data("mutation($i: String!, $l: String!) { issueRemoveLabel(id: $i, labelId: $l) { success } }",
                   {"i": issue_id, "l": label_id})

    def comment(self, issue_id, cid, body):
        """Post once. A second post with the same ID is refused by Linear as a conflict, which means done."""
        out = self._gql("mutation($i: CommentCreateInput!) { commentCreate(input: $i) { success } }",
                        {"i": {"id": cid, "issueId": issue_id, "body": body}})
        if (out.get("data") or {}).get("commentCreate", {}).get("success"):
            return
        if "conflict on insert" in json.dumps(out.get("errors") or "").lower():
            return
        raise Retry(f"Linear comment: {str(out.get('errors'))[:200]}")


# ---------------------------------------------------------------- state

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, repo TEXT NOT NULL, issue_id TEXT NOT NULL, issue_key TEXT NOT NULL,
  title TEXT NOT NULL, brief TEXT, state TEXT NOT NULL, reason TEXT,
  label_acked INTEGER NOT NULL DEFAULT 0, base_sha TEXT, manifest TEXT, summary TEXT, stats TEXT,
  expected_sha TEXT, commit_date TEXT, branch TEXT, pr_number INTEGER, pr_url TEXT, retry_at TEXT,
  outcome TEXT, edit_diff TEXT, final_checks TEXT, pr_commits INTEGER, retries INTEGER NOT NULL DEFAULT 0, pending TEXT,
  notified TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
  run_id TEXT NOT NULL, n INTEGER NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
  outcome TEXT, reason TEXT, usage TEXT, PRIMARY KEY (run_id, n));
CREATE INDEX IF NOT EXISTS runs_issue ON runs(issue_id, state);
CREATE TABLE IF NOT EXISTS cap_raises (
  day TEXT NOT NULL, extra INTEGER NOT NULL, at TEXT NOT NULL, note TEXT);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def insert_run(self, **cols):
        cols.setdefault("created_at", iso(now()))
        cols.setdefault("updated_at", cols["created_at"])
        keys = ",".join(cols)
        self.db.execute(f"INSERT INTO runs ({keys}) VALUES ({','.join('?' * len(cols))})", list(cols.values()))

    def update(self, run_id, **cols):
        cols["updated_at"] = iso(now())
        sets = ",".join(f"{k}=?" for k in cols)
        self.db.execute(f"UPDATE runs SET {sets} WHERE run_id=?", list(cols.values()) + [run_id])

    def run(self, run_id):
        return self.db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()

    def active(self):
        marks = ",".join("?" * len(ACTIVE))
        return self.db.execute(f"SELECT * FROM runs WHERE state IN ({marks}) ORDER BY run_id", ACTIVE).fetchall()

    def active_for(self, issue_id):
        marks = ",".join("?" * len(ACTIVE))
        return self.db.execute(f"SELECT * FROM runs WHERE issue_id=? AND state IN ({marks})",
                               (issue_id,) + ACTIVE).fetchone()

    def attempts(self, run_id, counted_only=True):
        q = "SELECT COUNT(*) FROM attempts WHERE run_id=?"
        if counted_only:
            q += " AND (outcome IS NULL OR outcome NOT IN ('quota', 'busy'))"
        return self.db.execute(q, (run_id,)).fetchone()[0]

    def next_attempt_n(self, run_id):
        return self.db.execute("SELECT COALESCE(MAX(n), 0) + 1 FROM attempts WHERE run_id=?", (run_id,)).fetchone()[0]

    def started_today(self, at=None):
        since = iso(local_day(at)[1])
        return self.db.execute("SELECT COUNT(*) FROM attempts WHERE started_at >= ? AND outcome IS NOT 'busy'",
                               (since,)).fetchone()[0]

    def cap_today(self, at=None):
        """DAILY_CAP plus whatever Alex raised it by today. Raises from earlier days never count."""
        extra = self.db.execute("SELECT COALESCE(SUM(extra), 0) FROM cap_raises WHERE day=?",
                                (local_day(at)[0],)).fetchone()[0]
        return DAILY_CAP + extra

    def raise_cap(self, extra, note=None, at=None):
        self.db.execute("INSERT INTO cap_raises (day, extra, at, note) VALUES (?,?,?,?)",
                        (local_day(at)[0], extra, iso(at or now()), note))
        return self.cap_today(at)

    def start_attempt(self, run_id, n):
        self.db.execute("INSERT OR REPLACE INTO attempts (run_id, n, started_at) VALUES (?,?,?)",
                        (run_id, n, iso(now())))

    def end_attempt(self, run_id, n, outcome, reason=None, usage=None):
        self.db.execute("UPDATE attempts SET ended_at=?, outcome=?, reason=?, usage=? WHERE run_id=? AND n=?",
                        (iso(now()), outcome, reason, json.dumps(usage) if usage else None, run_id, n))

    def mark_notified(self, run_id, kind):
        row = self.run(run_id)
        kinds = json.loads(row["notified"])
        if kind not in kinds:
            kinds.append(kind)
            self.update(run_id, notified=json.dumps(kinds))


# ---------------------------------------------------------------- export

GIT_ENV = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}


def git(mirror, *args, input=None):
    proc = subprocess.run(["git", "-C", mirror, "-c", "core.hooksPath=/dev/null", *args], input=input,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=GIT_ENV)
    if proc.returncode != 0:
        raise Retry(f"git {args[0]}: {proc.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return proc.stdout


def ensure_commit(mirror, url, sha):
    """The bare mirror has `sha`, fetching once if it doesn't. A public repo: no token is used."""
    if not os.path.isdir(mirror):
        os.makedirs(os.path.dirname(mirror), exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--bare", url, mirror], check=False, env=GIT_ENV,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        git(mirror, "cat-file", "-e", f"{sha}^{{commit}}")
        return
    except Retry:
        pass
    git(mirror, "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/heads/*")
    git(mirror, "cat-file", "-e", f"{sha}^{{commit}}")


def tree_entries(mirror, sha):
    """{path: mode} for every blob at `sha`. Symlinks (120000) and submodules (160000) are left out."""
    out = git(mirror, "ls-tree", "-r", "-z", "--full-tree", sha)
    entries = {}
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        if b"\n" in path:
            raise ValueError("a path in the tree contains a newline")
        mode, kind, _ = meta.decode().split(" ")
        if kind == "blob" and mode in ("100644", "100755"):
            entries[path.decode("utf-8", "surrogateescape")] = mode
    return entries


def export_tree(mirror, sha, dest):
    """Write the tree at `sha` into `dest`: plain files 644, dirs 755, no .git, no links. Returns {path: mode}."""
    if os.path.lexists(dest):
        shutil.rmtree(dest)
    os.makedirs(dest, mode=0o755)
    os.chmod(dest, 0o755)
    entries = tree_entries(mirror, sha)
    paths = sorted(entries)
    batch = git(mirror, "cat-file", "--batch",
                input="".join(f"{sha}:{p}\n" for p in paths).encode("utf-8", "surrogateescape"))
    pos = 0
    for path in paths:
        nl = batch.index(b"\n", pos)
        header = batch[pos:nl].split(b" ")
        if len(header) != 3 or header[1] != b"blob":
            raise ValueError(f"unexpected git output for {path!r}")
        size = int(header[2])
        data = batch[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
        parts = path.split("/")
        if any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts):
            continue
        full = os.path.join(dest, *parts)
        parent = os.path.dirname(full)
        os.makedirs(parent, mode=0o755, exist_ok=True)
        fd = os.open(full, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        os.fchmod(fd, 0o644)   # whatever the umask: the builder reads these as another user
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    for root, dirs, _ in os.walk(dest):
        for d in dirs:
            os.chmod(os.path.join(root, d), 0o755)
    return entries


# ---------------------------------------------------------------- dispatcher

class Dispatcher:
    def __init__(self, store, gh, linear, builder, cfg, repo_name, claude_token, runs_root, mirror, log=print):
        self.store, self.gh, self.linear, self.builder = store, gh, linear, builder
        self.cfg, self.repo_name, self.claude_token = cfg, repo_name, claude_token
        self.runs_root, self.mirror, self.log = runs_root, mirror, log
        self.label_ids = {}
        self.built_this_tick = False

    # ---- labels and comments

    def load_labels(self):
        self.label_ids = self.linear.labels(self.cfg["team"])
        missing = [n for n in ALL_LABELS if n not in self.label_ids]
        if missing:
            raise Retry("Linear labels missing (run setup-labels): " + ", ".join(missing))

    def set_status(self, issue, state):
        """Mirror the run state onto the issue: exactly one factory status label, or none when done/canceled."""
        want = STATUS_LABELS.get("building" if state in ("claimed", "validated", "committed", "pushed") else state)
        have = {n["name"] for n in issue["labels"]["nodes"]}
        if want and want not in have:
            self.linear.add_label(issue["id"], self.label_ids[want])
        for name in STATUS_LABELS.values():
            if name != want and name in have:
                self.linear.remove_label(issue["id"], self.label_ids[name])

    def notify(self, run, kind, body):
        if kind in json.loads(run["notified"]):
            return
        self.linear.comment(run["issue_id"], comment_id(run["run_id"], kind), body)
        self.store.mark_notified(run["run_id"], kind)

    def finish(self, run, state, reason, issue=None, kind=None, body=None):
        """Save the new state together with what Linear must be told, then tell it. If Linear fails, the
        pending note stays and every tick retries it (flush_pending), terminal run or not; the step that
        led here is never redone."""
        self.store.update(run["run_id"], state=state, reason=reason,
                          pending=json.dumps({"state": state, "kind": kind, "body": body}))
        self.flush(self.store.run(run["run_id"]), issue)
        self.log(f"{run['issue_key']} {run['run_id']}: {state}" + (f" ({reason})" if reason else ""))

    # ---- tick

    def tick(self):
        self.load_labels()
        self.flush_pending()
        for run in self.store.active():
            self.guarded(run)
        self.pick_up()

    def flush(self, run, issue=None):
        note = json.loads(run["pending"])
        issue = issue or self.linear.issue(run["issue_id"])
        self.set_status(issue, note["state"])
        if note["kind"]:
            self.notify(run, note["kind"], note["body"])
        self.store.update(run["run_id"], pending=None)

    def flush_pending(self):
        for run in self.store.db.execute("SELECT * FROM runs WHERE pending IS NOT NULL").fetchall():
            try:
                self.flush(run)
            except Exception as exc:
                self.log(f"{run['issue_key']} {run['run_id']}: Linear update pending: {type(exc).__name__}")

    def guarded(self, run):
        """Advance one run. Any failure is counted against that run only, so one bad run never stalls the
        rest; a run stuck for MAX_RETRIES ticks in a row goes to needs_human."""
        try:
            self.advance(run)
            if self.store.run(run["run_id"])["retries"]:
                self.store.db.execute("UPDATE runs SET retries=0 WHERE run_id=?", (run["run_id"],))
            return
        except Retry as exc:
            why = str(exc)
        except Exception as exc:   # a bug or an odd tree: recorded, never fatal to the tick
            why = f"{type(exc).__name__}: {str(exc)[:200]}"
        self.store.db.execute("UPDATE runs SET retries=retries+1 WHERE run_id=?", (run["run_id"],))
        row = self.store.run(run["run_id"])
        self.log(f"{row['issue_key']} {row['run_id']}: retry {row['retries']} next tick: {why}")
        if row["retries"] >= MAX_RETRIES and row["state"] not in TERMINAL:
            try:
                self.finish(row, "needs_human", f"stuck in {row['state']}: {why}"[:300], kind="stuck",
                            body=f"Run `{row['run_id']}` has been stuck in `{row['state']}` for "
                                 f"{MAX_RETRIES} ticks. Last error: {why}\n\nNothing more will be tried. "
                                 "Check it with `factory_dispatch.py status`.")
            except Exception as exc:
                self.log(f"{row['issue_key']} {row['run_id']}: could not escalate: {type(exc).__name__}")

    def pick_up(self):
        for issue in self.linear.triggered(self.cfg["team"]):
            if issue["state"]["type"] in ("completed", "canceled"):
                continue
            active = self.store.active_for(issue["id"])
            if active:
                if not active["label_acked"]:
                    continue   # still our own trigger: the run removes it
                # Re-applied during a run: leave the label for later and say so once.
                self.notify(active, "deferred", f"`factory:build` was added again while run `{active['run_id']}` is "
                            "still going. It's left in place and starts a new run when this one finishes.")
                continue
            brief = extract_brief(issue["description"])
            question = check_brief(brief)
            if question:
                # Asked already about this exact brief (a crash before the trigger came off): finish that one.
                seen = self.store.db.execute("SELECT run_id FROM runs WHERE issue_id=? AND reason='brief check' "
                                             "AND brief IS ?", (issue["id"], brief)).fetchone()
                if seen:
                    self.brief_question(issue, self.store.run(seen["run_id"]), question)
                    continue
            run_id = ulid()
            title = (issue["title"] or "").strip()[:300] or issue["identifier"]
            self.store.insert_run(run_id=run_id, repo=self.repo_name, issue_id=issue["id"],
                                  issue_key=issue["identifier"], title=title, brief=brief,
                                  state="needs_human" if question else "claimed",
                                  reason="brief check" if question else None)
            run = self.store.run(run_id)
            if question:
                self.brief_question(issue, run, question)
                continue
            self.log(f"{issue['identifier']} {run_id}: claimed")
            self.guarded(run)
            if self.built_this_tick:
                return

    def brief_question(self, issue, run, question):
        """No attempt used. The comment goes first; the trigger comes off last, so a crash repeats nothing."""
        self.notify(run, "brief", question)
        self.set_status(issue, "needs_human")
        self.linear.remove_label(issue["id"], self.label_ids[LABEL_TRIGGER])
        self.store.update(run["run_id"], label_acked=1)
        self.log(f"{issue['identifier']} {run['run_id']}: needs_human (brief check)")

    def advance(self, run):
        """Drive one run forward as far as it can go this tick. Each step re-reads the row."""
        run_id = run["run_id"]
        for _ in range(10):
            run = self.store.run(run_id)
            state = run["state"]
            if state in TERMINAL:
                return
            if state in PRE_PUSH:
                issue = self.linear.issue(run["issue_id"])
                names = {n["name"] for n in issue["labels"]["nodes"]}
                if issue["state"]["type"] in ("completed", "canceled") or LABEL_CANCEL in names:
                    self.finish(run, "canceled", "issue closed or factory:cancel", issue, "canceled",
                                f"Run `{run_id}` stopped: the issue was closed or labelled `factory:cancel`.")
                    self.cleanup(run_id)
                    return
            step = getattr(self, "step_" + state)
            if step(run) is False:
                return

    # ---- steps: each returns False to stop for this tick

    def step_claimed(self, run):
        if not run["label_acked"]:
            issue = self.linear.issue(run["issue_id"])
            if LABEL_TRIGGER in {n["name"] for n in issue["labels"]["nodes"]}:
                self.linear.remove_label(issue["id"], self.label_ids[LABEL_TRIGGER])
            self.set_status(issue, "building")
            self.store.update(run["run_id"], label_acked=1)
        self.store.update(run["run_id"], state="building")

    def step_quota_wait(self, run):
        if run["retry_at"] and run["retry_at"] > iso(now()):
            return False
        self.store.update(run["run_id"], state="building", retry_at=None)
        self.set_status(self.linear.issue(run["issue_id"]), "building")

    def step_building(self, run):
        run_id = run["run_id"]
        if self.built_this_tick:
            return False
        if self.store.attempts(run_id) >= MAX_ATTEMPTS:
            self.finish(run, "failed", f"{MAX_ATTEMPTS} attempts failed", kind="failed",
                        body=self.failure_text(run_id, "failed"))
            self.cleanup(run_id)
            return False
        cap = self.store.cap_today()
        if self.store.started_today() >= cap:
            self.log(f"{run['issue_key']} {run_id}: daily cap of {cap} attempts reached; waiting")
            return False
        self.built_this_tick = True
        base = run["base_sha"] or self.gh.base_sha(self.cfg["base"])
        if not run["base_sha"]:
            self.store.update(run_id, base_sha=base)
        ensure_commit(self.mirror, f"https://github.com/{self.cfg['github']}.git", base)
        # The wrapper takes attempt 1..3 as its workspace number: quota and busy retries reuse the number.
        n_counted = self.store.attempts(run_id) + 1
        n = self.store.next_attempt_n(run_id)
        workspace = os.path.join(self.runs_root, run_id, str(n_counted))
        os.makedirs(os.path.dirname(workspace), mode=0o755, exist_ok=True)
        os.chmod(os.path.dirname(workspace), 0o755)
        try:
            modes = export_tree(self.mirror, base, workspace)
        except (OSError, ValueError) as exc:
            self.finish(run, "needs_human", f"export failed: {exc}"[:300], kind="export",
                        body=f"Run `{run_id}` stopped: the repo tree at `{base[:10]}` couldn't be exported "
                             f"({exc}). No attempt was used.")
            self.cleanup(run_id)
            return False
        self.store.start_attempt(run_id, n)
        request = {"version": 2, "run_id": run_id, "attempt": n_counted, "issue_key": run["issue_key"],
                   "repo": self.repo_name, "title": run["title"], "brief": run["brief"],
                   "claude_token": self.claude_token, "max_turns": MAX_TURNS}
        result = self.builder(request)
        status, usage = result.get("status"), result.get("usage")
        if status == "busy":
            self.store.end_attempt(run_id, n, "busy", result.get("reason"))
            return False
        if status == "quota":
            self.store.end_attempt(run_id, n, "quota", result.get("reason"), usage)
            self.store.update(run_id, retry_at=iso(now() + QUOTA_WAIT))
            self.finish(run, "quota_wait", "usage limit")
            return False
        if status == "refused":
            reason = str(result.get("reason"))[:300]
            self.store.end_attempt(run_id, n, "refused", reason)
            self.finish(run, "needs_human", "wrapper refused: " + reason, kind="wrapper",
                        body=f"Run `{run_id}` stopped: the builder wrapper refused the request ({reason}). "
                             "Retrying would fail the same way, so nothing more is tried.")
            self.cleanup(run_id)
            return False
        if status == "ok" and not isinstance(result.get("output"), dict):
            status, result = "error", {"reason": "builder result has no output"}
        if status != "ok":
            reason = str(result.get("reason") or status)[:300]
            self.store.end_attempt(run_id, n, "error", reason, usage)
            self.log(f"{run['issue_key']} {run_id}: attempt {n_counted} error: {reason}")
            shutil.rmtree(workspace, ignore_errors=True)
            return False
        try:
            change = build_manifest.apply(result["output"], workspace, self.cfg["extra_deny"],
                                          self.cfg["allow_claude"])
        except build_manifest.ManifestError as exc:
            reason = str(exc)[:500]
            self.store.end_attempt(run_id, n, "refused", reason, usage)
            self.store.update(run_id, manifest=json.dumps({"raw": result["output"]}))
            declined = reason.startswith("builder declined")
            self.finish(run, "needs_human", reason, kind="refused", body=(
                f"The builder couldn't do run `{run_id}`: {reason[len('builder declined: '):]}\n\nAnswer in the "
                "build brief, then add `factory:build` again." if declined else
                f"Run `{run_id}` stopped: the proposed change was refused by the checker.\n\nReason: {reason}\n\n"
                "Nothing was pushed. Fix the brief or the rule, then add `factory:build` again."))
            self.cleanup(run_id)
            return False
        self.store.end_attempt(run_id, n, "ok", None, usage)
        files = {p: {"text": t, "mode": modes.get(p, "100644")} for p, t in change["files"].items()}
        self.store.update(run_id, state="validated", manifest=json.dumps({"files": files}),
                          summary=change["summary"], stats=json.dumps(change["stats"]),
                          commit_date=iso(now()))
        shutil.rmtree(workspace, ignore_errors=True)

    def step_validated(self, run):
        files = json.loads(run["manifest"])["files"]
        entries = []
        for path in sorted(files):
            f = files[path]
            if f["text"] is None:
                entries.append({"path": path, "mode": f["mode"], "type": "blob", "sha": None})
            else:
                entries.append({"path": path, "mode": f["mode"], "type": "blob", "content": f["text"]})
        try:
            build_manifest.check_text(run["title"], "issue title")
        except build_manifest.ManifestError as exc:
            self.finish(run, "needs_human", str(exc), kind="title",
                        body=f"Run `{run['run_id']}` stopped before publishing: {exc}. The title goes into the public "
                             "commit and PR, so fix it, then add `factory:build` again.")
            return False
        message = f"{run['issue_key']}: {run['title'][:200]}\n\nFactory-Run: {run['run_id']}\n"
        sha = self.gh.make_commit(run["base_sha"], self.gh.commit_tree(run["base_sha"]), entries, message,
                                  run["commit_date"])
        branch = f"factory/{run['issue_key'].lower()}-{run['run_id'].lower()}"
        self.store.update(run["run_id"], state="committed", expected_sha=sha, branch=branch)

    def step_committed(self, run):
        current = self.gh.ref_sha(run["branch"])
        if current is None:
            if self.gh.create_ref(run["branch"], run["expected_sha"]):
                current = run["expected_sha"]
            else:
                current = self.gh.ref_sha(run["branch"])
                if current is None:
                    raise Retry("GitHub refused the ref and it still doesn't exist")
        if current != run["expected_sha"]:
            self.finish(run, "needs_human", f"branch {run['branch']} exists at a different commit", kind="ref",
                        body=f"Run `{run['run_id']}` stopped: branch `{run['branch']}` already points at another "
                             "commit. Nothing was overwritten. Check the branch, delete it if it's stale, then add "
                             "`factory:build` again.")
            return False
        self.store.update(run["run_id"], state="pushed")

    def step_pushed(self, run):
        pr = self.gh.find_pr(run["branch"])
        if pr is None:
            stats = json.loads(run["stats"] or "{}")
            body = (f"Factory build for {run['issue_key']}.\n\n"
                    f"- Run: `{run['run_id']}`\n- Base: `{run['base_sha']}`\n"
                    f"- Files changed: {stats.get('files', '?')}, lines changed: {stats.get('changed_lines', '?')}\n\n"
                    "Built by the read-only builder on the mini and checked by build_manifest before this commit "
                    "was made. Alex merges.\n\n"
                    f"Refs {run['issue_key']}\n")
            pr = self.gh.create_pr(run["branch"], self.cfg["base"],
                                   f"{run['issue_key']}: {run['title'][:200]}", body)
        self.store.update(run["run_id"], state="pr_open", pr_number=pr["number"], pr_url=pr["html_url"])

    def step_pr_open(self, run):
        if "pr" not in json.loads(run["notified"]):
            # Label and comment live here, not in step_pushed, so a crash between them is redone next tick.
            self.set_status(self.linear.issue(run["issue_id"]), "pr_open")
            self.notify(run, "pr", f"PR opened: {run['pr_url']}\n\nRun `{run['run_id']}`, base "
                                   f"`{run['base_sha'][:10]}`.\n\nWhat the builder says it did:\n\n> "
                                   + (run["summary"] or "").replace("\n", "\n> "))
            self.cleanup(run["run_id"])
        pr = self.gh.get_pr(run["pr_number"])
        if pr.get("state") != "closed":
            return False
        merged = bool(pr.get("merged_at"))
        head = pr["head"]["sha"]
        diff = ""
        if head != run["expected_sha"]:
            try:
                diff = self.gh.compare_diff(run["expected_sha"], head)
            except Retry:
                diff = None   # too large or gone: record that it differs, don't hold the run
        try:
            checks = json.dumps(self.gh.check_runs(head))
        except Retry:
            checks = None
        self.store.update(run["run_id"], outcome="merged" if merged else "closed",
                          edit_diff=diff[:MAX_EDIT_DIFF] if diff is not None else "(diff unavailable)",
                          final_checks=checks, pr_commits=pr.get("commits"))
        self.delete_branch(run, merged, head)
        self.finish(self.store.run(run["run_id"]), "done", None)
        self.log(f"{run['issue_key']} {run['run_id']}: done ({'merged' if merged else 'closed'}, "
                 f"{'no edits' if not diff else str(diff.count(chr(10))) + ' diff lines'} after the builder)")
        return False

    # ---- helpers

    def delete_branch(self, run, merged, head):
        """Remove the factory's branch once its PR is closed. Merged: the work is in main. Closed unmerged: only
        if nobody added commits after the builder's (head == expected_sha), so a person's edits are never lost.
        Only when the branch still points at the PR's head; a later push to it means someone is using it."""
        if not (merged or head == run["expected_sha"]):
            self.log(f"{run['issue_key']} {run['run_id']}: branch kept (closed with commits after the builder's)")
            return
        if self.gh.ref_sha(run["branch"]) == head:
            self.gh.delete_ref(run["branch"])

    def failure_text(self, run_id, kind):
        rows = self.store.db.execute("SELECT n, outcome, reason FROM attempts WHERE run_id=? ORDER BY n",
                                     (run_id,)).fetchall()
        lines = "\n".join(f"- attempt {r['n']}: {r['outcome']}: {r['reason'] or ''}" for r in rows)
        return (f"Run `{run_id}` failed after {MAX_ATTEMPTS} attempts. Nothing was pushed.\n\n{lines}\n\n"
                "Add `factory:build` again to start a fresh run.")

    def cleanup(self, run_id):
        shutil.rmtree(os.path.join(self.runs_root, run_id), ignore_errors=True)


# ---------------------------------------------------------------- builder call

def sudo_builder(request):
    """Run factory-build as claugemdex. The request, with the Claude token, goes on stdin only."""
    try:
        proc = subprocess.run(BUILDER_CMD, input=json.dumps(request).encode(), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=BUILDER_TIMEOUT_S, env={"PATH": "/usr/bin:/bin"})
    except subprocess.TimeoutExpired:
        return {"status": "error", "reason": "builder did not return in time"}
    if proc.returncode == 75:
        return {"status": "busy", "reason": "builder lock held"}
    try:
        result = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {"status": "error", "reason": f"builder exit {proc.returncode}, no JSON"}
    if proc.returncode != 0 and isinstance(result, dict) and result.get("status") != "refused":
        result = {"status": "error", "reason": f"builder exit {proc.returncode}"}
    if not isinstance(result, dict):
        return {"status": "error", "reason": "builder output is not an object"}
    return result


# ---------------------------------------------------------------- entry points

def factory_dir():
    d = os.path.join(PRIVATE, "factory")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def load_secrets():
    names = ("CLAUDE_CODE_OAUTH_TOKEN", "FACTORY_GH_TOKEN", "LINEAR_API_KEY")
    found = read_env_file(os.path.join(PRIVATE, "factory-builder.env"), names)
    if "LINEAR_API_KEY" not in found:
        runner_env = os.path.expanduser("~/Developer/Empire_State_Events_Pipeline_Take_3/.env")
        found.update(read_env_file(runner_env, ("LINEAR_API_KEY",)))
    missing = [n for n in names if not found.get(n)]
    if missing:
        print("factory-dispatch: missing in esep-private/factory-builder.env: " + ", ".join(missing))
        sys.exit(7)
    return found


def heartbeat_body(payload):
    return ("Heartbeat for the factory dispatcher on the Mac mini (YED-564). The mini rewrites this body about "
            "every 30 minutes, and `.github/workflows/mini-heartbeat.yml` alerts on Slack when it goes more than "
            "2 hours without an update. Please don't edit or close this issue.\n\n```json\n"
            + json.dumps(payload, sort_keys=True) + "\n```\n")


def heartbeat(gh, issue_no, fdir, payload, at=None, log=print):
    """Rewrite the heartbeat issue, at most once per HEARTBEAT_EVERY. Never raises: a missed heartbeat is what
    the cloud check is for, and it must never stop a tick."""
    at = at or now()
    if not issue_no:
        return False
    path = os.path.join(fdir, "heartbeat.json")
    try:
        with open(path) as f:
            sent = json.load(f)
        last = datetime.fromisoformat(sent["sent_at"].replace("Z", "+00:00"))
        # The session hook reads the cap from here, so a change to it is sent at once, not 25 min later.
        if at - last < HEARTBEAT_EVERY and sent.get("cap") == payload.get("cap"):
            return False
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        gh.set_issue_body(issue_no, heartbeat_body(dict(payload, at=iso(at))))
    except Exception as exc:
        log(f"factory-dispatch: heartbeat not sent: {type(exc).__name__}: {str(exc)[:120]}")
        return False
    with open(path, "w") as f:
        json.dump({"sent_at": iso(at), "cap": payload.get("cap")}, f)
    return True


def heartbeat_payload(store_path, stopped):
    out = {"host": socket.gethostname().split(".")[0], "stopped": stopped, "open": {}, "attempts_today": 0}
    try:
        code_dir = os.path.dirname(os.path.abspath(__file__))
        out["code"] = subprocess.run(["git", "-C", code_dir, "rev-parse", "--short", "HEAD"], capture_output=True,
                                     text=True, timeout=10).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        out["code"] = None
    if os.path.exists(store_path):
        try:
            store = Store(store_path)
            for r in store.db.execute("SELECT state, COUNT(*) n FROM runs WHERE state NOT IN ('done','canceled') "
                                      "GROUP BY state").fetchall():
                out["open"][r["state"]] = r["n"]
            out["attempts_today"] = store.started_today()
            out["cap"] = {"day": local_day()[0], "used": out["attempts_today"], "limit": store.cap_today()}
        except sqlite3.Error:
            pass
    return out


def cmd_tick():
    fdir = factory_dir()
    lock = open(os.path.join(fdir, "dispatch.lock"), "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("factory-dispatch: another tick is running")
        return 0
    stopped = os.path.exists(os.path.join(fdir, "STOP"))
    with open(os.path.join(fdir, "last-tick.json"), "w") as f:
        json.dump({"at": iso(now()), "stopped": stopped}, f)
    # Heartbeat first, before anything that can fail, and even when stopped: it says the mini and launchd are alive.
    cfg = REPOS[DEFAULT_REPO]
    hb_token = read_env_file(os.path.join(PRIVATE, "factory-builder.env"), ("FACTORY_GH_TOKEN",)).get("FACTORY_GH_TOKEN")
    if hb_token:
        heartbeat(GitHub(cfg["github"], hb_token), cfg.get("heartbeat_issue"), fdir,
                  heartbeat_payload(os.path.join(fdir, "runs.sqlite"), stopped))
    if stopped:
        print("factory-dispatch: STOP file present; doing nothing")
        return 0
    keys = load_secrets()
    d = Dispatcher(Store(os.path.join(fdir, "runs.sqlite")), GitHub(cfg["github"], keys["FACTORY_GH_TOKEN"]),
                   Linear(keys["LINEAR_API_KEY"]), sudo_builder, cfg, DEFAULT_REPO,
                   keys["CLAUDE_CODE_OAUTH_TOKEN"], RUNS_ROOT, os.path.join(fdir, "mirror-" + DEFAULT_REPO + ".git"))
    try:
        d.tick()
    except Retry as exc:
        print(f"factory-dispatch: retry next tick: {exc}")
        return 12
    return 0


def cmd_status():
    path = os.path.join(factory_dir(), "runs.sqlite")
    if not os.path.exists(path):
        print("factory: no runs yet")
        return 0
    store = Store(path)
    rows = store.db.execute("SELECT * FROM runs WHERE state NOT IN ('done', 'canceled') OR updated_at >= ? "
                            "ORDER BY run_id", (iso(now() - timedelta(days=1)),)).fetchall()
    for r in rows:
        print(f"{r['issue_key']:10} {r['state']:12} {r['run_id']}  {r['reason'] or ''}  {r['pr_url'] or ''}")
    print(f"factory: {len(rows)} run(s) open or changed in 24 h; {store.started_today()} attempt(s) today "
          f"(cap {store.cap_today()}, resets at midnight)")
    return 0


def cmd_raise_cap(args):
    """Raise today's cap. Run only after Alex says yes; the raise and its note are kept in runs.sqlite."""
    try:
        extra = int(args[0])
    except (IndexError, ValueError):
        extra = 0
    if not 1 <= extra <= MAX_RAISE:
        print(f"factory: raise-cap takes a number from 1 to {MAX_RAISE}")
        return 2
    path = os.path.join(factory_dir(), "runs.sqlite")
    store = Store(path)
    cap = store.raise_cap(extra, " ".join(args[1:])[:200] or None)
    print(f"factory: cap for {local_day()[0]} is now {cap} ({DAILY_CAP} + raises); {store.started_today()} used. "
          "It goes back to " f"{DAILY_CAP} at midnight.")
    return 0


def cmd_setup_labels():
    keys = load_secrets()
    lin = Linear(keys["LINEAR_API_KEY"])
    team = REPOS[DEFAULT_REPO]["team"]
    have = lin.labels(team)
    for name in ALL_LABELS:
        if name not in have:
            lin.create_label(team, name)
            print(f"created {name}")
    print("labels ready")
    return 0


# ---------------------------------------------------------------- selftest

class Crash(Exception):
    pass


class FakeLinear:
    def __init__(self):
        self.issues, self.comments, self.fail_next = {}, {}, None
        self.label_ids = {n: "L-" + n for n in ALL_LABELS}

    def _maybe_fail(self, op):
        if self.fail_next == op:
            self.fail_next = None
            raise Crash(op)

    def add(self, key, description, labels=(LABEL_TRIGGER,), state="started", title="Add a thing"):
        self.issues[key] = {"id": "id-" + key, "identifier": key, "title": title, "description": description,
                            "state": {"type": state}, "labels": {"nodes": [{"id": "L-" + n, "name": n}
                                                                           for n in labels]}}

    def labels(self, team):
        return dict(self.label_ids)

    def by_id(self, issue_id):
        return next(i for i in self.issues.values() if i["id"] == issue_id)

    def triggered(self, team):
        return [json.loads(json.dumps(i)) for i in self.issues.values()
                if LABEL_TRIGGER in {n["name"] for n in i["labels"]["nodes"]}]

    def issue(self, issue_id):
        return json.loads(json.dumps(self.by_id(issue_id)))

    def names(self, key):
        return sorted(n["name"] for n in self.issues[key]["labels"]["nodes"])

    def add_label(self, issue_id, label_id):
        self._maybe_fail("add_label")
        nodes = self.by_id(issue_id)["labels"]["nodes"]
        if label_id not in [n["id"] for n in nodes]:
            nodes.append({"id": label_id, "name": label_id[2:]})

    def remove_label(self, issue_id, label_id):
        self._maybe_fail("remove_label")
        i = self.by_id(issue_id)
        i["labels"]["nodes"] = [n for n in i["labels"]["nodes"] if n["id"] != label_id]

    def comment(self, issue_id, cid, body):
        self._maybe_fail("comment")
        self.comments.setdefault(cid, (issue_id, body))
        self._maybe_fail("comment_after")


class FakeGitHub:
    def __init__(self, base):
        self.base, self.refs, self.prs, self.commits, self.fail_next = base, {}, [], {}, None
        self.merged_head = None

    def _maybe_fail(self, op):
        if self.fail_next == op:
            self.fail_next = None
            raise Crash(op)

    def base_sha(self, branch):
        return self.base

    def commit_tree(self, sha):
        return "tree-" + sha[:7]

    def make_commit(self, base_sha, base_tree, entries, message, date):
        self._maybe_fail("make_commit")
        sha = hashlib.sha1(json.dumps([base_sha, base_tree, entries, message, date]).encode()).hexdigest()
        self.commits[sha] = entries
        return sha

    def ref_sha(self, branch):
        if self.fail_next == "ref_lookup":
            self.fail_next = None
            raise Retry("HTTP 502")
        return self.refs.get(branch)

    def create_ref(self, branch, sha):
        self._maybe_fail("create_ref")
        if branch in self.refs:
            return False
        self.refs[branch] = sha
        self._maybe_fail("create_ref_after")
        return True

    def delete_ref(self, branch):
        self._maybe_fail("delete_ref")
        self.refs.pop(branch, None)
        self.deleted = getattr(self, "deleted", 0) + 1

    def set_issue_body(self, number, body):
        self._maybe_fail("issue_body")
        self.issue_bodies = getattr(self, "issue_bodies", []) + [(number, body)]

    def find_pr(self, branch):
        return next((p for p in self.prs if p["head"]["ref"] == branch), None)

    def create_pr(self, branch, base, title, body):
        self._maybe_fail("create_pr")
        pr = {"number": len(self.prs) + 1, "html_url": f"https://x/pull/{len(self.prs) + 1}", "state": "open",
              "head": {"ref": branch, "sha": self.refs[branch]}, "title": title, "body": body,
              "merged_at": None, "commits": 1}
        self.prs.append(pr)
        self._maybe_fail("create_pr_after")
        return pr

    def get_pr(self, number):
        return self.prs[number - 1]

    def compare_diff(self, base, head):
        return "diff --git a/x b/x\n-old\n+alex's fix\n"

    def check_runs(self, sha):
        return {"factory-verdict": "success"}


def selftest():
    import tempfile
    failed, cases = [0], [0]

    def check(name, cond, detail=""):
        cases[0] += 1
        if not cond:
            failed[0] += 1
            print(f"FAIL {name} {detail}")

    good_brief = ("Context.\n\n## Build brief\nChange: add a `--json` flag to tool.py\nVerify: tool.py --selftest "
                  "covers the flag\nWhere: src/tool.py\n\n## Notes\nprivate stuff\n")
    check("brief extracted without later sections", extract_brief(good_brief).endswith("src/tool.py"))
    check("brief check passes", check_brief(extract_brief(good_brief)) is None)
    check("no brief section", "no `## Build brief`" in check_brief(extract_brief("just text")))
    q = check_brief("Change: x\nWhere: y")
    check("brief missing verify asks one question", q and "how to verify" in q and "what should" not in q, q)
    check("bold labels accepted", check_brief("**Change:** a\n**Verify:** b\n**Where:** c") is None)
    check("comment id is stable v4", comment_id("R", "pr") == comment_id("R", "pr")
          and uuid.UUID(comment_id("R", "pr")).version == 4 and comment_id("R", "pr") != comment_id("R", "x"))
    u = ulid()
    check("ulid shape", len(u) == 26 and re.match(r"^[0-9A-HJKMNP-TV-Z]{26}$", u), u)

    with tempfile.TemporaryDirectory() as root:
        src = os.path.join(root, "src")
        os.makedirs(os.path.join(src, "src"))
        run_git = lambda *a: subprocess.run(["git", "-C", src, *a], check=True, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL)
        run_git("init", "-q", "-b", "main")
        with open(os.path.join(src, "src", "tool.py"), "w") as f:
            f.write("def main():\n    return 1\n")
        with open(os.path.join(src, "run.sh"), "w") as f:
            f.write("#!/bin/sh\necho hi\n")
        os.chmod(os.path.join(src, "run.sh"), 0o755)
        os.symlink("/etc/hosts", os.path.join(src, "hosts-link"))
        run_git("add", "-A")
        run_git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
        base = subprocess.run(["git", "-C", src, "rev-parse", "HEAD"], stdout=subprocess.PIPE,
                              check=True).stdout.decode().strip()
        mirror = os.path.join(root, "mirror.git")
        subprocess.run(["git", "clone", "-q", "--bare", src, mirror], check=True)

        dest = os.path.join(root, "export")
        modes = export_tree(mirror, base, dest)
        check("export has files", sorted(os.listdir(dest)) == ["run.sh", "src"], os.listdir(dest))
        check("export drops symlinks and .git", not os.path.lexists(os.path.join(dest, "hosts-link"))
              and not os.path.lexists(os.path.join(dest, ".git")))
        check("export modes", modes.get("run.sh") == "100755" and
              oct(os.stat(os.path.join(dest, "run.sh")).st_mode & 0o777) == "0o644")

        cfg = dict(REPOS["esep"], github="o/r")
        outputs = {"next": None}

        def builder(req):
            check("request carries no path", "workspace" not in req and req["version"] == 2)
            mode = outputs["next"] or "ok"
            if mode == "quota":
                return {"status": "quota", "reason": "usage limit"}
            if mode == "error":
                return {"status": "error", "reason": "boom"}
            if mode == "busy":
                return {"status": "busy", "reason": "lock"}
            if mode == "refused":
                return {"status": "refused", "reason": "brief missing or too long"}
            if mode == "cannot":
                return {"status": "ok", "output": {"status": "cannot", "reason": "Which flag name?",
                                                   "summary": "", "edits": []}}
            if mode == "hostile":
                return {"status": "ok", "output": {"status": "done", "summary": "s", "edits": [
                    {"op": "create", "path": ".github/workflows/x.yml", "content": "on: push\n"}]}}
            return {"status": "ok", "usage": {"num_turns": 4}, "output": {
                "status": "done", "summary": "Added the flag.", "edits": [
                    {"op": "replace", "path": "src/tool.py", "old": "return 1", "new": "return 2"},
                    {"op": "replace", "path": "run.sh", "old": "echo hi", "new": "echo hello"}]}}

        def fresh(name):
            store = Store(os.path.join(root, name + ".sqlite"))
            lin, gh = FakeLinear(), FakeGitHub(base)
            runs = os.path.join(root, name + "-runs")
            os.makedirs(runs)
            d = Dispatcher(store, gh, lin, builder, cfg, "esep", "tok", runs, mirror, log=lambda *_: None)
            return d, store, lin, gh

        def tick(d):
            d.built_this_tick = False
            d.tick()

        # 1. Happy path, then merge with Alex's edit.
        d, store, lin, gh = fresh("happy")
        lin.add("YED-1", good_brief)
        tick(d)
        run = store.db.execute("SELECT * FROM runs").fetchone()
        check("happy: pr_open", run["state"] == "pr_open", run["state"])
        check("happy: labels", lin.names("YED-1") == ["factory:pr-open"], lin.names("YED-1"))
        check("happy: one PR, fixed template", len(gh.prs) == 1 and "Refs YED-1" in gh.prs[0]["body"]
              and "Added the flag" not in gh.prs[0]["body"])
        entries = gh.commits[run["expected_sha"]]
        check("happy: exec mode kept", {e["path"]: e["mode"] for e in entries} ==
              {"run.sh": "100755", "src/tool.py": "100644"}, entries)
        check("happy: workspace removed", not os.listdir(d.runs_root), os.listdir(d.runs_root))
        check("happy: one comment", len(lin.comments) == 1)
        tick(d)
        check("happy: second tick no duplicates", len(gh.prs) == 1 and len(lin.comments) == 1
              and len(store.db.execute("SELECT * FROM runs").fetchall()) == 1)
        gh.prs[0].update(state="closed", merged_at="2026-12-23T00:00:00Z", head={"ref": run["branch"],
                                                                               "sha": "alexsha"}, commits=2)
        gh.refs[run["branch"]] = "alexsha"   # Alex's edit was pushed to the branch, then merged
        tick(d)
        run = store.run(run["run_id"])
        check("happy: done, merged, edit diff captured", run["state"] == "done" and run["outcome"] == "merged"
              and "alex's fix" in run["edit_diff"] and run["pr_commits"] == 2, dict(run))
        check("happy: labels cleared", lin.names("YED-1") == [], lin.names("YED-1"))
        check("happy: merged branch deleted", run["branch"] not in gh.refs, gh.refs)

        # 1b. Branch cleanup on close.
        for mode in ("closed-clean", "closed-edited", "pushed-after", "crash"):
            d, store, lin, gh = fresh("branch-" + mode)
            lin.add("YED-15", good_brief)
            tick(d)
            r = store.db.execute("SELECT * FROM runs WHERE issue_key='YED-15'").fetchone()
            head = r["expected_sha"] if mode in ("closed-clean", "crash", "pushed-after") else "humansha"
            gh.refs[r["branch"]] = head if mode != "pushed-after" else "latersha"
            gh.prs[0].update(state="closed", head={"ref": r["branch"], "sha": head})
            if mode == "crash":
                gh.fail_next = "delete_ref"
                try:
                    tick(d)
                except Crash:
                    pass
                check("branch crash: run not finished yet", store.run(r["run_id"])["state"] == "pr_open",
                      store.run(r["run_id"])["state"])
            tick(d)
            r = store.run(r["run_id"])
            gone = r["branch"] not in gh.refs
            want = {"closed-clean": True, "closed-edited": False, "pushed-after": False, "crash": True}[mode]
            check(f"branch {mode}: {'deleted' if want else 'kept'}", gone == want and r["state"] == "done",
                  (gone, r["state"]))

        # 1c. Heartbeat: throttled, never raises, off without an issue number.
        hb_dir = tempfile.mkdtemp()
        hgh = FakeGitHub("b" * 40)
        t0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        logs = []
        check("heartbeat: off without issue", heartbeat(hgh, None, hb_dir, {}, t0, logs.append) is False
              and not getattr(hgh, "issue_bodies", []))
        check("heartbeat: first send", heartbeat(hgh, 7, hb_dir, {"stopped": False}, t0, logs.append) is True)
        check("heartbeat: throttled", heartbeat(hgh, 7, hb_dir, {}, t0 + timedelta(minutes=10), logs.append) is False)
        check("heartbeat: sends after 25 min",
              heartbeat(hgh, 7, hb_dir, {}, t0 + timedelta(minutes=26), logs.append) is True)
        body = hgh.issue_bodies[0][1]
        blob = json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])
        check("heartbeat: body has time + payload", blob.get("at") == iso(t0) and blob.get("stopped") is False, blob)
        hgh.fail_next = "issue_body"
        check("heartbeat: failure logged, not raised",
              heartbeat(hgh, 7, hb_dir, {}, t0 + timedelta(hours=2), logs.append) is False
              and any("heartbeat not sent" in m for m in logs), logs)
        check("heartbeat: retried next tick after a failure",
              heartbeat(hgh, 7, hb_dir, {}, t0 + timedelta(hours=2, minutes=10), logs.append) is True)
        shutil.rmtree(hb_dir, ignore_errors=True)

        # 2. Brief check: no attempt, one question, trigger consumed.
        d, store, lin, gh = fresh("brief")
        lin.add("YED-2", "## Build brief\nChange: x\nWhere: y\n")
        tick(d)
        tick(d)
        runs = store.db.execute("SELECT * FROM runs").fetchall()
        check("brief: one needs_human run", len(runs) == 1 and runs[0]["state"] == "needs_human")
        check("brief: no attempt used", store.attempts(runs[0]["run_id"], False) == 0)
        check("brief: labels", lin.names("YED-2") == ["factory:needs-human"], lin.names("YED-2"))
        check("brief: one question", len(lin.comments) == 1 and "how to verify" in list(lin.comments.values())[0][1])

        d, store, lin, gh = fresh("brief-crash")
        lin.add("YED-2", "## Build brief\nChange: x\n")
        lin.fail_next = "remove_label"
        try:
            tick(d)
        except Crash:
            pass
        tick(d)
        tick(d)
        check("brief crash: one run, one question", len(store.db.execute("SELECT * FROM runs").fetchall()) == 1
              and len(lin.comments) == 1 and lin.names("YED-2") == ["factory:needs-human"], lin.names("YED-2"))

        # 3. Hostile manifest and builder decline go to needs_human, nothing pushed.
        for mode, expect in (("hostile", "protected"), ("cannot", "Which flag name?")):
            d, store, lin, gh = fresh("m-" + mode)
            lin.add("YED-3", good_brief)
            outputs["next"] = mode
            tick(d)
            outputs["next"] = None
            run = store.db.execute("SELECT * FROM runs").fetchone()
            check(f"{mode}: needs_human, nothing pushed", run["state"] == "needs_human" and not gh.refs
                  and expect in (run["reason"] + json.dumps(list(lin.comments.values()))), dict(run))

        # 4. Errors use attempts; the third failure fails the run.
        d, store, lin, gh = fresh("errors")
        lin.add("YED-4", good_brief)
        outputs["next"] = "error"
        for _ in range(4):
            tick(d)
        outputs["next"] = None
        run = store.db.execute("SELECT * FROM runs").fetchone()
        check("errors: failed after 3", run["state"] == "failed" and store.attempts(run["run_id"]) == 3, run["state"])
        check("errors: label failed", lin.names("YED-4") == ["factory:failed"], lin.names("YED-4"))

        # 5. Quota and busy don't use attempts; quota waits, then builds.
        d, store, lin, gh = fresh("quota")
        lin.add("YED-5", good_brief)
        outputs["next"] = "busy"
        tick(d)
        outputs["next"] = "quota"
        tick(d)
        run = store.db.execute("SELECT * FROM runs").fetchone()
        check("quota: waits", run["state"] == "quota_wait" and lin.names("YED-5") == ["factory:quota-wait"])
        outputs["next"] = None
        tick(d)
        check("quota: holds until retry_at", store.run(run["run_id"])["state"] == "quota_wait")
        store.update(run["run_id"], retry_at=iso(now() - timedelta(minutes=1)))
        tick(d)
        check("quota: then builds", store.run(run["run_id"])["state"] == "pr_open"
              and store.attempts(run["run_id"]) == 1, store.run(run["run_id"])["state"])

        # 6. Cancel before push; re-apply during a run is deferred, not lost.
        d, store, lin, gh = fresh("cancel")
        lin.add("YED-6", good_brief)
        outputs["next"] = "error"
        tick(d)
        outputs["next"] = None
        lin.issues["YED-6"]["labels"]["nodes"].append({"id": "L-" + LABEL_TRIGGER, "name": LABEL_TRIGGER})
        tick(d)   # the retry of the active run builds; the re-added trigger is deferred
        tick(d)
        runs = store.db.execute("SELECT * FROM runs ORDER BY run_id").fetchall()
        check("defer: no second run while the first is open", len(runs) == 1 and runs[0]["state"] == "pr_open",
              [r["state"] for r in runs])
        gh.prs[0].update(state="closed")
        tick(d)
        runs = store.db.execute("SELECT * FROM runs ORDER BY run_id").fetchall()
        check("defer: second run starts once the first is done", len(runs) == 2 and runs[0]["state"] == "done"
              and runs[1]["state"] == "pr_open" and len(gh.prs) == 2, [r["state"] for r in runs])
        check("defer: said so once", sum(1 for _, b in lin.comments.values() if "added again" in b) == 1)
        d, store, lin, gh = fresh("cancel2")
        lin.add("YED-7", good_brief)
        outputs["next"] = "error"
        tick(d)
        outputs["next"] = None
        lin.issues["YED-7"]["labels"]["nodes"].append({"id": "L-" + LABEL_CANCEL, "name": LABEL_CANCEL})
        tick(d)
        run = store.db.execute("SELECT * FROM runs").fetchone()
        check("cancel: canceled, no push", run["state"] == "canceled" and not gh.refs, run["state"])

        # 7. Ref already at a different SHA: never overwritten.
        d, store, lin, gh = fresh("ref")
        lin.add("YED-8", good_brief)
        orig = gh.create_ref
        gh.create_ref = lambda b, s: (gh.refs.__setitem__(b, "someone-else"), False)[1]
        tick(d)
        tick(d)
        gh.create_ref = orig
        run = store.db.execute("SELECT * FROM runs").fetchone()
        check("ref: needs_human, not overwritten", run["state"] == "needs_human"
              and list(gh.refs.values()) == ["someone-else"], run["state"])

        # 8. Lookup error is "unknown", not "absent".
        d, store, lin, gh = fresh("lookup")
        lin.add("YED-9", good_brief)
        gh.fail_next = "ref_lookup"
        tick(d)
        run = store.db.execute("SELECT * FROM runs").fetchone()
        check("lookup error: stays committed, no ref", run["state"] == "committed" and not gh.refs, run["state"])
        tick(d)
        check("lookup error: next tick finishes", store.run(run["run_id"])["state"] == "pr_open")

        # 9. Crash before and after every external write, then a clean tick: no duplicates.
        points = [("lin", "remove_label"), ("lin", "add_label"), ("gh", "make_commit"), ("gh", "create_ref"),
                  ("gh", "create_ref_after"), ("gh", "create_pr"), ("gh", "create_pr_after"), ("lin", "comment"),
                  ("lin", "comment_after")]
        for who, op in points:
            d, store, lin, gh = fresh("crash-" + op)
            lin.add("YED-10", good_brief)
            (lin if who == "lin" else gh).fail_next = op
            try:
                tick(d)
            except Crash:
                pass
            for _ in range(3):
                tick(d)
            runs = store.db.execute("SELECT * FROM runs").fetchall()
            ok = (len(runs) == 1 and runs[0]["state"] == "pr_open" and len(gh.prs) == 1 and len(gh.refs) == 1
                  and len(lin.comments) == 1 and lin.names("YED-10") == ["factory:pr-open"]
                  and store.attempts(runs[0]["run_id"]) == 1)
            check(f"crash at {op}: recovers with no duplicates", ok,
                  [(r["state"], store.attempts(r["run_id"])) for r in runs] + [len(gh.prs), len(gh.refs),
                                                                               len(lin.comments), lin.names("YED-10")])

        # 9b. Linear fails while a run is finishing: the label and comment still arrive, nothing is rebuilt.
        for mode in ("hostile", "error3", "merge"):
            d, store, lin, gh = fresh("finish-" + mode)
            lin.add("YED-12", good_brief)
            if mode == "merge":
                tick(d)
                gh.prs[0].update(state="closed", merged_at="x")
            outputs["next"] = "error" if mode == "error3" else ("hostile" if mode == "hostile" else None)
            for _ in range(3 if mode == "error3" else 0):
                tick(d)
            # Linear refuses the terminal label once: the finishing write fails after the state is decided.
            target = "L-" + {"hostile": "factory:needs-human", "error3": "factory:failed", "merge": ""}[mode]
            orig_add, orig_rm, hit = lin.add_label, lin.remove_label, {"n": 0}
            def failing_add(i, l, orig_add=orig_add, target=target, hit=hit):
                if l == target and not hit["n"]:
                    hit["n"] += 1
                    raise Retry("502")
                return orig_add(i, l)
            def failing_rm(i, l, orig_rm=orig_rm, mode=mode, hit=hit):
                if mode == "merge" and l == "L-factory:pr-open" and not hit["n"]:
                    hit["n"] += 1
                    raise Retry("502")
                return orig_rm(i, l)
            lin.add_label, lin.remove_label = failing_add, failing_rm
            tick(d)
            check(f"finish with Linear down ({mode}): the failure happened", hit["n"] == 1)
            outputs["next"] = None
            tick(d)
            tick(d)
            run = store.db.execute("SELECT * FROM runs").fetchone()
            want = {"hostile": ("needs_human", ["factory:needs-human"]), "error3": ("failed", ["factory:failed"]),
                    "merge": ("done", [])}[mode]
            check(f"finish with Linear down ({mode}): label lands, nothing rebuilt",
                  run["state"] == want[0] and lin.names("YED-12") == want[1] and run["pending"] is None
                  and store.attempts(run["run_id"], False) <= 3,
                  (run["state"], lin.names("YED-12"), run["pending"], store.attempts(run["run_id"], False)))

        # 9c. One broken run doesn't stall the others, and a stuck run escalates.
        d, store, lin, gh = fresh("stall")
        lin.add("YED-13", good_brief)
        lin.add("YED-14", good_brief)
        boom = {"on": True}
        orig_step = d.step_building
        def flaky(run):
            if run["issue_key"] == "YED-13" and boom["on"]:
                raise KeyError("odd")
            return orig_step(run)
        d.step_building = flaky
        for _ in range(3):
            tick(d)
        states = {r["issue_key"]: r["state"] for r in store.db.execute("SELECT * FROM runs")}
        check("stall: other run still moves", states.get("YED-14") == "pr_open", states)
        store.db.execute("UPDATE runs SET retries=? WHERE issue_key='YED-13'", (MAX_RETRIES - 1,))
        tick(d)
        r13 = store.db.execute("SELECT * FROM runs WHERE issue_key='YED-13'").fetchone()
        check("stall: escalates to needs_human", r13["state"] == "needs_human"
              and lin.names("YED-13") == ["factory:needs-human"], (r13["state"], lin.names("YED-13")))

        # 9d. Wrapper refusal goes straight to needs_human; an over-long brief is asked about, not built.
        d, store, lin, gh = fresh("refused")
        lin.add("YED-15", good_brief)
        outputs["next"] = "refused"
        tick(d)
        outputs["next"] = None
        run = store.db.execute("SELECT * FROM runs").fetchone()
        check("wrapper refusal: needs_human after one attempt", run["state"] == "needs_human"
              and store.attempts(run["run_id"], False) == 1, run["state"])
        check("long brief asks", "over 20,000" in (check_brief("Change: a\nVerify: b\nWhere: c\n" + "x" * MAX_BRIEF) or ""))

        # 10. Daily cap holds across a new Dispatcher on the same database.
        d, store, lin, gh = fresh("cap")
        for i in range(DAILY_CAP):
            store.start_attempt("X%d" % i, 1)
        lin.add("YED-11", good_brief)
        tick(d)
        run = store.db.execute("SELECT * FROM runs WHERE issue_key='YED-11'").fetchone()
        check("cap: waits in building", run["state"] == "building" and store.attempts(run["run_id"], False) == 0,
              run["state"])

        # 11. A raise lets the waiting run build today, and only today.
        check("raise: cap goes up", store.raise_cap(1, "selftest") == DAILY_CAP + 1)
        tick(d)
        run = store.run(run["run_id"])
        check("raise: the waiting run built", store.attempts(run["run_id"], False) == 1, run["state"])
        check("raise: tomorrow is back to DAILY_CAP", store.cap_today(now() + timedelta(days=1)) == DAILY_CAP)
        check("raise: yesterday's attempts don't count today",
              store.started_today(now() + timedelta(days=1)) == 0)

        # 12. The heartbeat goes out at once when the cap picture changes, and stays throttled otherwise.
        hb2 = os.path.join(root, "hb-cap")
        os.makedirs(hb2)
        sends = []
        hg = type("G", (), {"set_issue_body": lambda self, n, b: sends.append(b)})()
        t1 = now()
        heartbeat(hg, 7, hb2, {"cap": {"used": 8, "limit": 8}}, t1, sends.append)
        same = heartbeat(hg, 7, hb2, {"cap": {"used": 8, "limit": 8}}, t1 + timedelta(minutes=5), sends.append)
        moved = heartbeat(hg, 7, hb2, {"cap": {"used": 8, "limit": 10}}, t1 + timedelta(minutes=6), sends.append)
        check("heartbeat: cap change sends now, no change waits", same is False and moved is True, (same, moved))

    print(f"factory_dispatch selftest: {'FAILED ' + str(failed[0]) if failed[0] else 'passed'} ({cases[0]} cases)")
    return 1 if failed[0] else 0


def main():
    args = sys.argv[1:]
    if args == ["--selftest"]:
        return selftest()
    if args == ["tick"]:
        return cmd_tick()
    if args == ["status"]:
        return cmd_status()
    if args == ["setup-labels"]:
        return cmd_setup_labels()
    if args[:1] == ["raise-cap"]:
        return cmd_raise_cap(args[1:])
    print(__doc__.split("Usage:")[1].split("Python 3.9")[0].rstrip())
    return 2


if __name__ == "__main__":
    sys.exit(main())
