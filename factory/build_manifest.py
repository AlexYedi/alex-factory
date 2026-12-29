#!/usr/bin/env python3
"""Check a builder's proposed edits as hostile input and apply them to a clean tree.

The builder (factory_build.py, run as claugemdex) returns edits as data. This
module is the trusted side: the dispatcher runs it as Alex before anything is
committed. It never executes the content, never follows a symlink, and rejects
rather than repairs: a path that needs normalising, a replace string that
matches twice, or a file over a limit all stop the run with a reason, which
becomes needs_human.

Python 3.9 compatible: the mini's /usr/bin/python3 is 3.9.
"""
import collections
import difflib
import fnmatch
import json
import os
import re
import stat
import sys
import unicodedata

MAX_EDITS = 200
MAX_FILES = 50
MAX_CHANGED_LINES = 2000
MAX_BYTES = 500_000
MAX_SUMMARY = 1500
MAX_PATH = 300

# Any path component, case-folded. `.git` anywhere also covers nested repos.
DENY_COMPONENTS = {".git", ".claude"}
# A repo may open named code folders under .claude (ESEP keeps its scripts in
# .claude/scripts/). Settings, hooks, agents, skills and commands stay closed:
# they are instructions or config for later agents, not code CI tests.
CLAUDE_NEVER = [".claude/settings*", ".claude/hooks/**", ".claude/agents/**", ".claude/skills/**",
                ".claude/commands/**", ".claude/references/**", ".claude/.state/**"]
# First component, case-folded.
DENY_TOP = {".github"}
# Last component (file name), case-folded, fnmatch.
DENY_NAMES = ["claude.md", "claude.local.md", ".mcp.json", ".gitattributes", ".gitmodules",
              ".gitignore", ".env", ".env.*", "*.pem", "*.key", "*.p12", "id_rsa*", "id_ed25519*",
              ".npmrc", ".netrc", ".pypirc", ".gitleaks.toml", ".gitleaksignore"]   # scanner config: read from head by secret-scan
