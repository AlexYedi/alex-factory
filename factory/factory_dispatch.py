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
                                      `factory:revise` on an issue with an open factory PR reruns the builder on
                                      that PR's branch with Alex's new Linear comments as feedback (YED-655)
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
MAX_FEEDBACK = 8_000          # Alex's revise comments, joined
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
LABEL_REVISE = "factory:revise"
LABEL_CANCEL = "factory:cancel"
STATUS_LABELS = {
    "building": "factory:building",
    "quota_wait": "factory:quota-wait",
    "pr_open": "factory:pr-open",
    "needs_human": "factory:needs-human",
    "failed": "factory:failed",
}
ALL_LABELS = [LABEL_TRIGGER, LABEL_REVISE, LABEL_CANCEL] + list(STATUS_LABELS.values())

ACTIVE = ("claimed", "building", "quota_wait", "validated", "committed", "pushed", "pr_open")
TERMINAL = ("done", "failed", "needs_human", "canceled")
PRE_PUSH = ("claimed", "building", "quota_wait", "validated")   # cancellable: no branch can exist yet

AGENT_NAME = "alexyedi-agent"
AGENT_EMAIL = "356495641+alexyedi-agent@users.noreply.github.com"

# Every kind of comment the factory posts. feedback() tells its own comments from Alex's by these.
COMMENT_KINDS = ("brief", "canceled", "deferred", "export", "failed", "pr", "ref", "refused", "revise",
                 "revise-deferred", "stuck", "title", "wrapper")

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


