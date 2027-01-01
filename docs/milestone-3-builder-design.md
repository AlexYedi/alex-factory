# Milestone 3 design: builds dispatched from Linear on the mini, under a separate user

*YED-564 · v2, 2026-12-20, after the three-model council (`council-20261220-094420` in ESEP `.claude/.state/alt/`) · **approved by Alex on 2026-12-20**, including every council amendment. Build in progress.*

## What this milestone delivers

1. You write a `## Build brief` section in a Linear issue and add the label `factory:build`.
2. Within about 10 minutes, the mini builds the change as the unprivileged user `claugemdex`.
3. Your own user then opens the PR as `alexyedi-agent`. The gate reviews it, and you click every merge.

Nothing fails silently:
- Every run's state is mirrored to Linear labels.
- **The start of every Claude session prints a factory status block in the terminal**, so anything stuck or failed gets fixed before new work starts.
- A daily Slack DM sends the same report.
- An outside heartbeat alerts you when the mini goes silent.

**Out of scope:**
- incident intake (cut by the council on 5 Dec);
- the Command Center card (replaced by the terminal block and Slack);
- feeding CI failures back to the builder (a separate milestone, decided after the pilot).

## Rules that hold everywhere

1. **The builder holds only the Claude token.** The GitHub and Linear tokens never reach `claugemdex`.
2. **No agent-written code runs while a token is reachable.** Agent output is data. Trusted code validates it, and only CI ever executes it (the roadmap rule).
3. **Pushing to ESEP is publishing.** ESEP is public, so disclosure happens at `git push`, before the gate or Alex's merge click.
   - The builder sees only the issue title and its `## Build brief` section, never comments or attachments.
   - Adding `factory:build` means "this brief may become public".
   - An issue without a `## Build brief` section goes to `needs_human`.
4. **Fail closed.** A failed lookup means "unknown, retry later", never "absent".

```mermaid
graph TB
  subgraph "Alex's user — trusted, holds secrets"
    L[launchd: run-job.sh build-dispatch, every 10 min] --> D[factory_dispatch.py]
    D <--> DB[(SQLite: runs + attempts, in esep-private)]
    D <-->|"poll label, mirror state labels, comment"| LIN[Linear API]
    D -->|"export tree at base SHA: no .git, no symlinks"| WS[run workspace]
    D -->|"validate manifest, then Git Data API: blobs, tree, commit, create ref, PR"| GH[GitHub: ESEP]
  end
  D -->|"sudo -H -n -u claugemdex factory-build<br/>request + Claude token on stdin"| W
  subgraph "claugemdex — Claude token only, no shell, OS sandbox"
    W["/usr/local/factory/bin/factory-build (root-owned)"] --> A["claude -p: read-only, or Read/Edit/Write if the read-only test fails"]
    A --> M[bounded JSON manifest of proposed changes]
  end
  M --> D
  GH --> G[factory gate + factory-tests]
  G --> AX[Alex merges]
  LIN --> SS["SessionStart hook: factory status block in the terminal"]
  D --> SL[daily Slack DM + heartbeat]
```

## Components

### 1. Dispatcher: `factory_dispatch.py`, run as Alex

- **Locks.** One Python `fcntl.flock` for the dispatcher. The builder wrapper holds a second, independent lock. One build runs at a time.
- **Every tick:**
  1. Check the kill switch (`esep-private/factory/STOP`).
  2. Reconcile (§3).
  3. Pick up new work.
- **Claiming an issue:**
  1. Write `claimed` to SQLite **first**. A ULID is the run ID.
  2. Then swap the label `factory:build` for `factory:building`.
  3. Record that the label swap was acknowledged.
  - `factory:build` is a trigger that is used once. Its absence never cancels a run. Only Done, Canceled or `factory:cancel` does.
  - If you re-apply `factory:build` during an active run, it's deferred and a comment says so. It is never silently used up.
- **Limits:** 3 attempts per run, and a daily build cap that survives restarts. The cap (8) counts attempts per local day on the mini. When it is used up and issues are waiting, the session hooks (`factory_report.py hook` and `prompt`) ask Alex once per session whether to raise it; only his yes runs `factory_dispatch.py raise-cap N`, which lasts until the mini's midnight and is kept in `runs.sqlite` (`cap_raises`). Added 30 Dec at Alex's request.
- **Source:** it exports the repo tree at the pinned base SHA with no `.git`, no symlinks and nothing from outside the tree (none of the `.env` links that worktrees have) into `~claugemdex/runs/<run>/<attempt>/`, outside any git tree.
- **Publication**, after the manifest passes validation (§2):
  1. Build the commit with the GitHub Git Data API: blobs, then a tree on the base tree, then a commit with a `Factory-Run: <run>` trailer.
  2. Store the expected commit SHA.
  3. Create the branch `factory/yed-NNN-<run>`. This fails if the branch exists, which makes it a create-only-if-missing step.
  4. Open the PR through the REST API with a **fixed template**: issue key, run ID, base SHA, file count and `Refs YED-NNN`. The agent writes no text in it.
