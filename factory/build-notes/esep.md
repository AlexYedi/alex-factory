# ESEP build notes

Each note says what earlier builds got wrong or needed, and cites the run or test behind it. At most 4 KB. Changed only by a PR Alex merges.

- Code lives in `.claude/scripts/` and `ops/mini-runner/`. You may edit `.claude/scripts/` (the checker allows it for this repo); every other `.claude/` folder is refused. (YED-667 was declined on 29 Dec because the general rule said `.claude/` without this exception.) Most scripts are stdlib-only Python with a `--selftest` mode; CI runs every `.claude/scripts/*.py` that contains `--selftest`, plus `test_*.py`. When you change a script, add selftest cases in the same file. (ESEP `.github/factory-tiers.json` tests_command; day-1 tasks 1–3, 20 Dec.)
- Keep changes inside the files the brief names unless a caller must change too; if one must, change every caller in the same build. (Day-1 task 2: extracting `gh()` needed its callers updated.)
- Look for settings that depend on each other before changing one: task 3 found a lookback window tied to an override window. Say in the summary when you kept such a link. (Day-1 task 3.)
- Add no new ruff violations, even where the file already has them: CI's ruff ratchet fails on any per-file increase. In particular never put two statements on one line with `;` (E702), however common it is in the file. You cannot run ruff, so follow the rule by eye. (#544 YED-678 and #553 YED-612 both failed CI on this, 29 Dec.)
- Never edit privacy guards or data contracts (spine client and writers, boundary and PII files, `supabase/`, SQL). The checker refuses them; return "cannot" if the brief needs one. (ESEP CLAUDE.md rule 1.)
