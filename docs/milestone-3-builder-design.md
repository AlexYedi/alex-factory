# Milestone 3 design: builds dispatched from Linear on the mini, under a separate user

*YED-564 · drafted 2026-12-20 · status: **for Alex's approval**. Nothing below is built yet.*

## What this milestone delivers

Add the Linear label `factory:build` to an issue. Within about 10 minutes, the mini does three things:

- starts a build as the unprivileged user `claugemdex`;
- opens an agent-authored PR (as `alexyedi-agent`), which the gate then reviews;
- comments on the issue with the run ID and a link to the PR.

You still click every merge. If a run is interrupted (a crash, a reboot or a quota stop), it picks up where it left off. It never opens a second branch, PR or comment. Once a day, a sweep reports any run that has stalled.

**Out of scope** (cut by the council): incident intake.

## The core decision: the builder has no shell

The roadmap's rule is: *never a subscription OAuth token inside a job that runs agent-written code*. But the builder's `claude` process has to hold an inference token. So this design makes sure no agent-written code ever runs inside the build job.

- **Phase A, the agent.** It runs `claude -p` with only `Read, Edit, Write, Glob, Grep`. It has no `Bash`, no MCP servers, no hooks and no web access. It can change files in its own workspace, and that is all.
- **Phase B, trusted code.** This is our own script from `main`; the agent didn't write it. It runs after `claude` has exited, without the Claude token. It does the git and `gh` work: checks the diff, commits, pushes and opens the PR.
- **Tests.** Agent-written code runs only on the secret-free `factory-tests` CI runner, the same as today.

This is the "safe outputs" pattern from the roadmap: a read-only agent, plus a separate, scoped step that applies the writes.

```mermaid
graph TB
  subgraph "Alex's user (sameoldexpressions) — trusted, holds secrets"
    L[launchd: run-job.sh build-dispatch, every 10 min] --> D[factory_dispatch.py]
    D <--> DB[(SQLite runs.db in esep-private)]
    D -->|"poll: label factory:build"| LIN[Linear API]
    E[".env / esep-private: Linear token, builder Claude token, agent GH token"] -.read.-> D
  end
  D -->|"sudo -n -u claugemdex factory-build RUN_ID<br/>secrets on stdin, never argv/env/disk"| W
  subgraph "claugemdex — unprivileged, no secrets at rest"
    W["/usr/local/factory/bin/factory-build (root-owned)"] --> A["Phase A: claude -p<br/>Read/Edit/Write/Glob/Grep only<br/>env: Claude token only"]
    A --> P["Phase B: trusted apply<br/>env: GH token only<br/>fresh clone + patch, checks, push, PR"]
  end
  P -->|"branch factory/yed-NNN + PR (marker: factory-run RUN_ID)"| GH[GitHub: ESEP]
  GH --> G[factory gate + factory-tests on secret-free runner]
  G --> AX[Alex merges]
  D -->|"idempotent comment (marker)"| LIN
  S[daily stall sweep] --> DB
  S --> OUT[Slack DM + Command Center card]
```

## Components

### 1. Dispatcher: `factory_dispatch.py`, run as Alex

- **When it runs.** A new `build-dispatch` job in `run-job.sh`, every 10 minutes. It's code from `main` and uses the existing launchd pattern.
- **Reconcile first, every tick** (§3). Then it looks for new work.
- **Which issues it picks up:**
  - Linear issues labelled `factory:build`.
  - Not in a Done or Canceled state.
  - Created by Alex. Only Alex can label issues in the workspace anyway; this is a second check.
  - In the YED team. The target repo is ESEP for now, with an `alex-factory` label to switch later.
- **One build at a time.** It claims a run in SQLite with `BEGIN IMMEDIATE` and a unique index on the issue among active states. The run ID is a ULID.
- **The brief.** It gives the agent the issue title and description as fenced, untrusted data, plus the repo, the base SHA and the rules. It's capped at 20 KB.
- **Calling the builder.** `sudo -n -u claugemdex /usr/local/factory/bin/factory-build`. Run details and secrets go in as JSON on stdin; the result comes back as JSON on stdout.

### 2. Builder wrapper: `factory-build`, run as claugemdex

The wrapper itself is root-owned (`root:wheel 755`), so neither user can change it.

1. Start from `env -i` with `umask 077`. Make a fresh `~/runs/<run_id>/`, clone the repo at the base SHA, and set `CLAUDE_CONFIG_DIR` to a fresh per-run folder. That way, nothing the agent wrote in an earlier run can change this one.
2. **Phase A.** The only secret in this environment is `CLAUDE_CODE_OAUTH_TOKEN`. The command:

   ```
   claude -p --tools "Read,Edit,Write,Glob,Grep" --strict-mcp-config --setting-sources ""
          --settings <root-owned file> --permission-mode acceptEdits --output-format json
   ```

   The root-owned settings file sets `disableAllHooks: true`. It also denies Edit and Write on `.git/**`, `.github/workflows/**` and `.claude/**`, and on anything outside the workspace.

   The run times out after 45 minutes. Token use and the result go to the run record.