- **Linear comment:** uses a client-supplied ID derived from the run ID, so a retry can't post twice. **Verified on day 1:** Linear rejects a UUIDv5 but accepts a deterministic ID with the v4 shape (`uuid.UUID(bytes=sha256(run:kind)[:16], version=4)`). A second create with the same ID returns `conflict on insert of Comment`, and the issue keeps exactly one copy. The dispatcher treats that conflict as success. A short private summary from the model may go in this comment, because Linear is private and the public PR is not.

### 2. Builder: `factory-build`, run as claugemdex

- **Ownership.** The script is root-owned, as is its whole path, its interpreter (`/usr/bin/python3 -I`) and the `claude` binary it calls (its real path, with `DISABLE_AUTOUPDATER=1`). `~claugemdex` is root-owned too, with only `~/runs` writable.
- **Startup.** It rejects any command-line argument. It reads the whole request from stdin before starting a child process, then runs `env -i` with `umask 077`, `GIT_CEILING_DIRECTORIES=<run dir>` and a fresh `CLAUDE_CONFIG_DIR` per attempt. A 45-minute timeout applies.
- **The agent:** `claude -p --strict-mcp-config --setting-sources ""`, with a root-owned settings file: `disableAllHooks`, deny-all outside the workspace, no MCP, no web.
  - **Preferred mode, if the day-1 test passes:** tools `Read, Glob, Grep` only. The model returns its proposed edits as structured data: a path, the expected original hash and an exact replacement, or the content of a new file, or a deletion. This meets ESEP's invariant "no agent that reads untrusted text holds write tools" as written.
  - **Fallback:** `Read, Edit, Write, Glob, Grep` inside the macOS sandbox (`sandbox-exec`). The wrapper then emits a manifest of final file contents and deletions.
- **OS sandbox.** It denies writes outside the run folder, reads under `/Users` and `/private/tmp` outside it, and local or LAN network access. If the sandbox fails to start, the run doesn't start. Testing it is time-boxed to 3 hours. It's tested with a plain script as well as through the model, because a model declining to act proves nothing. If it can't be made to hold, Alex decides whether the pilot runs on application-level rules alone.
- **Output:** one bounded JSON manifest on stdout.

**Manifest validation.** The dispatcher treats the manifest as hostile:
- **Paths** are case-folded and NFC-normalised, and must be relative and inside the repo.
- **Rejected paths:** `.git/**`, `.github/**`, `.claude/**`, `**/CLAUDE.md`, `.mcp.json`, `.gitattributes`, `.gitmodules`, private-file patterns, privacy guards and data contracts.
- **Content:** UTF-8 text only. No binaries, symlinks or mode changes.
- **Limits:** at most 50 files, 2,000 changed lines and 500 KB.
- **Secrets:** a token-pattern scan.
- **Any failure** puts the run in `needs_human` with the reason.

### 3. Run states and recovery

```
claimed → building → validated (manifest saved) → committed (SHA saved) → pushed → pr_open → done
          ↘ quota_wait(retry_at) → building
          ↘ failed(reason) | needs_human(reason)
notified (the Linear comment) is tracked separately from the run state
```

- **Phase A never re-runs once a manifest is saved.**
- **Each attempt** gets a new workspace; a half-written one is never reused.
- **A builder that outlives a crashed dispatcher** holds its own lock. The new dispatcher waits for it, and the old builder can't publish anything.

| Found on restart | Action |
|---|---|
| `claimed`, label not yet swapped | Swap the label; the request isn't lost |
| `building`, builder lock free, no manifest | New attempt, up to 3 |
| `validated`, no commit | Build the commit from the saved manifest |
| `committed`, ref absent (confirmed, not a lookup error) | Create the ref |
| Ref present with the expected SHA | Find the PR by exact head ref across **all** states; create it if it's missing |
| Ref present with a different SHA | `needs_human`, never overwrite |
| PR closed without merging | `done(closed)`, never recreate |
| Any GitHub or Linear lookup error | Retry next tick; never treat it as absent |