# Trojan-source controls and other invisible formatting are never valid in source.
HIDDEN = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
SECRETS = [
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("github fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}")),
    ("slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("aws key id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("linear key", re.compile(r"\blin_api_[A-Za-z0-9]{20,}")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]
OPS = {"replace": {"op", "path", "old", "new"},
       "create": {"op", "path", "content"},
       "delete": {"op", "path"}}


class ManifestError(Exception):
    """The manifest is refused. The message is the reason shown to Alex."""


def check_path(path, extra_deny=(), allow_claude=()):
    """Return the path unchanged if it is safe to write, else raise ManifestError.

    Refuses instead of normalising: a path that is not already plain, relative,
    NFC and inside the repo is a sign of a trick, not a typo to fix.
    """
    if not isinstance(path, str) or not path or len(path) > MAX_PATH:
        raise ManifestError("path missing or too long")
    if unicodedata.normalize("NFC", path) != path:
        raise ManifestError(f"path not NFC-normalised: {path!r}")
    if HIDDEN.search(path) or "\\" in path or path.startswith("/") or path.endswith("/"):
        raise ManifestError(f"path not a plain relative path: {path!r}")
    parts = path.split("/")
    if any(p in ("", ".", "..") or p != p.strip() or p.endswith(".") for p in parts):
        raise ManifestError(f"path has an empty, dot or padded component: {path!r}")
    folded = [p.casefold() for p in parts]
    joined = "/".join(folded)
    denied = DENY_COMPONENTS.intersection(folded)
    if denied == {".claude"} and folded[0] == ".claude" and folded.count(".claude") == 1 \
            and any(fnmatch.fnmatchcase(joined, pat.casefold()) for pat in allow_claude) \
            and not any(fnmatch.fnmatchcase(joined, pat) for pat in CLAUDE_NEVER):
        denied = set()
    if folded[0] in DENY_TOP or denied:
        raise ManifestError(f"path is in a protected area: {path}")
    if any(fnmatch.fnmatchcase(folded[-1], pat) for pat in DENY_NAMES):
        raise ManifestError(f"path is a protected file: {path}")
    for pat in extra_deny:
        if fnmatch.fnmatchcase(joined, pat.casefold()):
            raise ManifestError(f"path matches the repo's protected pattern {pat}: {path}")
    return path


def added_lines(text, base):
    """The lines of `text` that the edit adds: every line, minus as many copies of each line as `base` already has.

    Split on "\n" only: str.splitlines() also breaks on \x0b, \x0c and \x1c-\x1e, which would hide those
    characters from the checks. Lines already on main pass unchanged (a file may hold invisible characters on
    purpose, e.g. a normaliser's strip table or a test fixture: YED-510 was refused for that, 29 Dec), while any
    line the builder writes or changes is checked in full, so it can't add one."""
    if base is None:
        return text
    have = collections.Counter(base.split("\n"))
    out = []
    for line in text.split("\n"):
        if have[line] > 0:
            have[line] -= 1
        else:
            out.append(line)
    return "\n".join(out)


def check_text(text, path, base=None):
    if not isinstance(text, str):
        raise ManifestError(f"{path}: content is not a string")
    new = added_lines(text, base)
    if HIDDEN.search(new):
        raise ManifestError(f"{path}: content has control or invisible characters")
    for name, pattern in SECRETS:
        if pattern.search(new):
            raise ManifestError(f"{path}: content looks like a {name}")


def read_base(base_dir, path):
    """Return the base file's text, or None if it does not exist. Never follows a link."""
    full = os.path.join(base_dir, *path.split("/"))
    # Every parent must be a real directory, so a planted symlinked dir can't redirect a read.
    # Folder names must match exactly too: on a case-insensitive disk `.Claude/Scripts/x` would read the real
    # `.claude/scripts/x` and then commit a second, differently cased copy.
    current = base_dir
    for part in path.split("/")[:-1]:
        try:
            names = os.listdir(current)
        except FileNotFoundError:
            return None
        if part not in names:
            if any(n.casefold() == part.casefold() for n in names):
                raise ManifestError(f"{path}: folder {part!r} differs only in case from an existing one")
            return None
        current = os.path.join(current, part)
        if not stat.S_ISDIR(os.lstat(current).st_mode):
            raise ManifestError(f"{path}: a parent is not a plain directory")
    # Exact-name check: macOS file systems ignore case, so open() alone would
    # quietly treat readme.MD as README.md.
    name = path.split("/")[-1]
    try:
        names = os.listdir(current)
    except FileNotFoundError:
        return None
    if name not in names:
        if any(n.casefold() == name.casefold() for n in names):
            raise ManifestError(f"{path}: differs only in case from an existing file")
        return None
    try:
        fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        raise ManifestError(f"{path}: not a plain file")
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ManifestError(f"{path}: not a plain file")
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ManifestError(f"{path}: base file over {MAX_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ManifestError(f"{path}: base file is not UTF-8 text")


def apply(output, base_dir, extra_deny=(), allow_claude=()):
    """Check the builder's structured output and return the change set.

    Returns {"summary": str, "files": {path: new_text or None for a delete},
    "stats": {...}}. Raises ManifestError with a reason on anything doubtful.
    """
    if not isinstance(output, dict) or set(output) - {"status", "summary", "edits", "reason"}:
        raise ManifestError("output is not the expected object")
    if output.get("status") != "done":
        reason = str(output.get("reason") or "no reason given")[:MAX_SUMMARY]
        raise ManifestError(f"builder declined: {reason}")
    summary = output.get("summary")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > MAX_SUMMARY:
        raise ManifestError("summary missing or too long")
    edits = output.get("edits")
    if not isinstance(edits, list) or not edits or len(edits) > MAX_EDITS:
        raise ManifestError("edits missing, empty or too many")

    state = {}  # path -> text, or None once deleted
    base = {}
    for i, edit in enumerate(edits):
        if not isinstance(edit, dict) or edit.get("op") not in OPS or set(edit) != OPS[edit["op"]]:
            raise ManifestError(f"edit {i}: not a well-formed replace, create or delete")
        path = check_path(edit["path"], extra_deny, allow_claude)
        if path not in base:
            base[path] = read_base(base_dir, path)
            if any(p != path and p.casefold() == path.casefold() for p in base):
                raise ManifestError(f"{path}: two edits name the same file in different case")
        current = state.get(path, base[path])
        op = edit["op"]
        if op == "replace":
            old, new = edit["old"], edit["new"]
            if current is None:
                raise ManifestError(f"{path}: replace on a file that does not exist")
            if not isinstance(old, str) or not old or not isinstance(new, str):
                raise ManifestError(f"{path}: replace needs a non-empty old string")
            count = current.count(old)
            if count != 1:
                raise ManifestError(f"{path}: old string found {count} times, needs exactly 1")
            state[path] = current.replace(old, new, 1)
        elif op == "create":
            if current is not None:
                raise ManifestError(f"{path}: create on a file that already exists")
            state[path] = edit["content"]
        else:
            if current is None:
                raise ManifestError(f"{path}: delete on a file that does not exist")
            state[path] = None

    files, changed_lines, total_bytes = {}, 0, 0
    for path, text in state.items():
        if text == base[path]:
            continue
        if text is not None:
            check_text(text, path, base[path])
            total_bytes += len(text.encode("utf-8"))
        before = (base[path] or "").splitlines()
        after = (text or "").splitlines()
        changed_lines += sum(1 for line in difflib.unified_diff(before, after, lineterm="", n=0)
                             if line[:1] in "+-" and not line.startswith(("+++", "---")))
        files[path] = text
    if not files:
        raise ManifestError("edits change nothing")
    if len(files) > MAX_FILES:
        raise ManifestError(f"{len(files)} files changed, limit {MAX_FILES}")
    if changed_lines > MAX_CHANGED_LINES:
        raise ManifestError(f"{changed_lines} lines changed, limit {MAX_CHANGED_LINES}")
    if total_bytes > MAX_BYTES:
        raise ManifestError(f"{total_bytes} bytes of new content, limit {MAX_BYTES}")
    return {"summary": summary, "files": files,
            "stats": {"files": len(files), "changed_lines": changed_lines, "bytes": total_bytes}}


def selftest():
    import tempfile
    failed = 0
    cases = 0

    def expect(name, fn, error=None):
        nonlocal failed, cases
        cases += 1
        try:
            result = fn()
        except ManifestError as exc:
            if error and error in str(exc):
                return None
            print(f"FAIL {name}: unexpected refusal: {exc}")
            failed += 1
            return None
        if error:
            print(f"FAIL {name}: expected refusal containing {error!r}")
            failed += 1
        return result

    with tempfile.TemporaryDirectory() as base:
        os.makedirs(os.path.join(base, "src"))
        with open(os.path.join(base, "src", "app.py"), "w") as f:
            f.write("def f():\n    return 1\n\ndef g():\n    return 1\n")
        with open(os.path.join(base, "README.md"), "w") as f:
            f.write("# Readme\n")
        # A file that holds invisible characters and a fake token on purpose (a strip table, a test fixture).
        tok = "ghp_" + "b" * 36
        with open(os.path.join(base, "src", "norm.py"), "w", encoding="utf-8") as f:
            f.write('ZW = "\u200b\u200d"\nFIXTURE = "' + tok + '"\nLIMIT = 1\n')
        os.symlink("/etc/hosts", os.path.join(base, "link.txt"))
        os.symlink("/etc", os.path.join(base, "linkdir"))

        def out(*edits, **kw):
            o = {"status": "done", "summary": "s", "edits": list(edits)}
            o.update(kw)
            return o

        def rep(path, old, new):
            return {"op": "replace", "path": path, "old": old, "new": new}

        def new(path, content="x\n"):
            return {"op": "create", "path": path, "content": content}

        ok = expect("replace+create", lambda: apply(out(
            rep("src/app.py", "def f():\n    return 1", "def f():\n    return 2"),
            new("tests/test_app.py", "def test():\n    assert True\n")), base))
        if ok and (ok["stats"]["files"] != 2 or "return 2" not in ok["files"]["src/app.py"]):
            print("FAIL replace+create: wrong result")
            failed += 1
        expect("sequential replaces on one file", lambda: apply(out(
            rep("src/app.py", "def f", "def f2"), rep("src/app.py", "def g", "def g2")), base))
        expect("delete", lambda: apply(out({"op": "delete", "path": "README.md"}), base))
        expect("ambiguous replace", lambda: apply(out(rep("src/app.py", "return 1", "return 3")), base), "2 times")
        expect("missing old", lambda: apply(out(rep("src/app.py", "nope", "x")), base), "0 times")
        expect("create existing", lambda: apply(out(new("README.md")), base), "already exists")
        expect("case collision", lambda: apply(out(new("readme.MD")), base), "only in case")
        expect("folder case differs (replace)", lambda: apply(out(rep("SRC/app.py", "def f", "def h")), base),
               "differs only in case")
        expect("folder case differs (create)", lambda: apply(out(new("Src/new.py")), base), "differs only in case")
        expect("same file two cases", lambda: apply(out(new("a/X.py"), new("a/x.py")), base), "different case")
        for bad, why in [("../x", "dot"), ("/etc/passwd", "plain relative"), ("a//b", "empty"),
                         ("a\\b", "plain relative"), (".github/workflows/x.yml", "protected"),
                         (".GitHub/x", "protected"), ("sub/.Git/config", "protected"),
                         (".claude/settings.json", "protected"), ("docs/CLAUDE.md", "protected file"),
                         (".mcp.json", "protected file"), (".gitattributes", "protected file"),
                         ("config/.env.local", "protected file"), ("certs/k.PEM", "protected file"), (".gitleaks.toml", "protected file"), ("sub/.GitleaksIgnore", "protected file"),
                         ("cafe\u0301.py", "NFC"), ("a\u202eb.py", "plain relative"),
                         ("dir./x", "dot or padded"), (" a/x", "padded")]:
            expect(f"path {bad!r}", lambda bad=bad: apply(out(new(bad)), base), why)
        sc = [".claude/scripts/**"]
        expect("allowed .claude/scripts", lambda: apply(out(new(".claude/scripts/tool.py")), base, (), sc))
        expect(".claude/scripts closed by default", lambda: apply(out(new(".claude/scripts/tool.py")), base), "protected")
        expect(".claude/settings never", lambda: apply(out(new(".claude/settings.json")), base, (), [".claude/**"]), "protected")
        expect(".claude/hooks never", lambda: apply(out(new(".claude/hooks/x.sh")), base, (), [".claude/**"]), "protected")
        expect("nested .claude never", lambda: apply(out(new(".claude/scripts/.claude/x")), base, (), sc), "protected")
        expect("allow still honours extra deny", lambda: apply(out(new(".claude/scripts/spine_client.py")), base,
                                                                [".claude/scripts/spine_*"], sc), "protected pattern")
        expect("extra deny", lambda: apply(out(new("privacy/guard.py")), base, ["privacy/**"]), "protected pattern")
        expect("symlink file", lambda: apply(out(rep("link.txt", "localhost", "x")), base), "plain file")
        expect("symlink dir", lambda: apply(out(new("linkdir/x.txt")), base), "not a plain directory")
        expect("bidi in content", lambda: apply(out(new("a.py", "x = 1 \u202e# hi\n")), base), "invisible")
        expect("NUL in content", lambda: apply(out(new("a.py", "x\x00y")), base), "control")
        expect("secret in content", lambda: apply(out(new("a.py", "T='ghp_" + "a" * 36 + "'\n")), base), "github token")
        # Existing lines are main's business; only what the edit adds is checked (YED-510, 29 Dec).
        expect("edit beside existing invisible chars and fixture token", lambda: apply(out(
            rep("src/norm.py", "LIMIT = 1", "LIMIT = 2")), base))
        expect("existing invisible line moved unchanged", lambda: apply(out(
            rep("src/norm.py", 'LIMIT = 1\n', 'LIMIT = 1\nZW2 = ZW\n')), base))
        expect("new invisible char in an edited file", lambda: apply(out(
            rep("src/norm.py", "LIMIT = 1", "LIMIT = 1  # \u202e")), base), "invisible")
        expect("existing invisible line changed", lambda: apply(out(
            rep("src/norm.py", 'ZW = "', 'ZW = "\u2060')), base), "invisible")
        expect("existing invisible line duplicated", lambda: apply(out(
            rep("src/norm.py", "LIMIT = 1", 'LIMIT = 1\nZW = "\u200b\u200d"')), base), "invisible")
        expect("form feed inside an added line", lambda: apply(out(
            rep("src/norm.py", "LIMIT = 1", "LIMIT = 1\x0cX = 2")), base), "control")
        expect("new token in an edited file", lambda: apply(out(
            rep("src/norm.py", "LIMIT = 1", "T = '" + tok.replace("b", "c") + "'")), base), "github token")
        expect("too many files", lambda: apply(out(*[new(f"f{i}.py") for i in range(51)]), base), "limit 50")
        expect("too many lines", lambda: apply(out(new("big.py", "x\n" * 2001)), base), "lines changed")
        expect("declined", lambda: apply({"status": "cannot", "reason": "brief unclear", "summary": "", "edits": []}, base), "brief unclear")
        expect("extra key", lambda: apply(out(new("a.py"), extra=1), base), "expected object")
        expect("malformed edit", lambda: apply(out({"op": "replace", "path": "a.py", "old": "x"}), base), "well-formed")
        expect("no-op", lambda: apply(out(rep("README.md", "# Readme", "# Readme")), base), "change nothing")

    print(f"build_manifest selftest: {'FAILED ' + str(failed) if failed else 'passed'} ({cases} cases)")
    return 1 if failed else 0


def main():
    if sys.argv[1:] == ["--selftest"]:
        return selftest()
    if len(sys.argv) != 3:
        print("usage: build_manifest.py OUTPUT_JSON BASE_DIR | --selftest", file=sys.stderr)
        return 2
    with open(sys.argv[1], encoding="utf-8") as f:
        output = json.load(f)
    try:
        result = apply(output, sys.argv[2])
    except ManifestError as exc:
        print(json.dumps({"ok": False, "reason": str(exc)}))
        return 1
    print(json.dumps({"ok": True, "summary": result["summary"], "stats": result["stats"],
                      "files": sorted(result["files"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
