---
name: rcoder-worker
description: >-
  Delegate scoped coding, refactoring, test-writing, codebase research, or
  independent diff review to the local ReuleauxCoder CLI (`rcoder exec` /
  `rcoder review`) as a sub-worker, including parallel isolated `--worktree`
  runs. Use when offloading well-scoped implementation, batch refactoring,
  parallel module work, or read-only review to `rcoder`.
---

# ReuleauxCoder Worker

Orchestrate the local `rcoder` CLI (`rcoder exec` / `rcoder review`) as a
non-interactive execution worker while retaining planning, patch inspection,
full-repo verification, and Git commits in the primary agent.

## When to Use

- **Good fit**: Well-scoped implementation, multi-file refactoring, test
  consolidation, read-only codebase research, independent diff review, or
  parallel independent tasks partitioned into disjoint file sets via
  `--worktree`.
- **Avoid**: Small edits faster to apply directly, or open-ended exploratory
  work requiring frequent interactive user decisions.

## Core Execution Rules

1. **Direct CLI invocation**: Invoke `rcoder exec ...` or `rcoder review ...`
   directly without shell wrappers (`env`, `bash -c`, `$VAR`, `$(...)`) so host
   prefix approvals stay smooth. `rcoder` requires network access to its
   configured model endpoint and write access to its run store (default
   `~/.rcoder/exec`, plus `.git/worktrees/` for `--worktree`).
2. **Keep parent context clean**: Put multi-line task specs in a temporary
   UTF-8 file (`--task-file <path>`) and write the structured JSON handoff to a
   file (`-o <result.json>`). Read the JSON handoff and exported `changes.patch`
   instead of dumping verbose stdout.
3. **Parent owns Git history**: Always pass `--no-commit` on write runs and
   instruct the worker not to commit, push, or run destructive Git commands.
4. **Always reclaim worktrees**: After applying or discarding any `--worktree`
   run, run `rcoder exec cleanup <id> --force`.
5. **Inherit configured model defaults**: Omit `-m/--model` and `--effort`
   unless the user or task specifically asks for another profile or reasoning
   level (`low`, `medium`, `high`). Diagnose config issues with
   `rcoder config check --check model`.

## Basic Workflows

### 1. Read-Only Research or Audit

```bash
rcoder exec --policy read-only --ephemeral -o <scratch>/audit.json "<prompt and expected output>"
```

### 2. Independent Diff Review

```bash
rcoder review --uncommitted -o <scratch>/review.json
rcoder review --base main -o <scratch>/review.json
```

Read `response` in the output JSON for findings with file and line references.

### 3. Scoped In-Place Implementation (Single Worker)

Write a focused spec to `<scratch>/task.md` (exact files in scope, invariants,
verification commands, and "do not commit"), then run:

```bash
rcoder exec --id <run-id> --policy workspace-auto --no-commit --task-file <scratch>/task.md --objective "<concise goal>" --check-argv '["<linter>","..."]' -o <scratch>/result.json
```

### 4. Parallel Multi-Worker Fan-Out (`--worktree`)

Split work into **strictly disjoint file sets** (zero overlap between workers)
and launch each worker concurrently in the background:

```bash
rcoder exec --id <w1-id> --policy workspace-auto --worktree --no-commit --task-file <scratch>/w1.md --objective "<w1 goal>" --check-argv '["<linter>","..."]' -o <scratch>/w1-result.json
```

When all workers finish:

1. Check each `-o` JSON for `status == "completed"`, `verification.passed`,
   and `worktree.patch_status == "verified"`.
2. Review every `worktree.patch_path` (`changes.patch`) line by line.
3. Apply patches together in the main workspace, then clean up every worktree:
   ```bash
   git apply --check <patch1> <patch2>
   git apply <patch1> <patch2>
   rcoder exec cleanup <w1-id> --force
   ```

### 5. Monitor or Stop a Running Worker

```bash
rcoder exec list --alive-only
rcoder exec status <run-id>
rcoder exec logs <run-id> --after 0 --limit 100
rcoder exec cancel <run-id>
```

## Load Detailed References Only When Needed

- [references/cli-and-config.md](references/cli-and-config.md): Complete CLI
  flags, defaults, policy tool whitelists, validation rules, 4-layer
  configuration precedence, exit codes (`0–130`), and full `-o` JSON handoff
  schema.
- [references/workflows.md](references/workflows.md): Detailed `--task-file`
  template, `--worktree` environment/venv/proxy isolation notes, `status` vs
  live `logs`, and recovery steps for `budget_limited`, `time_limited`,
  `verification_failed`, and `check_failed`.

## Mandatory Verification Before Reporting Done

After integrating any write or `--worktree` run into the main workspace:

1. Read each worker's `-o` JSON handoff and inspect `git status` and `git diff`.
2. Run the repository's full linter, architecture guards, and relevant test
   suites in the main workspace — workers only verify their scoped subset.
3. Confirm no stray worktrees remain (`git worktree list`) and no unintended
   lockfile or config changes were introduced.