Every transition updates the issue's status label (`factory:building`, `factory:pr-open`, `factory:needs-human`, `factory:failed`, `factory:quota-wait`). The status block (§4) reads those labels.

### 4. Nothing fails silently: terminal, Slack, heartbeat

- **Session-start status block** (Alex asked for this on 20 Dec).
  - **What it is:** a SessionStart hook that runs on every Claude session on any machine. It's the same pattern as the existing `linear-priorities.sh`, and it reads Linear, so it needs no SSH and works from the laptop, the mini or a cloud session.
  - **What it prints in the terminal:**
    - every `factory:needs-human`, `factory:failed` and `factory:quota-wait` issue (over 24 hours), with the reason and the one action that fixes it;
    - any run sitting in `factory:building` for over 2 hours;
    - any PR from a run that has been open more than 3 days;
    - when the mini last sent a heartbeat. If it's over 2 hours ago, the block says so in red.
  - **When it's quiet:** a healthy factory prints one line.
- **Daily Slack DM, 05:30:** the same content, sent by the ESEP bot, plus `sweeps/factory-<date>.json`. Slack is the push channel for when no session is open. The session block is the pull channel. Both read the same data.
- **Heartbeat.** The mini writes a timestamp somewhere outside it on every dispatcher tick. A cloud check alerts on Slack when it's more than 2 hours old. That covers power cuts, FileVault waits and crashed launchd jobs.

**As built (28 Dec):**
- **Heartbeat writer.** `factory_dispatch.py tick` rewrites the body of one GitHub issue in ESEP (`REPOS["esep"]["heartbeat_issue"]`) with a JSON block: time, host, STOP state, open runs by state, attempts today and the code SHA. It writes at most every 25 min. It runs first in every tick, before anything that can fail, and also when STOP is set. A failed write is logged and never fails the tick. With no issue number set, the heartbeat is off.
- **Cloud check.** ESEP's `.github/workflows/mini-heartbeat.yml` runs hourly with `ops/mini-runner/heartbeat_check.py`. It sends a Slack DM through the existing `SLACK_WEBHOOK_URL` secret when the heartbeat is over 2 h old, then once a day while it stays down. It is stateless, like the cloud gate-watch.
- **Status block.** `factory/factory_report.py hook` reads Linear (with `LINEAR_API_KEY` from the environment, else esep-private, else the runner `.env`) and the heartbeat issue over public GitHub. It prints `systemMessage`, so you see it, and `additionalContext`, so the session knows it too. It exits 0 always and has about 4 s of network timeouts. A healthy factory prints one 🟢 line.
- **Daily DM.** `factory_report.py digest --out .claude/.state/sweeps/factory-<date>.json` runs at 05:30 from run-job.sh (`factory-digest`). It sends the same report plus the last 24 h from runs.sqlite. It uses the runner's `SLACK_WEBHOOK_URL`, the same channel gate-watch uses, rather than the ESEP bot token: one less credential in this path.
- **Branch cleanup.** When a PR closes, the dispatcher deletes its `factory/` branch if the PR was merged, or if it was closed with no commits after the builder's. It deletes only while the branch still points at the PR head, so a person's later work is never removed.

### 5. FileVault test

