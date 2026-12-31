# Changelog

## 0.13.1 - 2026-12-31

- Add live in-TUI `/theme` switching with real-time full-screen preview (`↑↓` / filter), `Esc` revert, `Enter` apply and `~/.rcoder/tui-theme.json` user persistence (`--theme` > workspace `.rcoder/tui-theme.json` > user `~/.rcoder/tui-theme.json` > `workbench`), plus direct `/theme <preset|path>` switching.
- Extract built-in TUI themes into standalone JSON presets under `reuleauxcoder-tui/src/ui/themes/` and add `tokyo-night`, `catppuccin`, `gruvbox`, `nord`, and light `paper` alongside `workbench`, `terminal`, `ocean`, and `ember`.
- Fix session restore so stale/deleted model profiles or unmatched legacy `runtime.model` values (such as fallback `gpt-4o`) no longer overwrite the active configured main/subagent model profiles.

## 0.13.0 - 2026-12-22

- Add non-interactive `rcoder exec` and `rcoder review` worker entry points with machine-readable JSON handoffs (`-o`), `read-only` and `workspace-auto` policies, `--check-argv` / `--artifact` / `--protect` verification gates, unified workspace locks shared with `rcoder job`, and synchronous no-progress Goal circuit breaking.
- Add `--worktree` parallel isolation for `rcoder exec`: detached Git worktrees under a private run store, 3-layer configuration inheritance, sanitized Git/venv/cache environments, double temp-index verified `changes.patch` export (including gitignored `.rcoder` handling and submodule refusal), safe `rcoder exec cleanup`, and Windows Job Object teardown hardening.
- Modernize default built-in tool approval rules so in-workspace file writes, shell, web, and subagent tools default to `allow` while retaining external-workspace write approval, dangerous shell command guards, and MCP approval requirements.
- Enforce a strict downward layer DAG with zero runtime import cycles across the core package (`tests/architecture/test_layer_dag.py`), decomposing session persistence, agent tool/steering pipelines, subagent execution/mailbox/restore, LSP client/manager, remote execution, LLM streaming, and built-in web/shell tools.
- Consolidate duplicated runtime code across Windows Job Object ownership, worktree/exec helpers, RPC chunked uploads, LLM provider chunks/sanitizer, session validation/restore, LSP sync/error handling, process access, MCP bookkeeping, and runner cleanup, and streamline redundant unit tests.
- Distribute a reusable, model-agnostic companion Agent Skill at `skills/rcoder-worker/SKILL.md` (with CLI/config and workflow references) for delegating tasks and parallel worktree runs to `rcoder`.

## 0.12.1 - 2026-11-19

- Continue eligible active goals after a normal text reply or the turn's tool-call limit. The next turn keeps the same history and tools, eliminating the extra handoff request at the turn limit. User input takes priority over automatic continuation.
- Hold an exclusive session writer lock through restore, live writes and shutdown. Explicit resume reports when another process owns the session, and automatic startup opens a fresh session in that case. Remote disconnect releases the lock so a reconnect can recover the conversation.
- Treat provider-reported truncation as a failed turn, preserve partial text and reported token usage, and discard all tool calls from that response. Detect streams that end before their completion event in the Responses and Anthropic protocols.
- Retry timed-out TUI status refreshes, keep the last Git result visible during retries, and share recent Git samples across background polls. The active goal clock advances locally between state changes.
- Keep readable TUI input history when a record is damaged and resume saving after a failed write. Use F3 and Enter to restore an unapplied message with its original attachments. Reuse layout for unchanged paragraphs to speed up editing long drafts.
- Send incremental transcript updates to VS Code and resynchronize the view after a missed update. Timed-out tool calls open in their own failure row.

## 0.12.0 - 2026-11-16