3. **Phase B.** The only secret in this environment is the agent's GitHub token.
   - **Take the change out.** `git -c core.hooksPath=/dev/null diff --binary --no-ext-diff --no-textconv` produces a patch from the agent's workspace.
   - **Apply it to a clean copy.** Make a *fresh* clone and apply the patch there. A tampered `.git/config` in the agent's workspace can't follow the change.
   - **Reject the run** if the patch touches `.git`, `.github/workflows/`, `.claude/settings*.json` or `CLAUDE.md`, or adds symlinks. Also reject it if it's empty, over 50 files or over 2,000 lines. Each rejection is recorded as `needs_human` with the reason.
   - **Commit** as alexyedi-agent, with hooks off.
   - **Push** to `factory/<issue-key>`. Never force-push.
   - **Open the PR** with `gh pr create`. The body includes `<!-- factory-run: RUN_ID -->`, a summary written by the agent (as data) and `Refs YED-NNN`.
4. Delete the workspace once the run succeeds. Keep it for 7 days if the run fails, for diagnosis.

### 3. Run states and recovery

```
claimed → building → built → pushed → pr_open        (success, terminal)
            ↘ quota_wait(retry_at) → claimed
            ↘ failed(reason) | needs_human(reason)  (terminal until the label is re-applied)
```

The only side effects happen in Phase B and in Linear comments. Each one checks before it acts, keyed on things that never change:

| Found on restart | Action |
|---|---|
| A PR exists with the run marker | Mark `pr_open`; post the Linear comment if it's missing |
| Branch `factory/<key>` exists, but no PR | Run Phase B's PR step only |
| Nothing on GitHub, run in `building` or `built` | Start Phase A again from scratch (`attempt += 1`, same run ID). Phase A has no side effects, so this is safe. |
| A branch exists that *isn't* from this run (another session made it) | `needs_human`. Never overwrite it. |

Every Linear comment carries the same marker, and is posted only if no comment with that marker exists yet.

### 4. Quota as a job state

When `claude -p` reports a usage or rate limit, the run doesn't fail and nothing alerts. The run moves to `quota_wait` with a `retry_at` time: the limit's reset time if it says one, otherwise one hour later. The dispatcher won't start any build before that time. If a run has been waiting over 24 hours, the stall sweep reports it.

### 5. Daily stall sweep

Added to the existing 05:30 daily slot. It reports:

- runs in a non-terminal state for more than 2 hours;
- runs in `quota_wait` for more than 24 hours;
- runs in `needs_human` or `failed`;
- PRs open more than 3 days with no review movement;
- issues labelled `factory:build` that have no run.

**Destination: a Command Center card**, as the roadmap asks. The catch: the Command Center is a claude.ai artifact, and today only interactive sessions can write to it, through ArtifactData. So:

- **For Milestone 3:** the sweep sends a Slack DM through the existing ESEP bot, and writes `sweeps/factory-<date>.json`.
- **Spike, about 2 hours:** test whether a headless `claude -p` with only the artifacts connector can write the card. If it can, the sweep writes it directly. If not, the next session that touches the track posts the card.

### 6. FileVault pre-boot test

On Apple silicon, the disk can't unlock itself after a power cut; someone has to type the password at the machine. So the test has two halves:

1. **Planned restart.** Run `sudo fdesetup authrestart` while a build is mid-run in Phase A. Check that launchd jobs restart, the run recovers through §3, and no duplicates appear.
2. **Unplanned restart.** A plain reboot. Measure how long it takes for anything to notice the mini has gone silent. Today nothing alerts. A cloud heartbeat check (a missing heartbeat for 2 hours sends an alert) is listed as the fix; it's a small follow-on, not part of the 3 days.

## The one-time setup Alex runs (needs sudo)

The builder can't run today's `claude` binary: it's under `~/.local/share/claude` in Alex's home, which is now `700`. The fix is a root-owned copy that only Alex can update. That copy also means the agent can never replace the binary that holds the token.

```
sudo mkdir -p /usr/local/factory/bin /usr/local/factory/etc
sudo cp "$(readlink ~/.local/bin/claude)" /usr/local/factory/bin/claude
sudo install -m 755 <alex-factory checkout>/builder/factory-build /usr/local/factory/bin/factory-build
sudo install -m 644 <alex-factory checkout>/builder/builder-settings.json /usr/local/factory/etc/builder-settings.json
sudo chown -R root:wheel /usr/local/factory
echo 'sameoldexpressions ALL=(claugemdex) NOPASSWD: /usr/local/factory/bin/factory-build' | sudo tee /etc/sudoers.d/factory-build
sudo chmod 440 /etc/sudoers.d/factory-build && sudo visudo -c
```

