# CLI Reference, Configuration, Exit Codes & Handoff Schema

All options, defaults, and contracts below match `rcoder exec` and
`rcoder review` directly.

## 1. Execution Policies & Allowed Tools

| Policy | Allowed tools | Goal loop | Workspace lease | Notes |
|---|---|---:|---:|---|
| `read-only` | `read_file`, `view_image`, `glob`, `grep`, `list_file`, `history_search`, `history_read`, `artifact_read`, `context_inspect`, `report_progress`, `update_plan` | No | No | Permits `--ephemeral`; rejects `--worktree`, `--check-argv`, `--token-budget`, and `--lsp != off`. |
| `workspace-auto` (default for `exec`) | All `read-only` tools + `write_file`, `edit_file`, `apply_patch`, `shell`, `shell_session`, `get_goal`, `update_goal` (+ `lsp`, `lsp_status`, `lsp_diagnostics`, `lsp_restart` when LSP is enabled) | Yes | Yes (unless `--worktree`) | Rejects `--ephemeral` and `review`. Non-allowed tools (external writes, MCP, web, subagents) are denied automatically without interactive prompts. |

## 2. `rcoder exec` & `rcoder review` Flags

### Common Launch Options

| Flag | Type / Values | Default | Notes |
|---|---|---|---|
| `prompt` / `--task-file <path>` | positional or path (`-` for stdin) | required for `exec`; optional extra instructions for `review` | Mutually exclusive. Use `--task-file` for multi-line specs. |
| `--cwd <dir>` | directory path | current working directory | Must exist and be a directory. |
| `--id <id>` | `[a-z0-9][a-z0-9_-]{0,79}` (lowercased; Windows reserved device names rejected) | random UUID hex | Reusing an ID with the exact same spec returns its existing status; mismatched spec fails with exit `2`. |
| `--store <dir>` | directory path | `~/.rcoder/exec` | Private run registry; must be strictly outside the workspace and its Git root/common dir. |
| `--config <file>` | YAML file path | none | Highest-precedence explicit config file. |
| `-m, --model <name>` | configured profile or model name | config default | Omit to inherit configured `models.active_main`. |
| `--effort <level>` | `low \| medium \| high` | config default | Overrides reasoning effort for this run. |
| `-o, --output <path>` | file path | stdout | Writes JSON handoff atomically; must not point inside `--store`, `.locks`, `.worktree-locks`, or `.rcoder/unattended.lock`. |
| `--ephemeral` | flag | `false` | Uses a temp store removed on exit (`read-only` / `review` only). |
| `--max-seconds <float>` | positive finite float | `900.0` (`workspace-auto`) / `300.0` (`read-only`) | Wall-clock time ceiling. |

### `rcoder review` Options

`rcoder review` fixes `--policy read-only` and collects a Git diff bundle before
running:

| Flag | Meaning |
|---|---|
| `--uncommitted` | Review staged, unstaged, and untracked changes (default when `--base` is omitted). |
| `--base <REF>` | Review changes relative to a Git base ref (mutually exclusive with `--uncommitted`). |

### `rcoder exec` Write, Goal, Verification & Worktree Options

| Flag | Type / Values | Default | Notes |
|---|---|---|---|
| `--policy` | `workspace-auto \| read-only` | `workspace-auto` | `workspace-auto` runs shell with host permissions; use an OS sandbox or container for untrusted workloads. |
| `--lsp` | `auto \| off \| on` | `auto` (`workspace-auto`) / `off` (`read-only`) | `read-only` requires `off`. |
| `--objective <text>` | 1–4000 chars | `prompt` | **Required** if `prompt`/`--task-file` exceeds 4000 characters. |
| `--token-budget <int>` | positive integer | `200000` (`workspace-auto`) | Counts cumulative `max(0, input_tokens - cached_input_tokens) + output_tokens`. Prompt-cache hits do not consume budget. |
| `--max-no-progress-turns <int>` | positive integer | `3` (`workspace-auto`) | Synchronous circuit breaker stopping runs that make no tool/file progress across consecutive turns. |
| `--check-argv '<JSON>'` | repeatable JSON string array | none | Verification command run after Goal completion (e.g. `'["pytest","-q"]'`). All checks must exit `0`. |
| `--artifact <relpath>` | repeatable relative path | none | Required output file verified to exist inside the workspace; SHA-256 and size recorded in handoff. |
| `--protect <glob>` | repeatable relative glob | none | Workspace files whose SHA-256 snapshot must not change during the run. |
| `--no-commit` | flag | `false` | Instructs/enforces no Git commit inside the run. |
| `--worktree` | flag | `false` | Creates an isolated detached Git worktree under `<store>/.worktrees/<repo_hash>-<id>`, isolates env/caches, and exports a verified `changes.patch`. Requires `workspace-auto` and a Git repo. |
| `--worktree-base <REF>` | Git commit-ish | `HEAD` | Requires `--worktree`; frozen to a commit OID before run creation. |

