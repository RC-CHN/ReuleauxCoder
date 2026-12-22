# Operational Workflows & Recipes

Practical patterns for delegating work to `rcoder exec` and `rcoder review`,
supervising long runs, and integrating patches safely.

## 1. Writing High-Signal Task Files (`--task-file`)

For any non-trivial change, write a concise Markdown task file to a scratch
directory rather than stuffing multi-paragraph prompts into shell arguments.
Include these five blocks:

```markdown
# Task: <short title>

## Scope (Allowed Files)
- List the exact files or directories this worker owns.
- Explicitly forbid modifying unrelated files, lockfiles, or running `git commit`.

## Requirements
- Concrete numbered changes with exact symbol names / file paths / line ranges.
- Invariants that must remain unchanged.

## Verification (Mandatory before marking goal complete)
1. `<linter command>`
2. `<scoped test command>`
3. Verify `git diff --name-only` only touches files in Scope.
```

Tips:
- Always pair a long `--task-file` (>4000 chars) with a concise `--objective`
  (<=4000 chars); `ExecSpec` requires this.
- Add `--check-argv` for fast, deterministic gates (linter, architecture checks,
  or targeted tests) so the run cannot exit `0` unless they pass after teardown.

## 2. Read-Only Research & Independent Diff Review

### Read-Only Codebase Audit

```bash
rcoder exec --policy read-only --ephemeral -o <scratch>/audit.json "<question, target directories, and required report structure>"
```

Use `--task-file` for longer audit rubrics. `--ephemeral` removes the temporary
store automatically once `-o <scratch>/audit.json` is written.

### Independent Diff Review

```bash
# Review current working-tree + staged + untracked changes
rcoder review --uncommitted -o <scratch>/review.json

# Review branch changes against a base ref
rcoder review --base main -o <scratch>/review.json
```

Read `response` from the JSON file for prioritized findings with file/line
references.

## 3. Single-Workspace Scoped Implementation

Use when a task is self-contained and no other unattended job or `rcoder exec`
needs write access to the same repository simultaneously (an OS workspace lease
prevents concurrent in-place writers on the same Git repo):

```bash
rcoder exec \
  --id feat-x \
  --policy workspace-auto \
  --no-commit \
  --task-file <scratch>/feat-x.md \
  --objective "Implement X and verify linter and unit tests pass" \
  --protect "uv.lock" \
  --check-argv '["ruff","check","."]' \
  --check-argv '["pytest","-q","tests/test_x.py"]' \
  -o <scratch>/feat-x-result.json
```

Notes:
- `--protect <glob>` snapshots matching files before the run and fails
  verification (`exit 8`) if the worker modifies them.
- Raise `--token-budget` (e.g. `400000`) and `--max-seconds` (e.g. `1800`) when
  a task spans many files or slow test suites.

## 4. Parallel Multi-Worker Fan-Out (`--worktree`)

Use `--worktree` whenever a task decomposes into 2+ independent workstreams.

### Step A: Partition Cleanly

- Split work into **strictly disjoint file sets** (zero overlapping files across
  workers) so exported patches apply cleanly without merge conflicts.
- If a later change depends on earlier workers' files, schedule it in a second
  wave after merging the first wave.

### Step B: Launch Workers Concurrently

Launch each worker in the background with a unique `--id`, `--worktree`,
`--no-commit`, `--task-file`, and `-o`:

```bash
rcoder exec \
  --id wave1-a \
  --policy workspace-auto \
  --worktree \
  --no-commit \
  --max-seconds 1800 \
  --token-budget 400000 \
  --task-file <scratch>/wave1-a.md \
  --objective "Complete wave1-a scope with checks green" \
  --check-argv '["<runner>","ruff","check","."]' \
  -o <scratch>/wave1-a-result.json
```

### Step C: Worktree Environment Isolation Notes

Inside a `--worktree` run, `rcoder` automatically:
- Strips source-repository virtual-environment paths and `VIRTUAL_ENV`,
  `CONDA_PREFIX`, `PYTHONPATH`, `PYTHONHOME`, `POETRY_ACTIVE`, and local Git
  override variables (`GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, etc.).
- Isolates `UV_PROJECT_ENVIRONMENT`, `RUFF_CACHE_DIR`, `MYPY_CACHE_DIR`, and
  `PYTEST_ADDOPTS` (`cache_dir`) under `<store>/<run_id>/env/`.

Implications for task files and `--check-argv`:
- Invoke Python/project tools through the project's environment manager (for
  example `uv run --offline --frozen pytest ...` in `uv` projects) so tests
  import code from the **worktree** instead of an editable install pointing at
  the main checkout, without mutating lockfiles.
- If tests start local HTTP servers in environments with `HTTP_PROXY` /
  `HTTPS_PROXY` set, instruct the worker to set `NO_PROXY=127.0.0.1,localhost`
  when running those test commands.
- Repositories with Git submodules cannot export patches (`patch_status:
  "unsupported_submodules"`); inspect and apply changes manually or run
  in-place for submodule repos.

### Step D: Review, Integrate, Verify, and Clean Up

1. Read each `<scratch>/<id>-result.json` and check:
   - `status == "completed"` (exit `0`)
   - `verification.passed is true`
   - `cleanup.passed is true`
   - `worktree.patch_status == "verified"` (or `"empty"` if no edits were needed)
2. Review `worktree.patch_path` (`changes.patch`) line by line to confirm scope
   discipline and code quality.
3. Dry-run and apply all verified patches together in the main workspace:
   ```bash
   git apply --check <patch-a> <patch-b>
   git apply <patch-a> <patch-b>
   ```
4. Reclaim every worktree immediately after applying (or discarding):
   ```bash
   rcoder exec cleanup wave1-a --force
   rcoder exec cleanup wave1-b --force
   ```
   Pass `--remove-state --force` as well if you also want to delete the private
   run directory and `changes.patch`.
5. Run the full linter, architecture/boundary tests, and combined regression
   suite in the main workspace before committing.

## 5. Monitoring, Stopping & Failure Recovery

### Inspecting Running Workers

```bash
rcoder exec list --alive-only
rcoder exec status <run-id>
rcoder exec logs <run-id> --after 0 --limit 100
```

- `status` shows committed run/Goal state transitions (`queued`, `running`,
  `finalizing`, terminal status) and PID liveness. During a long turn,
  `status.sequence` may stay constant until the turn commits; use `logs --after`
  (or inspect `<store>/<run-id>/events.jsonl`) to confirm active tool calls or
  streaming deltas.
- Stop a runaway or superseded worker with `rcoder exec cancel <run-id>` (or
  `pause <run-id>`).

### Handling Non-Zero Exits

| Outcome | What to do |
|---|---|
| `budget_limited` (`5`) or `time_limited` (`7`) | Read `response` and inspect the worktree (`git -C <worktree.path> diff --stat`). Often all edits are already complete and only final tests remained — inspect the diff, export/apply if clean, or re-run the remaining subset with a higher `--token-budget` / `--max-seconds`. Always clean up the worktree afterward. |
| `verification_failed` (`8`) | Read the failing check log path in `verification.checks[*].log` (or `protected_files` / `artifacts`), fix directly in the main workspace after applying, or re-dispatch a focused fix run. |
| `check_failed` (`1`, `worktree.patch_status == "check_failed"`) | Read `worktree.patch_error`. Inspect `<worktree.path>` directly with `git -C <worktree.path> status` / `diff` before deciding whether to salvage the diff and run `rcoder exec cleanup <id> --force`. |
| `blocked` (`3`) | Read `response` for the reported blocker or no-progress condition; narrow the task specification or resolve the ambiguity before retrying. |