- **Scope of the sudo rule.** It lets your user run that one root-owned script as `claugemdex`, and nothing else. It gives no root access.
- **Updating Claude Code for the builder.** Repeat the `cp` line. This is deliberate: it pins the version.
- **`gh` and `git`.** The builder uses `/opt/homebrew/bin/gh` and `/usr/bin/git`. They're owned by you and by root, and readable by everyone, so the builder can run them but not change them.

## Credentials

| Secret | Where it's stored | Who sees it | Notes |
|---|---|---|---|
| Builder Claude token | `~/Developer/esep-private/factory-builder.env` (yours, `600`) | Phase A's environment only | A **separate** `claude setup-token`, so you can revoke it without touching the runner's token |
| `alexyedi-agent` GitHub token | Same file | Phase B's environment only | Already exists; it can't push workflow files, which is a useful second stop |
| Linear API token | Existing `.env` | Dispatcher only | It's never passed to claugemdex |

claugemdex never stores a secret, and none goes through argv, the environment of the wrong phase, or a log.

## Options weighed

| | **A. No shell (recommended)** | B. Shell in Claude Code's sandbox | C. LaunchDaemon as claugemdex, secrets in its home |
|---|---|---|---|
| Agent-written code runs next to the token | Never | Yes: inside the sandbox, with the token in the parent process | Yes, if it gets a shell |
| Agent can run tests before opening the PR | No; CI does it | Yes | — |
| Agent can read its own secrets | No (no shell; none on disk) | Depends on how well the sandbox holds | **Yes: the Read tool can open them** |
| Build effort | ~3 days | ~4–5 days, plus proving the sandbox holds | ~3 days |
| Meets the roadmap's token rule | **Yes** | Arguable | No |

**Recommendation: A.** The cost is that PR quality depends on a single attempt with no local test loop. That's `[MVP-OK]` because CI and the gate catch failures, and you review every PR.

**Tech debt to log:** there's no loop that feeds CI failures back to the builder. When it's needed, the dispatcher can rerun the builder with the failed check's log as data. That's about a day, and it should wait until the Milestone 3 runs show how often PRs fail CI.

## Gotchas

- 🔴 **Hooks and settings are the hidden way to run code.** With no Bash, Claude Code hooks are the remaining route for the agent to execute code. The design closes it three ways: hooks are disabled, only the root-owned settings load, and each run gets a fresh config folder. The interrupt test must include a run where the repo itself sets hooks, to prove they don't fire.
- 🔴 **Git hooks and the workspace's `.git/config`.** If Phase B committed inside the agent's workspace, a hook or filter the agent planted would run. Phase B commits in a fresh clone, from a patch, with hooks off.
- ⚠️ **`sudo` strips the environment.** That's intended: secrets go on stdin. Test that `sudo -n` works from a launchd job with no terminal; a `requiretty` setting would break it.
- ⚠️ **The builder's `claude` won't update itself.** That's deliberate, but the version will drift from yours. The weekly metrics card should show both versions.
- ⚠️ **Agent-written PR summaries are untrusted text.** They go in the PR body only below a fixed header that says the agent wrote it. The gate already treats PR text as data.
- ⚠️ **Rate limits.** The dispatcher makes about 3 Linear reads per tick. GitHub calls happen only during a build, about 10 per run, using the agent's token, which has its own 5,000-an-hour budget, not the 60-an-hour shared one.
- ⚠️ **There's no headless way to write the Command Center** (§5). That's why the spike is listed.

## Time investment

| Task | Estimate | Confidence |
|---|---|---|
| `factory-build` wrapper + settings file + patch checks | 4–6 h | High |
| Dispatcher: Linear poll, SQLite claim, state machine, idempotent PR and comment | 6–8 h | Medium |
| Reconcile + quota state, plus a selftest with fake GitHub and Linear (the gate_watch pattern) | 4–6 h | Medium |
| Alex's sudo setup + first real run on a small issue | 1–2 h (30 min of Alex's time) | High |
| Interrupt and recover test: kill during A, between A and B, and after push | 2–3 h | Medium |
| Stall sweep + Slack + Command Center spike | 3–4 h | Low (the spike) |
| FileVault planned-restart test | 1 h | High |
| Docs: `mini-runner.md` and `factory-merge-tiers.md` | 1–2 h | High |
| Gotcha budget, +25% | ~5 h | — |
| **Total** | **~3–3.5 focused days** | Medium |

## Decisions for Alex

1. **The builder has no shell** (option A). *Recommendation: yes.*
2. **A separate Claude token for the builder**, made with `claude setup-token`. *Recommendation: yes. It's revocable on its own.*
3. **The sudo setup above**: a root-owned script and Claude binary, plus one sudoers line. *Recommendation: yes, once the wrapper PR is merged, so you install code you've already reviewed.*
4. **First target**: ESEP only. alex-factory gets a label later. *Recommendation: yes.*
5. **Stall sweep**: a Slack DM now, and a Command Center card once the spike shows a headless writer works. *Recommendation: yes.*