### Control & Inspection Subcommands (`rcoder exec <subcommand>`)

| Subcommand | Flags | Purpose |
|---|---|---|
| `list` | `[--store <dir>] [--alive-only]` | List recorded runs (or only live PIDs). |
| `status <id>` | `[--store <dir>]` | Print persisted run state, Goal status, and liveness. |
| `logs <id>` | `[--store <dir>] [--after <seq>] [--limit <N>]` | Read incremental event stream (`after` default `0`, `limit` default `100`). |
| `pause <id>` | `[--store <dir>]` | Request a graceful pause. |
| `cancel <id>` | `[--store <dir>]` | Request cancellation. |
| `cleanup <id>` | `[--store <dir>] [--remove-worktree] [--remove-state] [--force]` | Safely verify worktree identity and remove worktree (default) and/or exec state. `--force` is required when a worktree has uncommitted changes/new commits or when removing state that still holds `changes.patch`. |

## 3. Configuration Layering & Preflight

`rcoder` resolves configuration in strict lowest-to-highest precedence:

1. **User global defaults**: `~/.rcoder/config.yaml`
2. **Workspace overrides**: `<workspace>/.rcoder/config.yaml` (under
   `--worktree`, `rcoder` keeps the source repository's `.rcoder/config.yaml`
   as this layer so parallel worktrees inherit project model/LSP settings)
3. **Explicit launch file**: `--config <path>`
4. **Per-run CLI flags**: `-m/--model`, `--effort`, `--lsp`, `--token-budget`,
   `--max-seconds`, etc.

Useful read-only preflight commands before launching workers:

```bash
rcoder config inspect --workspace <dir>
rcoder config check --workspace <dir>
rcoder config check --workspace <dir> --check model --profile <profile-name>
```

Relevant `config.yaml` areas when tuning `rcoder` as a worker (names/values are
user-defined):
- `models.profiles` & `models.active_main` — configured endpoints, API keys,
  context limits, and reasoning settings (`reasoning_effort`,
  `reasoning_effort_param`, `reasoning_effort_values`).
- `context.auto_compact` — automatic prefix-checkpoint compaction for long
  multi-round runs.
- `lsp` — language server overrides and timeouts when `--lsp auto|on` is used.
- `web.proxy` — proxy settings (`env`, `direct`, or explicit proxy URL).

## 4. Exit Codes

| Code | Status | Meaning |
|---:|---|---|
| `0` | `completed` | Goal/turn finished and all declared `--check-argv`, `--artifact`, and `--protect` checks passed. |
| `1` | `failed` | Unhandled runtime error, cleanup failure, or worktree patch verification failure (`check_failed`). |
| `2` | *(CLI error)* | Invalid arguments, busy workspace lease, invalid store/output path, or unknown run ID. |
| `3` | `blocked` | Worker reached max rounds or reported a blocker requiring parent intervention. |
| `4` | `paused` | Run was paused via `rcoder exec pause` or signal. |
| `5` | `budget_limited` | Goal hit `--token-budget`. Partial edits may still exist in the workspace/worktree. |
| `6` | `usage_limited` | Provider/account usage limit reached. |
| `7` | `time_limited` | Run hit `--max-seconds`. |
| `8` | `verification_failed` | Agent completed its Goal, but at least one `--check-argv`, `--artifact`, or `--protect` check failed. |
| `130` | `cancelled` | Run was cancelled. |

## 5. JSON Handoff Schema (`-o <result.json>`)

Key top-level fields returned by `rcoder exec` / `rcoder review`:

- `run_id`, `workspace`, `policy`, `status`, `exit_code`, `model`, `seconds_used`
- `response`: final assistant summary text
- `turn_outcome`: `"completed" | "max_rounds" | "cancelled" | ...`
- `stop_reason`, `error`: structured `{type, message}` when failed
- `goal`: `{id, objective, status, token_budget, tokens_used, time_used_seconds}`
- `verification`: `{passed, basis, checks: [{argv, exit_code, timed_out, log}], artifacts: [...], protected_files: [...]}`
- `cleanup`: `{passed, failures, processes: {total, already_exited, interrupted, terminated, unknown, reap_timeouts}}`
- `usage`: `{input_tokens, cached_input_tokens, output_tokens}`
- `worktree` *(when `--worktree` is enabled)*:
  - `path`, `relative_subdir`, `source_repo_root`, `base_ref`, `base_sha`, `head_sha`
  - `changed_files`, `diff_stat`
  - `patch_status`: `"verified"` | `"empty"` | `"check_failed"` | `"unsupported_submodules"` | `"skipped_cleanup_failed"`
  - `patch_path` (usually `<store>/<run_id>/changes.patch`), `patch_sha256`, `exported_tree_oid`
  - `patch_warning`, `patch_error`