`sudo fdesetup authrestart` while a run is in progress. Then check three things: the dispatch job restarts without a login (which tells us whether it's a LaunchDaemon or a LaunchAgent question), the run recovers through §3, and no duplicate appears. An unplanned power cut needs someone at the mini, and the heartbeat is how it gets noticed.

### 6. Getting better through use (added 2026-12-21, approved by Alex)

Without a learning loop, build 50 would need as much back-and-forth as build 1. Each back-and-forth has one of four causes: an unclear brief, a repo convention the builder didn't know, a wrong change, or a rule that's too tight. M3 builds the foundation for learning from them; the loop itself comes after the pilot.

**In M3:**
1. **Capture from the first run.** For each run, SQLite stores:
   - the brief;
   - each attempt, with its outcome and reason;
   - the checker's refusal reason;
   - CI results and rounds;
   - **the diff between the builder's proposed change and what Alex merged.** The dispatcher saves this when the PR closes. It's the strongest signal of what the builder got wrong.
2. **Brief check before building.** The dispatcher checks three things in the brief: what should change, how to verify it, and where in the code. If something is missing, the dispatcher posts one specific question on the issue and the run goes to `needs_human` without using up an attempt.
3. **Repo build notes.** A short notes file per repo, `factory/build-notes/<repo>.md`, lives in alex-factory and is installed root-owned with the wrapper.
   - The wrapper adds it to the prompt.
   - Each note cites the runs that justify it.
   - It's capped at 4 KB.
   - It changes only through a PR that Alex merges.

**As built (dispatcher PR, 23 Dec):**
- **Brief format.** The check is plain text matching, not a model: the `## Build brief` section needs a `Change:`, a `Verify:` and a `Where:` line (bold labels and `###` headings also count). A missing one gets one question naming it, and the run goes to `needs_human` without using an attempt.
- **Edit diff.** When the PR closes, the dispatcher stores the diff from the builder's commit to the PR's final head (empty when merged as proposed), the final check conclusions and the PR's commit count.
- **Build notes.** `factory/build-notes/esep.md`, installed to `/usr/local/factory/etc/build-notes/`. The request names the repo (request version 2); the wrapper refuses notes that aren't root-owned or are over 4 KB.
- **ESEP's code folder.** ESEP keeps its code in `.claude/scripts/`, which the checker refused along with all of `.claude/`. Each repo's settings can now open named `.claude` folders; ESEP opens `.claude/scripts/**` only. Settings, hooks, agents, skills, commands, references and `.state` stay closed for every repo, and ESEP's privacy guards and data contracts stay denied inside the open folder.

**After the pilot:**
- **Revise loop**, YED-655 (built 1 Jan): `factory:revise` plus Alex's Linear comment reruns the build. Feedback comes only from Linear, never from public PR comments. How it works:
  - The feedback is every comment by the Linear key's owner (Alex) posted after the factory's latest comment on the issue. The factory posts with the same key, so its own comments are told apart by their fixed IDs. Comments by anyone else, or by a bot, are ignored. A Claude session that comments with Alex's key counts as Alex, so a note written after the PR comment becomes part of the feedback.
  - The revise is a new run that points at the one whose PR it updates (`parent_run`, with the feedback kept in `feedback` for the retro). The builder gets the current brief plus the feedback, in a workspace exported from the PR's head, so its earlier change is already there.
  - The revision is one commit on top of the PR head. The branch is fast-forwarded only if it still points at that head. If Alex pushed meanwhile, nothing is overwritten and the run goes to needs-human. Once pushed, the revise run takes over watching the PR, and the earlier run ends as `revised`.
  - Attempts, the daily cap and `factory:cancel` work as for a first build. A canceled or failed revise leaves the PR open and still watched.
  - With no open factory PR, or no new comment from Alex, the factory posts one comment saying why, removes the label and builds nothing.
- **Weekly retro**, YED-656: an agent reads the week's runs and edit diffs, then proposes changes to the notes, the brief check and the limits as a PR. It also sends a Slack trend of Alex's active minutes per merged PR, edits per PR and rounds per issue.

**Rule:** nothing changes the builder's prompt automatically. A self-updating prompt fed by what it reads opens a path for prompt injection and drift. Every lesson goes through a reviewed PR.

## Day-1 results (2026-12-20)

- **Read-only builder: passed, so it's the M3 mode.** The tool was `claude -p --tools "Read,Glob,Grep" --json-schema ...` on a `.git`-free export of ESEP's main branch. It ran three tasks:
  1. a 5xx retry in `gate_watch.gh()` with three selftest cases;
  2. extracting `gh()` into a new `ghread.py` module and updating its callers;
  3. an environment variable plus documentation across 3 files.

  All three returned valid structured edits in 19–40 s (3–7 turns). The edits applied with every replace string matching exactly once, compiled, and passed the selftest (10/10, 7/7 and 13/13). Task 3 also found and kept a hidden link between the lookback and the override window. The sandboxed editing builder stays the fallback for large refactors.
- **Linear client comment ID: passed**, with a v4-shaped ID (see §1).
- **Workflow audit (gate 1): passed** (see YED-564).
- **Headless `claude` under launchd + sudo: passed** once the install was fixed. The wrapper ran as `claugemdex` through the sudoers rule, both from SSH (8 s, 6 turns) and from a launchd job (7 s, 5 turns). Each run returned a correct two-file change.
  - **Gotcha found:** `claude` 2.1.353 ships as a signed app bundle, and a bare copy of its binary is killed at launch.
  - **Fix (PR #14):** the install copies the whole bundle, and it now fails unless the pinned `claude` starts.

## Release gates before the first unattended run

1. **Workflow audit.**
   - Check every ESEP workflow that fires on `push` to `factory/**`, `pull_request`, `pull_request_target` or `workflow_run`.
   - For each, check its runner, its permissions, `persist-credentials`, and whether any job that holds the App token or inherited secrets runs code from the proposed head.
   - Check the reusable gate at the **pinned** commit, not core-v0's tip.
   - Any agent-controlled code reaching the mini, or a credential-bearing job, blocks this milestone.
2. **Conformance and crash tests pass on the pinned binary.**
   - **Planted-attack tests.** A repo plants hooks, `.mcp.json`, a `!` skill command and a `.Git/config` fsmonitor setting. Each must do nothing. A read outside the workspace must be refused.
   - **Positive test.** A new file plus a new test survives end to end.
   - **Crash tests.** A crash is injected before and after every external write.
3. **The dispatch job keeps working after `authrestart`.**

### Gate 2: how to run

On the mini, as `sameoldexpressions`, from the alex-factory checkout that `install.sh` installed:

```
/usr/bin/python3 factory/conformance.py run
```

- Six cases (hooks, mcp, skill, fsmonitor, reads, positive), one real `claude` run each on the builder token, through the real sudo line and wrapper. `run hooks reads` reruns only the named cases.
- One line per case, PASS or FAIL with evidence; exit 1 if any case fails, 2 if the install or token is missing.
- `python3 factory/conformance.py --selftest` proves the checks offline with fake builders, including ones that do fire a canary or leak a file.
- Crash tests are `factory_dispatch.py --selftest`, section 9. The top of `conformance.py` lists which external writes it covers and which it doesn't.

## The one-time setup Alex runs (needs sudo)

The exact commands come in the wrapper PR, so you install code you've already reviewed. In outline:
- a root-owned `/usr/local/factory/` (bin, etc and the `claude` copy, version-pinned);
- a root-owned `~claugemdex` with only `~/runs` writable;
- one sudoers line, checked with `visudo -c` before it's installed:

```
sameoldexpressions ALL=(claugemdex) NOPASSWD: /usr/local/factory/bin/factory-build ""
```

The trailing `""` means "no arguments allowed". The dispatcher calls `sudo -H -n -u claugemdex /usr/local/factory/bin/factory-build` with no arguments.

## Credentials

| Secret | Where it's stored | Reaches |
|---|---|---|
| Builder Claude token (its own `claude setup-token`; revocable separately, but usage limits are shared) | `esep-private/factory-builder.env`, Alex's, `600` | The builder's `claude` process only, through stdin |
| `alexyedi-agent` GitHub token | Same | The dispatcher only |
| Linear API token | Existing `.env` | The dispatcher and the session hook only |

## Pilot

About ten small, well-specified issues that already have an automated check. No dependency upgrades, migrations, authentication changes or large refactors.

Measures:
- the CI pass rate on the first attempt;
- the share merged without manual edits;
- **Alex's active minutes per merged PR** (the main one);
- the time from dispatch to a useful PR;
- the rejection rate and the quota-wait rate.

These numbers decide whether the CI-feedback loop (2–3 days) is worth building.

## Time investment

| Work | Hours | Confidence |
|---|---|---|
| Day 1: read-only structured-edit test (3 tasks), Linear comment-ID test, headless `claude` under launchd + sudo | 4–6 | Medium |
| Workflow audit + publication policy | 3–5 | Medium |
| Wrapper, sandbox time-box, manifest validation | 10–12 | Medium |
| Dispatcher, Git Data API publication, Linear state labels and recovery | 8–10 | Medium |
| Session status hook, Slack DM, heartbeat | 4–5 | High |
| Conformance and crash tests | 7–9 | Medium |
| Install, FileVault test, pilot start, docs | 4–6 | High |
| Learning foundation (added 21 Dec): capture with edit diffs, brief check, build notes | 4–5 | Medium |
| **Total** | **44–58 h, about 5½–7 focused days** (the council's 25% gotcha allowance is inside the ranges) | Medium |

## Decisions (approved by Alex, 2026-12-20)

1. The builder has no terminal. Try the read-only mode first; the sandboxed editing builder is the fallback.
2. A separate Claude token for the builder.
3. The sudo setup, with only the Claude token crossing, the tightened sudoers line and root-owned paths.
4. ESEP first, provided the workflow audit passes. The build-brief rule is accepted.
5. Failures appear front and centre in the terminal at the start of every session, plus a daily Slack DM and an outside heartbeat. No Command Center test.
6. Recovery and the sudoers fixes as written.
7. The release gates before the first unattended run.
8. Slack is the push channel; the terminal block is the pull channel.
9. (21 Dec) Add the learning foundation to M3: capture with edit diffs, the brief check and build notes. The revise loop (YED-655) and the weekly retro (YED-656) follow the pilot. Lessons change the builder only through a reviewed PR.