def revision_brief(brief, feedback, pr_number):
    """What the builder gets for a revise: the brief, then Alex's feedback. The workspace is the PR branch."""
    return (f"{brief}\n\n## Revision\nThis is a revision of your earlier change for this brief (PR #{pr_number}). "
            "The repository you have is that PR's branch, so your earlier change is already in it. Change it as "
            "Alex's feedback below says, and keep the rest of the earlier change unless the feedback says "
            "otherwise. Your edits are applied on top of the branch.\n\nAlex's feedback, from the Linear issue:\n\n"
            + feedback)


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

    def update_ref(self, branch, sha):
        """Fast-forward only. False when GitHub says it isn't one (422): the branch moved."""
        code, _ = self._call("PATCH", f"/git/refs/heads/{branch}", {"sha": sha, "force": False})
        if code == 200:
            return True
        if code == 422:
            return False
        raise Retry(f"GitHub update ref {branch}: HTTP {code}")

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

    def triggered(self, team, label=LABEL_TRIGGER):
        q = ("query($t: String!, $l: String!) { issues(first: 20, filter: {team: {key: {eq: $t}}, "
             "labels: {name: {eq: $l}}}) { nodes { " + self.ISSUE_FIELDS + " } } }")
        return self._data(q, {"t": team, "l": label})["issues"]["nodes"]

    def viewer_id(self):
        """The Linear user this key belongs to: Alex. Only his comments count as revise feedback."""
        return self._data("query { viewer { id } }", {})["viewer"]["id"]

    def issue_comments(self, issue_id):
        q = ("query($id: String!) { issue(id: $id) { comments(first: 100) { nodes { id createdAt body "
             "user { id } botActor { id } } } } }")
        return self._data(q, {"id": issue_id})["issue"]["comments"]["nodes"]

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
        have = {r[1] for r in self.db.execute("PRAGMA table_info(runs)")}
        for col in ("parent_run", "feedback"):   # YED-655: a revise run points at the run whose PR it updates
            if col not in have:
                self.db.execute(f"ALTER TABLE runs ADD COLUMN {col} TEXT")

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

    def active_all(self, issue_id):
        marks = ",".join("?" * len(ACTIVE))
        return self.db.execute(f"SELECT * FROM runs WHERE issue_id=? AND state IN ({marks}) ORDER BY rowid",
                               (issue_id,) + ACTIVE).fetchall()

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
        label = state
        if state == "canceled" and self.parent_open(run):
            label = "pr_open"   # a canceled revise leaves the PR open and still watched
        self.store.update(run["run_id"], state=state, reason=reason,
                          pending=json.dumps({"state": label, "kind": kind, "body": body}))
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
        revise = self.linear.triggered(self.cfg["team"], LABEL_REVISE)
        # A revise question whose trigger came off but wasn't saved as such (a crash or timeout): it's answered.
        # Limit: `factory:revise` added again before this runs looks like the old request and gets no new comment.
        for row in self.store.db.execute("SELECT run_id, issue_id FROM runs WHERE reason='revise check' "
                                         "AND label_acked=0 AND repo=?", (self.repo_name,)).fetchall():
            if row["issue_id"] not in {i["id"] for i in revise}:
                self.store.update(row["run_id"], label_acked=1)
        for issue in revise:
            if issue["state"]["type"] not in ("completed", "canceled"):
                try:
                    self.pick_up_revise(issue)
                except Retry as exc:   # unknown: look again next tick, and keep the other issues moving
                    self.log(f"{issue['identifier']}: revise check retries next tick: {exc}")
            if self.built_this_tick:
                return

    def pick_up_revise(self, issue):
        """`factory:revise`: rerun the builder on the open PR's branch with Alex's new Linear comments as
        feedback. Feedback comes only from Linear comments by the key's owner (Alex), never from the public PR."""
        rows = self.store.active_all(issue["id"])
        if any(r["parent_run"] and not r["label_acked"] for r in rows):
            return   # still our own trigger: the run removes it
        busy = [r for r in rows if r["state"] != "pr_open"]
        if busy:
            self.notify(busy[-1], "revise-deferred", f"`factory:revise` was added while run `{busy[-1]['run_id']}` "
                        "is still going. It's left in place and is looked at again when that run has opened or "
                        "updated its PR.")
            return
        parent = rows[-1] if rows else None
        why, pr, feedback = None, None, ""
        if parent is None or not parent["pr_number"]:
            why = "there's no open factory PR on this issue to revise. Use `factory:build` to start one."
        else:
            pr = self.gh.get_pr(parent["pr_number"])
            head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name", self.cfg["github"])
            if pr.get("state") != "open" or pr["head"]["ref"] != parent["branch"] or head_repo != self.cfg["github"]:
                why = f"PR #{parent['pr_number']} isn't open on the factory's branch any more, so there's nothing to revise."
        brief = extract_brief(issue["description"])
        if check_brief(brief):
            brief = parent["brief"] if parent else None
        if not why:
            feedback = self.feedback(issue, parent)
            if not feedback:
                why = ("there's no new comment from you since the factory's last comment, so there's nothing to "
                       "revise from. Comment with what to change, then add `factory:revise` again.")
            elif len(feedback) > MAX_FEEDBACK:
                why = f"the feedback comments come to over {MAX_FEEDBACK:,} characters. Post one new, shorter comment (an edit isn't seen), then add `factory:revise` again."
            elif len(revision_brief(brief, feedback, parent["pr_number"])) > MAX_BRIEF:
                why = f"the brief plus the feedback is over {MAX_BRIEF:,} characters. Shorten one, then add `factory:revise` again."
        if why:
            self.revise_question(issue, parent, why)
            return
        run_id = ulid()
        title = (issue["title"] or "").strip()[:300] or issue["identifier"]
        self.store.insert_run(run_id=run_id, repo=self.repo_name, issue_id=issue["id"], issue_key=issue["identifier"],
                              title=title, brief=brief, feedback=feedback, parent_run=parent["run_id"],
                              state="claimed", base_sha=pr["head"]["sha"], branch=parent["branch"],
                              pr_number=parent["pr_number"], pr_url=parent["pr_url"])
        self.log(f"{issue['identifier']} {run_id}: claimed (revise of {parent['run_id']})")
        self.guarded(self.store.run(run_id))

    def feedback(self, issue, parent):
        """Alex's comments newer than the factory's latest comment on this issue, oldest first. The key is
        Alex's, so the factory's own comments are his too: they are told apart by their fixed IDs, for every kind
        and not only those in `notified`: a crash or timeout can lose that record after Linear took the comment."""
        owner = self.linear.viewer_id()
        ours = set()
        for r in self.store.db.execute("SELECT run_id, notified FROM runs WHERE issue_id=?", (issue["id"],)):
            ours.update(comment_id(r["run_id"], k) for k in {*COMMENT_KINDS, *json.loads(r["notified"])})
        comments = sorted(self.linear.issue_comments(issue["id"]), key=lambda c: c["createdAt"])
        cutoff = max((c["createdAt"] for c in comments if c["id"] in ours), default=parent["created_at"])
        picked = [c["body"].strip() for c in comments
                  if c["createdAt"] > cutoff and c["id"] not in ours and not c.get("botActor")
                  and (c.get("user") or {}).get("id") == owner and (c.get("body") or "").strip()]
        return "\n\n---\n\n".join(picked)

    def revise_question(self, issue, parent, why):
        """No attempt used, and the PR's label stays: the PR is still open and watched. Comment first, trigger
        off last, so a crash repeats nothing."""
        seen = self.store.db.execute("SELECT run_id FROM runs WHERE issue_id=? AND reason='revise check' "
                                     "AND label_acked=0", (issue["id"],)).fetchone()
        if seen:
            run = self.store.run(seen["run_id"])
        else:
            run_id = ulid()
            self.store.insert_run(run_id=run_id, repo=self.repo_name, issue_id=issue["id"],
                                  issue_key=issue["identifier"], title=(issue["title"] or "")[:300] or "revise",
                                  state="needs_human", reason="revise check",
                                  parent_run=parent["run_id"] if parent else None)
            run = self.store.run(run_id)
        self.notify(run, "revise", "`factory:revise` did nothing: " + why)
        self.linear.remove_label(issue["id"], self.label_ids[LABEL_REVISE])
        self.store.update(run["run_id"], label_acked=1)
        self.log(f"{issue['identifier']} {run['run_id']}: revise check: {why}")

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
            trigger = LABEL_REVISE if run["parent_run"] else LABEL_TRIGGER
            if trigger in {n["name"] for n in issue["labels"]["nodes"]}:
                self.linear.remove_label(issue["id"], self.label_ids[trigger])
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
                   "repo": self.repo_name, "title": run["title"],
                   "brief": revision_brief(run["brief"], run["feedback"], run["pr_number"]) if run["parent_run"]
                   else run["brief"],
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
                f"build brief or a comment, then add {self.again(run)} again." if declined else
                f"Run `{run_id}` stopped: the proposed change was refused by the checker.\n\nReason: {reason}\n\n"
                f"Nothing was pushed. Fix the brief or the rule, then add {self.again(run)} again."))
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
        if run["parent_run"]:
            message = (f"{run['issue_key']}: revise from Alex's feedback\n\nFactory-Run: {run['run_id']}\n"
                       f"Revises: {run['parent_run']}\n")
        sha = self.gh.make_commit(run["base_sha"], self.gh.commit_tree(run["base_sha"]), entries, message,
                                  run["commit_date"])
        branch = run["branch"] or f"factory/{run['issue_key'].lower()}-{run['run_id'].lower()}"
        self.store.update(run["run_id"], state="committed", expected_sha=sha, branch=branch)

    def step_committed(self, run):
        if run["parent_run"]:
            return self.push_revision(run)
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

    def push_revision(self, run):
        """Fast-forward the PR branch from the commit the revision was built on to the revision. If the branch
        moved meanwhile, nothing is overwritten. Once pushed, the revise run takes over watching the PR."""
        current = self.gh.ref_sha(run["branch"])
        if current == run["base_sha"]:
            current = run["expected_sha"] if self.gh.update_ref(run["branch"], run["expected_sha"]) \
                else self.gh.ref_sha(run["branch"])
        if current != run["expected_sha"]:
            self.finish(run, "needs_human", f"branch {run['branch']} moved during the revise", kind="ref",
                        body=f"Run `{run['run_id']}` stopped: branch `{run['branch']}` no longer points at the "
                             f"commit the revision was built on (`{run['base_sha'][:10]}`), so it wasn't pushed. "
                             f"Nothing was overwritten, and PR #{run['pr_number']} is unchanged.")
            return False
        with self.store.db:
            self.store.db.execute("BEGIN")
            self.store.update(run["run_id"], state="pushed")
            self.store.db.execute("UPDATE runs SET state='done', outcome='revised', reason=?, updated_at=? "
                                  "WHERE run_id=? AND state='pr_open'",
                                  (f"revised by {run['run_id']}", iso(now()), run["parent_run"]))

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
            head = (f"Revision pushed to {run['pr_url']}\n\nRun `{run['run_id']}`, built on `{run['base_sha'][:10]}` "
                    "from your feedback." if run["parent_run"] else
                    f"PR opened: {run['pr_url']}\n\nRun `{run['run_id']}`, base `{run['base_sha'][:10]}`.")
            self.notify(run, "pr", head + "\n\nWhat the builder says it did:\n\n> "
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

    def again(self, run):
        return "`factory:revise`" if run["parent_run"] else "`factory:build`"

    def parent_open(self, run):
        """A revise run's parent still watches the PR (the revise never pushed)."""
        if not run["parent_run"]:
            return False
        parent = self.store.run(run["parent_run"])
        return bool(parent) and parent["state"] == "pr_open"

    def failure_text(self, run_id, kind):
        run = self.store.run(run_id)
        rows = self.store.db.execute("SELECT n, outcome, reason FROM attempts WHERE run_id=? ORDER BY n",
                                     (run_id,)).fetchall()
        lines = "\n".join(f"- attempt {r['n']}: {r['outcome']}: {r['reason'] or ''}" for r in rows)
        pushed = (f"PR #{run['pr_number']} is unchanged." if run["parent_run"] else "Nothing was pushed.")
        return (f"Run `{run_id}` failed after {MAX_ATTEMPTS} attempts. {pushed}\n\n{lines}\n\n"
                f"Add {self.again(run)} again to start a fresh run.")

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

class Crash(BaseException):
    """The process dies here. Not an Exception, so no handler in the dispatcher can swallow it and carry on."""


OWNER = "user-alex"


class Faults:
    """Fail once at a named point: set fail_next, and skip to let that many earlier calls through. `exc` is a
    crash, or Retry for a timeout (with an `_after` op: the write landed, the answer was lost)."""
    fail_next, skip, exc = None, 0, Crash

    def _maybe_fail(self, op, exc=None):
        if self.fail_next == op:
            if self.skip:
                self.skip -= 1
                return
            self.fail_next = None
            raise (exc or self.exc)(op)


class CrashStore(Faults, Store):
    """The real store, able to crash around saving a run state or an attempt's outcome, and to restart."""

    def __init__(self, path):
        self.path = path
        super().__init__(path)

    def reopen(self):
        self.db.close()
        Store.__init__(self, self.path)

    def update(self, run_id, **cols):
        self._maybe_fail(f"save:{cols.get('state')}")
        super().update(run_id, **cols)
        self._maybe_fail(f"save:{cols.get('state')}_after")

    def end_attempt(self, *args):
        self._maybe_fail("end_attempt")
        super().end_attempt(*args)


class FakeLinear(Faults):
    def __init__(self):
        self.issues, self.comments = {}, {}
        self.thread, self.clock = [], 0   # every comment as Linear returns it, in order
        self.label_ids = {n: "L-" + n for n in ALL_LABELS}

    def add(self, key, description, labels=(LABEL_TRIGGER,), state="started", title="Add a thing"):
        self.issues[key] = {"id": "id-" + key, "identifier": key, "title": title, "description": description,
                            "state": {"type": state}, "labels": {"nodes": [{"id": "L-" + n, "name": n}
                                                                           for n in labels]}}

    def labels(self, team):
        return dict(self.label_ids)

    def by_id(self, issue_id):
        return next(i for i in self.issues.values() if i["id"] == issue_id)

    def triggered(self, team, label=LABEL_TRIGGER):
        return [json.loads(json.dumps(i)) for i in self.issues.values()
                if label in {n["name"] for n in i["labels"]["nodes"]}]

    def viewer_id(self):
        return OWNER

    def say(self, key, body, user=OWNER, bot=False, cid=None):
        """A comment that isn't the factory's: Alex's by default. Dated after any run the selftest creates."""
        self.clock += 1
        self.thread.append({"id": cid or f"c-{self.clock}", "issue": "id-" + key, "body": body,
                            "createdAt": f"2099-01-01T00:00:{self.clock:02d}.000Z", "user": {"id": user},
                            "botActor": {"id": "b"} if bot else None})

    def issue_comments(self, issue_id):
        return [dict(c) for c in self.thread if c["issue"] == issue_id]

    def tag(self, key, label):
        self.issues[key]["labels"]["nodes"].append({"id": "L-" + label, "name": label})

    def issue(self, issue_id):
        return json.loads(json.dumps(self.by_id(issue_id)))

    def names(self, key):
        return sorted(n["name"] for n in self.issues[key]["labels"]["nodes"])

    def add_label(self, issue_id, label_id):
        self._maybe_fail("add_label")
        nodes = self.by_id(issue_id)["labels"]["nodes"]
        if label_id not in [n["id"] for n in nodes]:
            nodes.append({"id": label_id, "name": label_id[2:]})
        self._maybe_fail("add_label_after")

    def remove_label(self, issue_id, label_id):
        self._maybe_fail("remove_label")
        i = self.by_id(issue_id)
        i["labels"]["nodes"] = [n for n in i["labels"]["nodes"] if n["id"] != label_id]
        self._maybe_fail("remove_label_after")

    def comment(self, issue_id, cid, body):
        self._maybe_fail("comment")
        if cid not in self.comments:
            key = self.by_id(issue_id)["identifier"]
            self.say(key, body, cid=cid)   # the factory posts with Alex's key
        self.comments.setdefault(cid, (issue_id, body))
        self._maybe_fail("comment_after")


class FakeGitHub(Faults):
    def __init__(self, base):
        self.base, self.refs, self.prs, self.commits, self.trees = base, {}, [], {}, {}
        self.merged_head, self.parents = None, {}

    def base_sha(self, branch):
        return self.base

    def commit_tree(self, sha):
        return "tree-" + sha[:7]

    def make_commit(self, base_sha, base_tree, entries, message, date):
        return GitHub.make_commit(self, base_sha, base_tree, entries, message, date)   # the real two POSTs

    def _call(self, method, path, body):
        """The two POSTs of make_commit. Like git, the SHA is a hash of everything sent."""
        op = {"/git/trees": "tree", "/git/commits": "commit"}[path]
        self._maybe_fail(op)
        sha = hashlib.sha1(json.dumps([op, body]).encode()).hexdigest()
        if op == "tree":
            self.trees[sha] = body["tree"]
        else:
            self.commits[sha], self.parents[sha] = self.trees[body["tree"]], body["parents"][0]
        self._maybe_fail(op + "_after")
        return 201, {"sha": sha}

    def ref_sha(self, branch):
        self._maybe_fail("ref_lookup", Retry)
        return self.refs.get(branch)

    def create_ref(self, branch, sha):
        self._maybe_fail("create_ref")
        if branch in self.refs:
            return False
        self.refs[branch] = sha
        self._maybe_fail("create_ref_after")
        return True

    def update_ref(self, branch, sha):
        self._maybe_fail("update_ref")
        if self.refs.get(branch) != self.parents.get(sha):
            return False
        self.refs[branch] = sha
        for p in self.prs:
            if p["head"]["ref"] == branch and p["state"] == "open":
                p["head"]["sha"] = sha
                p["commits"] += 1
        self._maybe_fail("update_ref_after")
        return True

    def delete_ref(self, branch):
        self._maybe_fail("delete_ref")
        self.refs.pop(branch, None)
        self.deleted = getattr(self, "deleted", 0) + 1

    def set_issue_body(self, number, body):
        self._maybe_fail("issue_body", Retry)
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
            outputs["req"] = req
            mode = outputs["next"] or "ok"
            if mode == "crash":
                raise Crash("builder")
            if mode == "revise":
                return {"status": "ok", "usage": {"num_turns": 2}, "output": {
                    "status": "done", "summary": "Renamed as asked.", "edits": [
                        {"op": "replace", "path": "src/tool.py", "old": "return 2", "new": "return 3"}]}}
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
            store = CrashStore(os.path.join(root, name + ".sqlite"))
            lin, gh = FakeLinear(), FakeGitHub(base)
            runs = os.path.join(root, name + "-runs")
            os.makedirs(runs)
            d = Dispatcher(store, gh, lin, builder, cfg, "esep", "tok", runs, mirror, log=lambda *_: None)
            return d, store, lin, gh

        def tick(d):
            d.built_this_tick = False
            d.tick()

        def crash_tick(d, who, op, skip=0, during=None, after=None, clean=3, exc=Crash):
            """One tick that dies at `op` (builder mode `during`), a restart on the saved database, then `clean`
            ticks 10 minutes later (builder mode `after`). Returns whether the failure really happened."""
            global now
            outputs["next"] = "crash" if who == "builder" else during
            if who != "builder":
                fake = {"lin": d.linear, "gh": d.gh, "store": d.store}[who]
                fake.fail_next, fake.skip, fake.exc = op, skip, exc
            try:
                tick(d)
                crashed = exc is Retry and fake.fail_next is None   # the dispatcher handles a Retry itself
            except Crash:
                crashed = True
            d.store.reopen()
            outputs["next"], real_now = after, now
            now = lambda: real_now() + timedelta(minutes=10)
            try:
                for _ in range(clean):
                    tick(d)
            finally:
                now, outputs["next"] = real_now, None
            return crashed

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
        runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
        check("defer: no second run while the first is open", len(runs) == 1 and runs[0]["state"] == "pr_open",
              [r["state"] for r in runs])
        gh.prs[0].update(state="closed")
        tick(d)
        runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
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

        # 9. Crash around every external write, the builder call and each local save that follows one, then clean
        # ticks: no duplicates. (who, op, earlier calls let through, attempts used: a crash before the manifest
        # is saved costs that attempt, and the next one gets its own workspace.)
        points = [("lin", "remove_label", 0, 1), ("lin", "remove_label_after", 0, 1),   # the trigger
                  ("lin", "add_label", 0, 1), ("lin", "add_label_after", 0, 1),         # building
                  ("lin", "add_label", 1, 1), ("lin", "add_label_after", 1, 1),         # pr-open
                  ("lin", "remove_label", 1, 1), ("lin", "remove_label_after", 1, 1),   # building off
                  ("builder", "call", 0, 2), ("store", "end_attempt", 0, 2), ("store", "save:validated", 0, 2),
                  ("gh", "tree", 0, 1), ("gh", "tree_after", 0, 1), ("gh", "commit_after", 0, 1),
                  ("store", "save:committed", 0, 1), ("gh", "create_ref", 0, 1), ("gh", "create_ref_after", 0, 1),
                  ("store", "save:pushed", 0, 1), ("gh", "create_pr", 0, 1), ("gh", "create_pr_after", 0, 1),
                  ("store", "save:pr_open", 0, 1), ("lin", "comment", 0, 1), ("lin", "comment_after", 0, 1)]
        for who, op, skip, used in points:
            d, store, lin, gh = fresh(f"crash-{who}-{op}-{skip}")
            lin.add("YED-10", good_brief)
            crashed = crash_tick(d, who, op, skip)
            runs = store.db.execute("SELECT * FROM runs").fetchall()
            ok = (crashed and len(runs) == 1 and runs[0]["state"] == "pr_open" and len(gh.prs) == 1
                  and list(gh.refs.values()) == [runs[0]["expected_sha"]] == list(gh.commits)
                  and len(lin.comments) == 1 and lin.names("YED-10") == ["factory:pr-open"]
                  and store.attempts(runs[0]["run_id"]) == outputs["req"]["attempt"] == used
                  and not os.listdir(d.runs_root))
            check(f"crash at {who} {op} (call {skip + 1}): recovers with no duplicates", ok,
                  [crashed] + [(r["state"], store.attempts(r["run_id"])) for r in runs]
                  + [len(gh.prs), len(gh.refs), len(gh.commits), len(lin.comments), lin.names("YED-10")])

        # The builder outlives the crash and holds its lock for a tick: waiting costs no attempt.
        d, store, lin, gh = fresh("crash-orphan")
        lin.add("YED-10", good_brief)
        crash_tick(d, "builder", "call", after="busy", clean=1)
        run = store.db.execute("SELECT * FROM runs").fetchone()
        check("crash in builder, old one still running: waits", run["state"] == "building" and not gh.refs
              and store.attempts(run["run_id"]) == 1, run["state"])
        tick(d)
        check("crash in builder, old one gone: builds once", store.run(run["run_id"])["state"] == "pr_open"
              and store.attempts(run["run_id"]) == outputs["req"]["attempt"] == 2 and len(gh.prs) == 1)

        # A crash in every attempt stops at MAX_ATTEMPTS.
        d, store, lin, gh = fresh("crash-always")
        lin.add("YED-10", good_brief)
        died = [crash_tick(d, "builder", "call", clean=0) for _ in range(MAX_ATTEMPTS)]
        tick(d)
        tick(d)
        run = store.db.execute("SELECT * FROM runs").fetchone()
        check("crash in every attempt: failed, said once", all(died) and run["state"] == "failed" and not gh.refs
              and store.attempts(run["run_id"]) == MAX_ATTEMPTS and len(lin.comments) == 1
              and lin.names("YED-10") == ["factory:failed"], (died, run["state"], lin.names("YED-10")))

        # 9a. Crash around the comment and label writes of every other outcome. Clean ticks could build, so a
        # wrongly repeated run would show. (brief, builder mode per tick before, label added, mode in the crash
        # tick, mode after, writes) -> (state, labels, comments, attempts, PRs).
        says, adds, removes = (["comment", "comment_after"], ["add_label", "add_label_after"],
                               ["remove_label", "remove_label_after"])
        outcomes = {
            "failed": ((good_brief, ["error"] * 3, None, None, None, says + adds + removes),
                       ("failed", ["factory:failed"], 1, 3, 0)),
            "needs-human": ((good_brief, ["busy"], None, "hostile", None, says + adds + removes),
                            ("needs_human", ["factory:needs-human"], 1, 1, 0)),
            "brief": (("## Build brief\nChange: x\n", [], None, None, None, says + adds + removes),
                      ("needs_human", ["factory:needs-human"], 1, 0, 0)),
            "canceled": ((good_brief, ["error"], LABEL_CANCEL, None, None, says + removes),
                         ("canceled", [LABEL_CANCEL], 1, 1, 0)),
            "deferred": ((good_brief, [None], LABEL_TRIGGER, None, None, says),
                         ("pr_open", [LABEL_TRIGGER, "factory:pr-open"], 2, 1, 1)),
            "revise-deferred": ((good_brief, ["busy"], LABEL_REVISE, "busy", "busy", says),
                                ("building", ["factory:building", LABEL_REVISE], 1, 0, 0)),
        }
        for name, ((brief, before, label, during, after, ops), want) in outcomes.items():
            for op in ops:
                d, store, lin, gh = fresh(f"crash-{name}-{op}")
                lin.add("YED-16", brief)
                for outputs["next"] in before:
                    tick(d)
                if label:
                    lin.tag("YED-16", label)
                crashed = crash_tick(d, "lin", op, during=during, after=after)
                runs = store.db.execute("SELECT * FROM runs").fetchall()
                got = (runs[0]["state"], lin.names("YED-16"), len(lin.comments), store.attempts(runs[0]["run_id"]),
                       len(gh.prs))
                check(f"{name}, crash at {op}: recovers with no duplicates", crashed and len(runs) == 1
                      and got == want and len(gh.refs) == want[4] and runs[0]["pending"] is None,
                      (crashed, len(runs), got, runs[0]["pending"]))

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

        # 13. Revise loop (YED-655).
        def pr_head_commit():
            """The PR head as a real commit in the source repo (the fake GitHub's commits aren't real), so the
            revise can export it. Same change the builder made: return 2, echo hello."""
            with open(os.path.join(src, "src", "tool.py"), "w") as f:
                f.write("def main():\n    return 2\n")
            with open(os.path.join(src, "run.sh"), "w") as f:
                f.write("#!/bin/sh\necho hello\n")
            run_git("add", "-A")
            run_git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "pr head")
            sha = subprocess.run(["git", "-C", src, "rev-parse", "HEAD"], stdout=subprocess.PIPE,
                                 check=True).stdout.decode().strip()
            run_git("branch", "-f", "pr-head", sha)   # reachable, so the mirror's fetch brings it
            run_git("reset", "-q", "--hard", base)
            return sha

        head_sha = pr_head_commit()

        def opened(name, key="YED-20"):
            d, store, lin, gh = fresh(name)
            lin.add(key, good_brief)
            tick(d)
            parent = store.db.execute("SELECT * FROM runs").fetchone()
            gh.refs[parent["branch"]] = head_sha
            gh.prs[0]["head"]["sha"] = head_sha
            gh.parents[head_sha] = base
            return d, store, lin, gh, parent

        d, store, lin, gh, parent = opened("revise")
        lin.say("YED-20", "An outsider's idea: delete everything.", user="someone-else")
        lin.say("YED-20", "Automation noise.", bot=True)
        lin.say("YED-20", "Return 3, not 2.")
        lin.tag("YED-20", LABEL_REVISE)
        outputs["next"] = "revise"
        tick(d)
        outputs["next"] = None
        runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
        child = runs[-1]
        brief = outputs["req"]["brief"]
        check("revise: one new run, pushed and watching the same PR", len(runs) == 2 and child["state"] == "pr_open"
              and child["parent_run"] == parent["run_id"] and child["pr_number"] == parent["pr_number"]
              and len(gh.prs) == 1, [(r["state"], r["parent_run"]) for r in runs])
        check("revise: parent handed over", runs[0]["state"] == "done" and runs[0]["outcome"] == "revised",
              dict(runs[0]))
        check("revise: built on the PR head, branch fast-forwarded", child["base_sha"] == head_sha
              and gh.refs[parent["branch"]] == child["expected_sha"] and gh.parents[child["expected_sha"]] == head_sha)
        check("revise: brief has the brief and Alex's comment only",
              "src/tool.py" in brief and "Return 3, not 2." in brief and "## Revision" in brief
              and "outsider" not in brief and "noise" not in brief and "PR opened" not in brief, brief)
        check("revise: labels", lin.names("YED-20") == ["factory:pr-open"], lin.names("YED-20"))
        check("revise: one revision comment", sum("Revision pushed" in b for _, b in lin.comments.values()) == 1)
        check("revise: attempt counted", store.attempts(child["run_id"]) == 1)
        tick(d)
        check("revise: second tick no duplicates", len(store.db.execute("SELECT * FROM runs").fetchall()) == 2
              and len(lin.comments) == 2)
        gh.prs[0].update(state="closed", merged_at="x")
        tick(d)
        child = store.run(child["run_id"])
        check("revise: merge finishes the revise run", child["state"] == "done" and child["outcome"] == "merged"
              and parent["branch"] not in gh.refs, dict(child))

        # Only comments newer than the factory's last one count: a second revise needs new feedback. Run IDs here
        # share a millisecond and sort backwards, so anything that takes the last ID for the latest run fails.
        real_ulid, left = ulid, iter(range(10 ** 6, 0, -1))
        globals()["ulid"] = lambda: f"01SAMEMS00{next(left):016d}"
        d, store, lin, gh, parent = opened("revise-none")
        lin.say("YED-20", "Too early: written before nothing.", user="someone-else")
        lin.tag("YED-20", LABEL_REVISE)
        tick(d)
        tick(d)
        runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
        check("revise without feedback: asks once, builds nothing, PR still watched",
              [r["state"] for r in runs] == ["pr_open", "needs_human"] and runs[1]["reason"] == "revise check"
              and sum("nothing to revise" in b for _, b in lin.comments.values()) == 1
              and lin.names("YED-20") == ["factory:pr-open"] and store.attempts(runs[1]["run_id"], False) == 0,
              ([r["state"] for r in runs], lin.names("YED-20")))
        lin.say("YED-20", "Return 3.")
        lin.tag("YED-20", LABEL_REVISE)
        outputs["next"] = "revise"
        tick(d)
        outputs["next"] = None
        check("revise after the question: the new comment counts",
              store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()[-1]["state"] == "pr_open"
              and "Return 3." in outputs["req"]["brief"] and "Too early" not in outputs["req"]["brief"])
        ids = [ulid(), ulid()]
        for i in ids:
            store.insert_run(run_id=i, repo="esep", issue_id="same-ms", issue_key="YED-22", title="t", state="pr_open")
        check("same-millisecond run IDs: the latest run is the last one inserted", ids[1] < ids[0]
              and [r["run_id"] for r in store.active_all("same-ms")] == ids, ids)
        globals()["ulid"] = real_ulid

        d, store, lin, gh = fresh("revise-nopr")
        lin.add("YED-21", good_brief, labels=(LABEL_REVISE,))
        lin.say("YED-21", "Change it.")
        tick(d)
        runs = store.db.execute("SELECT * FROM runs").fetchall()
        check("revise with no factory PR: asks, no build", len(runs) == 1 and runs[0]["state"] == "needs_human"
              and "no open factory PR" in json.dumps(list(lin.comments.values())) and lin.names("YED-21") == [])

        d, store, lin, gh, parent = opened("revise-closed")
        gh.prs[0].update(state="closed")
        lin.say("YED-20", "Fix it.")
        lin.tag("YED-20", LABEL_REVISE)
        tick(d)
        runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
        check("revise on a closed PR: asks, nothing built", not any(r["feedback"] for r in runs)
              and runs[-1]["reason"] == "revise check" and len(gh.prs) == 1, [dict(r) for r in runs])

        # The branch moves while the revise builds: nothing is overwritten and the parent keeps watching.
        d, store, lin, gh, parent = opened("revise-moved")
        lin.say("YED-20", "Return 3.")
        lin.tag("YED-20", LABEL_REVISE)
        orig_update = gh.update_ref
        gh.update_ref = lambda b, s: (gh.refs.__setitem__(b, "alex-pushed"), False)[1]
        outputs["next"] = "revise"
        tick(d)
        outputs["next"] = None
        gh.update_ref = orig_update
        runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
        check("revise, branch moved: needs_human, not overwritten, parent still watches",
              runs[-1]["state"] == "needs_human" and gh.refs[parent["branch"]] == "alex-pushed"
              and runs[0]["state"] == "pr_open", [r["state"] for r in runs])

        # Crash around the branch update, then clean ticks: one revision, parent handed over once.
        # save:pushed_after dies inside the hand-over transaction: both rows change or neither does.
        for who, op in (("gh", "update_ref"), ("gh", "update_ref_after"), ("store", "save:pushed"),
                        ("store", "save:pushed_after")):
            d, store, lin, gh, parent = opened("revise-crash-" + op)
            lin.say("YED-20", "Return 3.")
            lin.tag("YED-20", LABEL_REVISE)
            crashed = crash_tick(d, who, op, during="revise", after="revise")
            runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
            check(f"revise crash at {op}: recovers once", crashed and [r["state"] for r in runs] == ["done", "pr_open"]
                  and gh.refs[parent["branch"]] == runs[1]["expected_sha"] and gh.prs[0]["commits"] == 2
                  and sum("Revision pushed" in b for _, b in lin.comments.values()) == 1
                  and store.attempts(runs[1]["run_id"]) == 1, [crashed] + [r["state"] for r in runs])

        # Crash while answering a revise that has nothing to go on: still one answer and no build. A later revise,
        # again with no feedback, is a new request and gets its own answer (the None row is the no-crash control).
        for op, exc in [(None, Crash)] + [(o, e) for e in (Crash, Retry) for o in says + removes]:
            d, store, lin, gh, parent = opened(f"revise-check-{op}-{exc.__name__}")
            lin.tag("YED-20", LABEL_REVISE)
            crashed = crash_tick(d, "lin", op, during="revise", after="revise", exc=exc)
            runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
            got = ([r["state"] for r in runs], sum("nothing to revise" in b for _, b in lin.comments.values()),
                   lin.names("YED-20"), len(gh.commits))
            check(f"revise check, {exc.__name__} at {op}: one answer, nothing built", crashed == bool(op)
                  and got == (["pr_open", "needs_human"], 1, ["factory:pr-open"], 1),
                  (crashed, got, [r["feedback"] for r in runs]))
            lin.tag("YED-20", LABEL_REVISE)
            tick(d)
            answers = sum("nothing to revise" in b for _, b in lin.comments.values())
            check(f"revise check, {exc.__name__} at {op}: the next revise is answered too", answers == 2
                  and lin.names("YED-20") == ["factory:pr-open"], (answers, lin.names("YED-20")))

        # Linear takes another kind of comment, then times out, with `factory:revise` waiting: the same tick reads
        # the thread before that comment is recorded. It's still the factory's, so there's nothing to revise from.
        for kind in ("pr", "failed"):
            if kind == "pr":
                d, store, lin, gh = fresh("timeout-pr")
                lin.add("YED-20", good_brief)
                before = ["busy"]
            else:
                d, store, lin, gh, parent = opened("timeout-failed")
                lin.say("YED-20", "Return 3.")
                lin.tag("YED-20", LABEL_REVISE)
                before = ["error"] * 3
            for outputs["next"] in before:
                tick(d)
            lin.tag("YED-20", LABEL_REVISE)
            fired = crash_tick(d, "lin", "comment_after", after="revise", exc=Retry)
            runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
            want = {"pr": ["pr_open", "needs_human"], "failed": ["pr_open", "failed", "needs_human"]}[kind]
            check(f"timeout after the {kind} comment: not read as feedback", fired and [r["state"] for r in runs] == want
                  and runs[-1]["reason"] == "revise check" and len(gh.commits) == 1 and len(lin.comments) == len(want)
                  and lin.comments.get(comment_id(runs[-2]["run_id"], kind)) is not None,
                  (fired, [(r["state"], r["feedback"]) for r in runs], len(lin.comments)))
        with open(os.path.abspath(__file__), encoding="utf-8") as f:
            code = f.read().split("\nclass Crash(")[0]
        kinds = set(re.findall(r'kind="([\w-]+)"|notify\([^,()]+, "([\w-]+)"|issue, "(canceled)"', code))
        check("every comment kind posted is in COMMENT_KINDS", {"".join(k) for k in kinds} == set(COMMENT_KINDS),
              {"".join(k) for k in kinds} ^ set(COMMENT_KINDS))

        # Cancel before the push: the PR stays open, labelled and watched.
        d, store, lin, gh, parent = opened("revise-cancel")
        lin.say("YED-20", "Return 3.")
        lin.tag("YED-20", LABEL_REVISE)
        outputs["next"] = "error"
        tick(d)
        outputs["next"] = None
        lin.tag("YED-20", LABEL_CANCEL)
        tick(d)
        runs = store.db.execute("SELECT * FROM runs ORDER BY rowid").fetchall()
        check("revise canceled: parent still watches, pr-open label back",
              [r["state"] for r in runs] == ["pr_open", "canceled"] and "factory:pr-open" in lin.names("YED-20")
              and gh.refs[parent["branch"]] == head_sha, ([r["state"] for r in runs], lin.names("YED-20")))

        # An old database gains the revise columns.
        old = os.path.join(root, "old.sqlite")
        con = sqlite3.connect(old)
        con.executescript(SCHEMA)   # the pre-revise schema: no parent_run or feedback
        con.close()
        cols = {r[1] for r in Store(old).db.execute("PRAGMA table_info(runs)")}
        check("migration: revise columns added", {"parent_run", "feedback"} <= cols, cols)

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