- Replace automatic snip/summary/collapse stages with one cache-friendly prefix checkpoint. Measure the complete prepared request, retain recent complete rounds by token budget, merge earlier checkpoints, validate effective reduction and bound context-overflow recovery.
- Make `/compact` run the same checkpoint policy directly. Preserve original history on failed, truncated or ineffective summaries, record auxiliary usage separately, and propagate context settings to isolated workers. See `docs/context-compaction.md` for migration from the removed context settings.
- Withdraw individual queued messages without stopping the active task. Correlate cancellation by input ID, preserve other queued messages, and prevent late receipts or same-ID retries from re-enqueueing withdrawn input.
- Add TUI queue management with F3, arrow selection, Enter to withdraw and edit, Delete to cancel, and Esc/F3 to return to the composer. VS Code exposes matching actions; CLI and remote peers support `/queue` and `/queue cancel <ID>`. Preserve attachments and existing drafts when restoring messages.
- Rank exact slash commands ahead of prefixes and description matches in TUI and VS Code. Keep `/mode` ahead of `/model`, collapse broad model searches to one panel entry, remove duplicate model-switch rows, and show session actions before workspace defaults.
- Exclude downloaded VS Code test runtimes, test outputs and previously built VSIX archives from source distributions, and check release packages for those generated files.
- **Configuration migration:** replace `auto_snip`, `auto_summarize` and `auto_collapse` with `auto_compact`; remove `snip_keep_recent_tools`, `snip_threshold_chars`, `snip_min_lines` and `summarize_keep_recent_turns`. Use `retain_ratio` for history retention and replace `/compact force <strategy>` with `/compact`. Existing sessions and checkpoints remain readable. See the [migration guide](https://github.com/RC-CHN/ReuleauxCoder/blob/v0.12.0/docs/context-compaction.md#configuration-and-migration).

## 0.11.9 - 2026-11-04

- Add workspace-path image input. Clipboard uploads are stored under `.rcoder/attachments`; canonical history, previews and `view_image(path)` use workspace paths, while bounded local/remote reads feed the existing image store and content-addressed variants. Text-only models retain references with explicit placeholders and recover eligible images after switching to a vision model.
- Add `context_inspect` and bounded `read_agent` feedback, richer LSP symbol/call/reference queries, verified multi-file `apply_patch` with expected revisions, and expanded subagent lifecycle controls.
- Simplify TUI slash navigation into task-grouped searchable menus with backend-owned panels, fill-draft starters, and preserved draft and scroll state.
- Clarify VS Code activity and waiting states, add task starters that fill the draft, and keep image previews tied to workspace paths.
- Persist long-session approval grants before publishing policy changes, restoring previous rules on persistence errors and interrupts.
- Harden platform behavior and CI: retry native review presentation, cap remote long-poll waits to the requested budget, use byte-exact patch revisions on Windows, and pin VS Code browser tests to Ubuntu 24.04.
- Document the new agent tools, image workflow, and local/remote boundaries.

## 0.11.8 - 2026-10-22

- Handle macOS process-group termination races when an already-exited group reports a permission error, while preserving errors for live processes.
- Fix a Windows race when concurrent unattended jobs initialize a lock file: acquire the byte-range lock without writing a placeholder first. Keep existing lock files compatible and preserve mutual exclusion and release after failures.
- Always close unattended-job lock handles even when Windows reports an unlock error, so subsequent workers can acquire the lease without waiting for garbage collection.
- Pre-provision the runtime's exact language-server package sets in CI and run LSP integration tests with npm offline, keeping dependency downloads outside initialization deadlines.

## 0.11.7 - 2026-10-07

- Add generic unattended `rcoder job` commands for launching plain task text in an explicit workspace, detached execution, durable status and results, event polling, pause/cancel/resume, and file-based answers and approvals. Startup instructions remain ordinary task input and do not require a collaboration-service adapter.
- Protect job and workspace ownership with OS leases, bind detached admission to a launch identity across interpreter wrappers, and restore the exact job session without duplicate initial prompts. Reject stale interaction responses, retain pending approvals, and publish terminal results only after persistence and verification complete.
- Add bounded argv verification commands, process-tree cleanup, artifact hashes, attempt history, and token/time limits for external supervisors. Harden atomic snapshots against transient Windows sharing violations.
- Resolve default configuration from the selected workspace at startup and deliver final responses from automatic goal continuation through the shared RPC runtime.
- Distinguish waiting for the model from observed reasoning and response text in VS Code, with bilingual status labels and a gentle waiting animation. Reset the indicator between requests and retries, ignore empty stream chunks, and preserve approval/steering priority.

## 0.11.6 - 2026-09-30

- Report explicit `--resume` failures with a concise error and a recovery hint in CLI/TUI startup, without a Python traceback or changes to the unreadable session.
- Keep startup usable when automatic workspace-session recovery encounters missing or unreadable files: warn, skip unreadable inventory entries, and start a new session if the selected replay cannot load. Preserve the failed session's files and keep explicit resume validation strict. Ignore empty reservations and unsent image caches during discovery, including caches beside legacy JSON sessions; show localized startup warnings directly in the VS Code conversation.

## 0.11.5 - 2026-09-28

- Keep TUI and VS Code sent drafts beside the composer until the core adds them to context, including every attachment upload progress update. Place applied steering after preceding assistant/tool output, split replies at that boundary, and ignore duplicate application events and late receipts.
- Correlate queue snapshots by submission/steering ID so stale previews cannot reappear after application, including identical message text. Preserve queued images, retry IDs, new drafts and view-reopen state; retain unapplied guidance outside history when a task stops and allow returning it to the draft.
- Preserve selected pending-message text during upload progress without repeatedly serializing long drafts. Return keyboard focus to the composer when its focused guidance control disappears, retain draft cursor positions and unrelated focus, and clear the overview queue count as soon as guidance is applied.

## 0.11.4 - 2026-09-27

- Retain growing code blocks, their copy controls, selections and horizontal scroll; skip unchanged tool details and draft attachments during streaming. Keep return-to-bottom wheel gestures reliable when output arrives between scrolling and its event. Add a reproducible webview stress profiler and regression coverage for retained code and image controls.
- Show localized thinking, responding, tool execution and waiting indicators with reduced-motion support. Keep queued guidance next to the composer with one safe Guide now action. Advance process and goal clocks locally across overview and command panels, stop estimates on exit/pause/disconnect, and retain activity while other parallel tools are running. Improve overview/Git/diagnostic contrast and clickable file details, including light-theme fallbacks. Clear waiting placeholders when tools finish without output.
- Group consecutive tool activity and repeated process polls without hiding failures or discarding earlier poll results. Preserve per-call disclosure state while streaming and moving calls into groups; expand all opens actual details. Render hidden bodies on demand, format arguments and JSON output for inspection, and preserve completed Markdown blocks inside reasoning.
- Add capability-advertised, session-bound steering promotion. Explicit guidance interrupts the current step without pausing the goal; repeated or late clicks never become a stop request. Preserve the existing terminal interrupt gesture.
- Close native proposal diff/text tabs when their review is approved, rejected, cancelled or superseded, including previews in multiple editor groups. Keep unrelated editors and blocked approvals open, and make fallback previews read-only instead of leaving unsaved untitled documents.
- Keep VS Code streaming replies responsive while scrolling: preserve unchanged Markdown blocks, avoid rebuilding completed reply content on every chunk, and pause automatic following as soon as the reader scrolls upward. Resume at the actual bottom or through New output; cover reading position, retained selections, Markdown references and return-to-latest interactions in Chromium.

## 0.11.3 - 2026-09-27

- Bind VS Code image submissions to their owning core session and generation. Cover actual image delivery, same-ID retry and steering, beyond upload-to-draft checks.
- Show inline image thumbnails with an accessible in-conversation viewer, fit/actual-size controls and restored-session previews. Fetch only validated, bounded image variants from the owning core; require editor integration revision 2 for this capability.
- Simplify tool permission rows: show the localized tool name once, distinguish built-in/all-source matching, keep raw selectors in expandable details and retain scope/search controls while scrolling. Verify bilingual policy changes against the real core.
- Keep permission controls usable when switching scope after a delayed core reply, and refresh failed thumbnails when retrying their preview. Cover both recovery paths in the real-core browser journey.
- Make browser-test cleanup tolerate transient Windows file locks and close Chromium even if cleanup fails; bound the CI browser step so failures cannot leave the job hanging.

## 0.11.2 - 2026-09-26

- Keep keyboard focus and Escape dismissal available while skill actions are pending, and use current busy state when expanding skill details after a delayed response. Accept close requests across refreshes of the same panel while still rejecting stale actions after navigation; cover delayed replies and Windows long/short path aliases in editor tests.
- Present skills from core-owned discovery metadata with bilingual names/summaries, source filters, search, independent details and toggles, and native instruction viewing. Keep bundled instructions read-only and copy complete skills into the workspace for customization without overwriting edits. Optional `rcoder.*` presentation hints fall back independently; plain skills and legacy panels remain usable, metadata-only reloads refresh the view, and failed toggle saves preserve runtime state for retry.
- Add a self-contained UI acceptance recipe covering browser operation and viewed screenshots, delayed-response journeys, motion inspection and explicit native-editor, clipboard, Remote and terminal test boundaries.
- Expand the bundled catalog to 17 self-contained English skills, including editable PowerPoint, Word, Excel and PDF workflows, development/review/testing, skill authoring/installation and writing/data tasks. Include document inspection and PDF helpers, preserve user overrides and keep optional Office dependencies out of the core install. Validate real document operations, complete resource packaging and installed script entry points; enable the document tests on Linux/Windows CI and during release validation.
- Translate the existing self-configuration skill and its complete 133-field, reasoning and workflow references to English without changing configuration behavior.

- Bundle the `rcoder-config` self-configuration skill with the core, including the complete field reference, reasoning/thinking/replay semantics and checked configuration recipes. Discover packaged skills before user/workspace overrides, honor existing disable controls, and provide the owning core's launch paths. Verify field coverage, ordinary tool reads and installed wheel resources on CI.

- Make YAML the configuration source and reduce the shared CLI/RPC API to read-only describe, inspect and check. Remove dedicated model configuration tools, prepared changes, write/recovery protocols and verification leases; leave existing private backups untouched. Startup and checks share strict validation, and loading never generates or backfills files.
- Add bilingual VS Code configuration editing through native documents: distinguish workspace overrides, host-global defaults and explicit launch files, validate unsaved buffers, preserve editor save/undo/conflict behavior, and check saved settings before restarting. Failed preflight leaves the running core intact; model connection tests stay optional. Cover real native-editor and browser journeys and document the complete YAML inventory.
- Resolve app defaults and named profiles consistently across startup, session switches and probes; connect all context budget fields. Validate relay addresses/timeouts, reasoning replay and LSP names, share actual model request parameters, and fix the skill-directory hint.
- Add short navigation/feedback transitions and busy indicators across command panels, permission scopes, overview, approvals and configuration, respecting reduced motion and keeping confirmation targets stationary.

## 0.11.1 - 2026-09-25

- Complete Chinese/English VS Code translations for built-in command forms, goal controls, MCP/skill status, process facts, approval feedback, installation/upload errors and runtime notices. Localize overview counts and durations while preserving custom names, identifiers, paths, command output and model text; check coverage against the real core catalog.

- Check core release versions and editor integration revisions before VS Code startup resumes saved goals. Detect same-version outdated builds, show an inline update action, and explain installation of the checksum-verified bundled wheel on the workspace host while preserving external installations.

- Open Markdown workspace file references (including plain/inline-code filenames, nested paths and line ranges) in the VS Code editor instead of treating `.md` names as websites. Preserve explicit HTTP links, Remote workspace authority and workspace boundaries. Clarify work overview typography and active/completed status colors.

- Compact the VS Code conversation header and composer, grow multiline drafts automatically, collapse work overview and completed goals by default, remove the separate Pending Reviews view, and improve dark-theme contrast and Chinese UI coverage.
- Replace nested tool-permission pickers with searchable per-tool policy controls and session/workspace scope tabs. Validate direct edits against the current core-owned action tree and refresh applied rules; preserve native diff guards and add readable command previews and denial feedback.
- Keep workspace permission rules visible when a session override exists for the same tool, so scope editors can display and modify both values without changing policy precedence.

- Redesign the VS Code conversation around a clickable, searchable composer menu, inline command panels and parameter forms. Keep model, mode, permissions, goals, skills, MCP, sessions and process controls in the conversation; replace top-bar confirmation and secret-input dialogs with stable inline cards. Preserve drafts, validate form and review responses, and invalidate stale panel actions across navigation and session changes.
- Restore safe Markdown replies with tables and copyable code. Add a theme-aware Reuleaux icon system, conversation review cards with file-by-file native diff links, explicit approval scopes and denial feedback, and a responsive work overview for plans, progress, processes, agents, Git, diagnostics and context usage. Extend Chinese/English UI, real core/native-host regressions and browser coverage, including offline HTML previews.
- Resolve Windows short-path aliases when matching pending review files to unsaved editor documents, so inline approval guards recognize the same file under either path spelling.

## 0.11.0 - 2026-09-24

- Add a workspace-host VS Code extension for local and Remote workspaces, with automatic core discovery, a checksum-verified private installer, persistent sidebar/editor conversations, native frozen diff approvals, selection/diagnostic context and clipboard/file uploads. Ordinary and steering input appears immediately; uploads finish in the background before the owning message is submitted. Include Chinese/English UI, VS Code language selection and native host/browser integration tests.

- Publish the VS Code VSIX with the matching bundled core alongside the Python distributions, peer binaries and host images. Run Windows CI on Node 22/24 for native VS Code, bilingual Chromium UI, TUI and packaged installation, including LF/CRLF preservation, Unicode/space-containing paths, dirty-file protection and process cleanup.

- Cancel pending RPC input and approval interactions when stopping or interrupting a turn, so a native dialog cannot leave the task waiting after Stop.

- Track connection-owned unsaved editor documents with monotonic revisions and recheck them before built-in file mutations, including automatically approved and delegated edits.

- Expose approval-bound before/after document snapshots through bounded RPC pages for native editor diffs. Text previews and document snapshots share one captured revision; cancellation invalidates the document reader.

- Split provider request projection and prompt/schema caches out of the agent loop, with dedicated replay state and an explicit host capability contract.

- Separate tool-result validation and failure aggregation, session payload validation, stable LSP document reads, and delegated result projection from their execution/storage managers. Delegated result projection receives an explicit evidence snapshot instead of parent/child agents.

- Move tool contracts and pure prompt policy into domain, assemble integration hooks and subagent restore in the host/extension layer, and inject platform shell selection at agent construction. Enforce the domain's runtime dependency direction with an architecture check.

- Show ordinary and steering messages immediately on Enter and clear the sent draft before RPC/history I/O. Track sending, queued and unconfirmed delivery separately, correlate applied events without duplicate user messages, preserve new drafts, and retry retained messages with the same submission ID via `/retry`. Applied events take precedence over late RPC failures so successful messages do not prompt a retry.

- Cancel timed-out automatic reviews, bound each reviewer's active worker to one, and prevent expired queued reviews from issuing later LLM requests; dispose reviewers with the runtime.

- Preserve early interaction cancellation across Python/TypeScript request scheduling, close deferred modals on disconnect, and let backend cancellation settle without a frontend reply.

- Bound PTY input backpressure and separate process control from input/state locks; shutdown advances to termination even when an interrupt adapter stalls. ConPTY data writers remain serialized without holding up interrupt, resize or close.

- Kept exit and diagnostic events on the live session ledger, preventing duplicate sequence numbers after `/quit` and late background events. Explicit saves now share the live snapshot writer so older snapshots cannot overwrite exit state.

## 0.10.5 - 2026-09-23

- Fixed a confirmed deadlock between `report_progress` / `update_plan` and background session snapshots by publishing after releasing the controller lock.
- Unified context, snapshot-writer and steering lock order to prevent hangs during context replacement, initial saves, compression usage accounting and steering application.
- Moved steering snapshot flushes outside RPC admission locks, preventing submission and shutdown from deadlocking with Goal state publication while preserving durable admission and save-before-acknowledgement behavior.
- Added deterministic subprocess concurrency regressions and documented the runtime lock-order audit without weakening ledger fsync or shutdown persistence.

## 0.10.4 - 2026-09-23

- Reused unchanged persisted records during exit saves and kept shutdown connected until durable saving finishes, with progress messages, elapsed time and explicit confirmation before forced exit.
- Bounded restored conversation previews by encoded size and entry count, keeping full session history available through paged history queries.
- Detached TUI controller subscriptions and invalidated pending view work on disposal, preserving the host-owned runtime connection across view lifecycles.
- Extracted the shared, zero-runtime-dependency TypeScript client into `@reuleauxcoder/client`, with browser-safe contracts and optional Node adapters for future VS Code Remote and desktop frontends.
- Added session-bound ordinary attachment uploads into `.rcoder/attachments`, with a 64 MiB file limit, 256 KiB chunks, bounded disk streaming, safe filenames and relative-path references. Browser and Node clients share the same byte-source API; uploads do not automatically parse or submit file contents.
- Stabilized shutdown-notification and process-output integration tests by waiting for observable delivery and readiness.

## 0.10.3 - 2026-09-22

- Routed CLI, host status and remote relay views through the shared JSON-RPC runtime, keeping backend ownership and cleanup in entrypoint composition. Remote peers retain independent runtimes across chats.
- Separated lightweight Python client imports and browser-compatible TypeScript message clients from backend and Node adapters. Added capability-based frontend profiles and byte-based image uploads, with documented host boundaries for future Tauri and VS Code Remote adapters.
- Kept interrupted reasoning and response history independent of display preferences, and delayed restored goal activation until the frontend is ready.
- Drained earlier RPC notifications before reporting idle, preserving final responses when snapshots arrive before completion callbacks.
- Fixed relay shutdown races during peer initialization and approval registration, serialized checkpoints with final exit saves, and treated cancelled Go peer result posts as normal shutdown.

## 0.10.2 - 2026-09-21

- Added `/shell` selection with executable names, paths and environment labels, including lazy discovery of shells inside a chosen Windows WSL distribution. New processes and model shell guidance follow the selection; existing processes stay unchanged, scoped children inherit an isolated preference, and `/shell auto` restores automatic selection.
- Reused unchanged composed terminal rows across frames, keyed by width and ordered clipped/transformed writes, avoiding repeated cell-grid construction and serialization without changing animation timing.
- Skipped ANSI style-difference allocation for adjacent characters with identical styles, preserving upstream transitions and closing sequences byte for byte.
- Reused bounded ANSI parsing and Unicode width caches across Ink frames, scoped to each terminal root. A version/hash-checked adapter keeps source runs and release bundles consistent, with byte-for-byte upstream renderer regression tests.
- Cached fitted terminal rows with entry and memory limits, avoiding repeated ANSI clipping for rows shared by adjacent frames while preserving style closures and Unicode widths.
- Removed TUI scroll easing and input debounce: wheel and keyboard navigation publish their full movement immediately. Reading history remains paused through output, resize and detail changes, with a new-output indicator and explicit Ctrl+End resume.
- Unified wheel/page navigation across TUI lists, approvals and content panels. Scrolling preserves selection; confirming an offscreen selection first reveals it. Arrow navigation stops at list boundaries.
- Added visual-line Up/Down editing with Unicode cell geometry and remembered columns. Empty-input arrows and Alt+Up/Down recall history, restoring the original draft, cursor and image attachments; form fields use Shift+Tab to go back.
- Separated TUI mouse-wheel reports from keyboard input so scrolling cannot replace a draft with input history. Added `--no-mouse` for native terminal selection and restored mouse modes on exit.
- Bounded tool-output projection memory by locating retained head/tail lines without splitting the whole result. Full-output archives now encode, write and hash bounded chunks in one pass.
- Replaced shell's 50 ms remote polling loop with cancellable long waits. Interrupting a wait keeps the process running and preserves unread output for the next poll.
- Broadcast peer output changes to all concurrent poll consumers, keeping process observation and tool waits responsive together.
- Pruned glob traversal to directories that can still match the pattern, in both local workspaces and remote peers.
- Paged file reads in local and remote workspace adapters, with bounded line retention, a 256 Ki-character page budget and explicit continuation instead of whole-file downloads. Older peers require an upgrade for paged reads; explicit full reads remain available.
- Reported incomplete directory scans even when filtering leaves no matches, instead of incorrectly claiming that matching files do not exist.
- Waited for RPC transport cleanup before exiting the stdio backend, preventing buffered-output shutdown races.

## 0.10.1 - 2026-09-20

- Returned fresh LSP diagnostics directly with successful file edits and writes, preserving the original tool output and retaining diagnostics in conversation history.
- Added a configurable one-second edit diagnostic wait, with event-driven wakeups, cancellation support and request-time fallback for late results without duplicate delivery.
- Shared bounded diagnostic projections across immediate and deferred delivery, with protocol tests for push/pull servers, timeout fallback and cancellation.

## 0.10.0 - 2026-09-17

- Added image inputs across Chat Completions, Responses and Anthropic Messages. Model profiles declare `support_modal: [text, image]`; omitted capabilities default to text only.
- Preserved immutable image references through history and model switches, with request-only placeholders for text models. Images follow effective history by default, with optional `user_turn` retention that shares ownership across steering, tools and automatic goal continuations.
- Added image path paste recognition and inline `[Image #N]` markers in the CLI and TUI, plus session-bound chunked uploads from local frontends to SSH backends. Native screenshot clipboard bridging and remote peer image imports remain deferred.
- Compressed ordinary images to 256 KiB and a 2000 px maximum edge by default, added bounded detail crops through `view_image`, and separated the 1 GiB per-session original cache from persistent sent variants. Finite HTTP 413 recovery and per-attempt Base64 accounting make image traffic visible.
- Bounded local regex search and moved remote searches to peer-side execution, with shared matching, output budgets and compatibility checks.
- Unified bounded LSP diagnostic projections, woke waiting readers on publication, and folded diagnostics behind TUI detail controls.
- Added shared proxy routing for web tools, a context compression strategy picker, and process browsing and controls inside TUI panels.
- Fixed TUI IME cursor positioning across independent frame updates, and wrapped and folded Markdown tables across history blocks.
- Repaired legacy session event sequences and prevented sequence reuse across store-side event creation.
- Preserved interrupts received after RPC admission but before chat or command execution starts, while clearing previous stop state when admitting the next operation.
- Staged freshly built release peers into Docker images instead of shipping older checked-in binaries, and recorded the tag commit explicitly in GitHub Release metadata.
- Received fragmented TUI RPC frames without repeatedly copying their prefixes, and maintained bounded streaming shell previews without rescanning complete output. Expanded tool records retain the full output.
- Serialized session manifests without copying separately stored replay artifacts, and reused committed message hashes for request and live-session provenance, rebuilding indexes after history replacement or restore.

## 0.9.3 - 2026-09-11

- Prioritized scroll frames over event batching, added immediate first-row feedback, and reused stable sidebar/text surfaces. Reproducible Ink benchmarks now cover continuous panel and transcript scrolling, input latency, idle RPC traffic, and multi-megabyte streaming replies.
- Shared the local animation scheduler across busy indicators, panel transitions and the startup logo, with theme-aware fading at the logo's disappearing edge. Animation cadence remains independent of backend events and performance reporting.
- Incrementally split the tail of streaming replies and reasoning, retained bounded visible-row caches, and avoided repeated panel wrapping and full-history activity scans.
- Suppressed unchanged runtime snapshots and Git redraws, added conditional snapshot reads for CLI/TUI clients, and reduced idle TUI polling while preserving event-driven updates.
- Fixed recursive Markdown link rendering that could terminate the TUI with a stack overflow, and prevented stale asynchronous panel responses from overwriting newer state.
- Isolated failure-recording errors so the original runtime failure remains available.

## 0.9.2 - 2026-09-11

- Added persistent session goals with shared CLI/TUI controls, model-facing create/read/complete tools, automatic continuation, user-input priority, pause/resume and recovery across restarts and compaction.
- Defaulted goal budgets to unlimited. Optional cumulative limits count input minus cached input plus output across main, summary and goal-owned subagent requests; estimated usage is labelled and budget exhaustion allows a final wrap-up.
- Unified bounded session-history search, message/event reads and artifact pagination over a rebuildable index, with stable source references preserved through compaction.
- Added paged history browsing/search in the TUI and bounded transcript layout caching for long sessions. The sidebar now displays goal status, objective and usage.
- Corrected Anthropic input accounting to include cache creation and reads before applying the shared cache deduction, and highlighted Node installation guidance when the launcher falls back to the CLI.

## 0.9.0 - 2026-09-10

- Migrated chat, slash commands and approvals to a shared bidirectional JSON-RPC runtime, with command-owned panels and typed actions for independent frontends.
- Added a React + Ink TUI with configurable semantic themes, responsive session/Git sidebar, guided approvals, compact tool groups, Markdown reasoning, visible queues and a collapsing startup header.
- Replaced the Python mini-TUI with a linear CLI using native terminal scrollback, while preserving command and interaction support through the same runtime.
- Bundled the TUI and its JavaScript dependencies into wheels and source distributions. `rcoder` selects the TUI when Node >=22 and a terminal are available, explains CLI fallback, and provides explicit `rcoder-cli` and `rcoder-tui` entry points without an npm install step.
- Made new sessions discoverable immediately and checkpointed response, reasoning and tool output for recovery after unexpected interruption. Restored partial output is marked as interrupted without automatically replaying work; the last pending batch and unsent drafts are not covered.
- Fixed stopping-state cleanup, output-follow scrolling and Windows CLI prompt cancellation coverage; added frontend, packaging and isolated-install CI checks.
- Removed retired adapters, duplicate command registration and redundant state, and made unexpected command and startup failures propagate with diagnostics.

## 0.8.2 - 2026-09-01

- Fixed Responses fallback replay to encode assistant text as `output_text`, preventing invalid `input_text` payloads and intermittent HTTP 400 failures after context reconstruction.

## 0.8.1 - 2026-08-27

- Defaulted Responses prompt caching to implicit mode for broader model compatibility while retaining explicit cache breakpoints as an opt-in policy.
- Fixed Responses stream lifecycle reporting so the TUI leaves its first-response waiting state as soon as a response starts.
- Added independently configurable automatic snip, semantic-summary, and emergency-collapse strategies with global defaults, per-model overrides, runtime switching, session restore, and subagent inheritance.
- Stabilized the cross-platform remote-process lifecycle integration test by waiting through the process deadline and relay grace period while preserving actionable terminal diagnostics.

## 0.8.0 - 2026-08-27

- Added a configurable OpenAI-compatible Responses request mode alongside the existing Chat Completions default, keeping canonical conversations local while rebuilding a stateless full request on every round.
- Added native encrypted-reasoning and tool-call replay, streamed text/reasoning/refusal/tool-call normalization, cached-input usage reporting, and request-mode-aware model profile switching.
- Added stable session prompt-cache keys and explicit or implicit cache policies that keep volatile execution overlays outside persisted history and after the stable cache boundary.
- Reduced the initial shell yield to five seconds and removed redundant copies and legacy mutation paths from the agent and workspace pipelines.

## 0.7.0 - 2026-08-12

- Added a provider-neutral model boundary and a native Anthropic Messages/SSE transport with typed tool, thinking, usage, protocol and transport handling.
- Reworked LSP lifecycle and diagnostics around per-transport concurrency, generation-safe state, bounded end-to-end deadlines, exact document synchronization, late diagnostic carry-forward, stderr/performance telemetry, and explicit `lsp_diagnostics` and scoped `lsp_restart` tools.
- Added generation-safe MCP runtime slots, connect/reconnect single-flight, truthful disconnect/EOF state, dynamic `tools/list_changed` reconciliation, atomic Agent catalog updates, refresh/renew telemetry, and bounded process-tree cleanup.
- Added bounded/coalescing TUI event delivery and generation-safe asynchronous transcript resize prewarming with cache and latency observations.
- Added a rebuildable SQLite session inventory projection with crash-window dirty markers, freshness validation, automatic corruption recovery, and fast aggregate queries while retaining ledger/replay files as authority.
- Preserved safe failure facts across hooks, tools, LSP, MCP, startup callbacks, session restore and UI observers so primary failures remain explicit and only secondary runtime-crashing failures are isolated.

## 0.6.3 - 2026-08-01

- Prevented startup and session-restore stalls by lazily initializing the tokenizer, reporting vocabulary-load progress, bounding tokenizer setup time, and falling back to a deterministic character/word estimate with conservative handling for long unbroken text when exact counting is unavailable.
- Added bounded runtime performance telemetry for startup, hooks, model calls, tools, MCP, context work and persistence, exposed through `/status perf`, alongside short-lived Git and project-context caches.
- Made archived tool-output recovery session-aware and character-paged, with exact continuation hints and no recursive truncation or re-archiving of `artifact_read` results.
- Sanitized terminal control characters before measuring TUI display width.

## 0.6.2 - 2026-07-29

- Added `web_fetch` and `web_search` network tools with warn-level approval and per-URL/query grants, a `web` config section, HTML-to-Markdown retrieval with size and timeout caps, and unified dual-provider search (Exa/Parallel) with per-call rotation, failover and optional API-key overrides.
- Hardened the web tools with bounded streamed responses, cancellable in-flight calls, credential-safe failure reporting, and strict redirect/provider parsing.

## 0.6.1 - 2026-07-29

- Serialized side-effecting tool calls and added revision-aware, verified workspace mutation receipts so local and remote edits report external changes, conflicts and uncertain outcomes instead of silently losing them.
- Applied queued user steering at interrupt boundaries with explicit per-call interruption policies, while relaying active-chat controls through remote peers.
- Made in-flight MCP cancellation prompt and quarantined late results without unsafe retries.
- Fixed the verified-edit regression coverage to preserve both LF and CRLF content consistently across Linux and Windows.

## 0.6.0 - 2026-07-28

- Added session-owned resumable shell processes with independent initial-yield and hard-runtime deadlines, plus `shell_session` polling, TTY input, soft interrupt and process-tree termination.
- Added bounded local PTY/ConPTY and remote process primitives, secure direct terminal input, request-time session inventory, live process UI events and `/ps` controls across user turns and context compaction.
- Preserved shell commands unchanged through structured shell argv while reporting schema, capability, policy and resource rejections before dispatch and ambiguous post-dispatch operations as explicit execution facts.
- Hardened process lifecycle behavior with bounded output and input, idempotent controls, monotonic remote state, concurrent approval-aware tool dispatch, capacity accounting and bounded shutdown/reap reporting.

## 0.5.1 - 2026-07-28

- Reorganized the production prompt_toolkit TUI into focused interface modules and moved TUI-only code out of the plain CLI package without changing user-facing behavior.
- Colocated typed interactive panel contributions with their command features while keeping selection, focus, refresh and canonical slash-command execution in a generic TUI host.
- Replaced import-time command, tool and hook registration with explicit ordered contributions and tightened runtime dependency injection and tool scope enforcement.
- Improved session persistence bounds, request retry behavior, cancellation recovery, remote action-registry reuse and retained transcript compatibility.

## 0.5.0 - 2026-07-21

- Reworked interactive command surfaces into panels: a registry-driven slash command popup, a modal selection panel piloted by /mode, two-level /model and /approval editors with rule deletion, toggle panels for /mcp and /skills, a /thinking effort picker, a /session picker with live text filtering, and an /agents jobs browser with per-job actions.
- Formatted every command view as aligned text with empty-state hints, retiring raw JSON dumps; the execution panel now shows the active model and context capacity.
- Added queued user steering above the input lane with a dedicated transcript event, turn pivoting on interrupt, and safe/stateful command policies during active turns.
- Persisted skills-disabled state and runtime state per session, initialized MCP concurrently, and lazy-loaded the subagent runtime.
- Improved performance through incremental artifact persistence, prompt/schema/hook caching, bounded stream queues with prompt cancellation abort, and startup/exit session scan avoidance.
- Fixed approval-time draft preservation with Y/N single-key handling, cancellation resets between operations, provider consumer cleanup, preflight rejection of invalid tool calls, CJK markdown width handling, and defaulted shell output filtering (rtk) to off.

## 0.4.4 - 2026-07-14

- Reworked automatic context compression into cache-preserving capacity tiers: deterministic snip commits from 60% only when it reclaims at least 20% of total request capacity, semantic summary starts at 75%, and 90% remains emergency-only.
- Decoupled progress reporting from compression, calibrated reclaim estimates from upstream usage, emitted compression lifecycle UI before slow work, and kept storage/UI token projections consistent.
- Preserved at least the five latest user turns across summaries while aligning the retained boundary to complete protocol rounds so tool calls and results remain adjacent.

## 0.4.3 - 2026-07-13

- Added bounded Git working-state and changed-HEAD summaries to the volatile request overlay, alongside stale-safe LSP diagnostics, without mutating replay history or sampling remote/child workspaces.
- Hardened global/workspace notes with durable scoped storage and editing, capped all active subagents globally at four, and tightened capacity and terminal-event behavior.
- Improved mini-TUI structure, transcript grouping, Markdown scroll anchoring and rendering performance through incremental retained state, LRU caching and plain-text fast paths.
- Made local and remote workspace search primitives faster and cross-platform while preserving result semantics, and allowed external read-only access with exact approval previews for external mutations.
- Added SOCKS proxy support and fixed the remote peer process race that could lose stdout/stderr from immediately exiting commands.

## 0.4.2 - 2026-07-13

- Hardened asynchronous subagent lifecycle handling with isolated workers, durable guidance parking/resume, stable mailbox ordering, parallel broker request queuing, terminal-result delivery receipts, partial handoffs at round limits, and strict root/child tool scopes.
- Improved the FORGE mini-TUI with a virtualized retained Markdown transcript, native terminal text selection, wheel/page scrolling, sticky tail-follow, resize-safe reflow, review-time scrolling, corrected transcript chronology, and `/new` canvas reset.
- Added compact live subagent activity, budget and delivery projections while keeping child tool chatter out of the root transcript and retiring terminal rows when a new subagent batch starts.
- Strengthened context and replay behavior with cache-aware dynamic execution state, actual usage observations, structured delegated final reports, untrusted-data boundaries, checkpointed resume, and stale-generation quarantine.
- Tightened cancellation, approval inheritance, effect uncertainty, workspace refresh, timeout accounting, progress phases, and provider request budgets across local and remote execution paths.

## 0.4.1 - 2026-07-12

- Added actual-first context budgeting, cache-aware rewrite planning, validated partial/phase/recovery summaries with ledger provenance, canonical replay envelopes including wire settings, append-only history, exact hook-transformed request audit artifacts and persisted compaction checkpoints.
- Added root-scoped approval coordination, explicit fail-closed auto-review profiles and inherited subagent policy without inherited one-shot decisions.
- Added crash-recoverable typed immediate-parent subagent mailboxes, audited parent directives, awaited/detached continuation, runtime-managed execute→verify barriers, user steering at safe boundaries, persisted job lifecycle/stale recovery and execute-result conflict detection.
- Added authoritative Plan/Progress control state and an ephemeral request overlay that stays out of conversation history while remaining auditable.
- Added the prompt_toolkit FORGE mini-TUI with a persistent execution panel, scrollable transcript, focused approval pane, real-event activity leases, resize reflow and deterministic Ctrl+C behavior.
- Made `/agents` the canonical subagent control surface; `/jobs` remains compatible.

## 0.4.0 - 2026-07-12

- Added typed runtime events, structured tool outcomes, a deterministic presentation reducer, typed command views, and shared interaction coordination.
- Migrated local and remote CLIs to the same presentation path and reduced the remote peer to transport, terminal, interaction, workspace, and process primitives.
- Added scoped extension lifecycles, isolated subagent tools and generations, and stale-safe LSP diagnostic routing.
- Added TypeScript 7 native LSP support while retaining an explicit TypeScript 6 legacy path.
- Added cross-language protocol fixtures, peer checksum verification, cross-platform release artifacts, and CI size/dependency gates.
- Consolidated effective configuration diagnostics and confined legacy model aliases to configuration migration.
