"""Machine-readable exec and read-only review commands."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from uuid import uuid4

from reuleauxcoder.domain.exec import ExecSpec, get_execution_policy, valid_exec_id
from reuleauxcoder.domain.jobs import EXIT_CODES, JobCheck
from reuleauxcoder.extensions.worktree import (
    WorktreeRecord,
    cleanup_worktree,
    resolve_repo_topology,
    resolve_worktree_base_sha,
)
from reuleauxcoder.infrastructure.persistence.job_store import (
    LeaseBusy,
    is_locked,
    lease,
    read_json,
)
from reuleauxcoder.infrastructure.persistence.run_paths import (
    ExecJournal,
    ExecStore,
    ensure_store_outside_workspace,
    resolve_workspace_lock_root,
    validate_output_path,
    validate_store_layout,
    workspace_unattended_lock_path,
)
from reuleauxcoder.infrastructure.version_control.review_diff import collect_review_diff
from reuleauxcoder.interfaces.jobs import _print, _text

_COMMANDS = ("status", "list", "logs", "pause", "cancel", "cleanup")


def _parser(review, command):
    prog = "rcoder review" if review else "rcoder exec"
    parser = argparse.ArgumentParser(
        prog=f"{prog} {command}" if command else prog,
        description="Review Git changes" if review else "Run a non-interactive task",
        epilog=None if review or command else "Run commands: " + ", ".join(_COMMANDS),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--store", type=Path, help="Private run registry (default: ~/.rcoder/exec)"
    )
    if command:
        if command == "list":
            parser.add_argument("--alive-only", action="store_true")
        else:
            parser.add_argument("id")
        if command == "logs":
            parser.add_argument("--after", type=int, default=0)
            parser.add_argument("--limit", type=int, default=100)
        if command == "cleanup":
            parser.add_argument("--remove-worktree", action="store_true")
            parser.add_argument("--remove-state", action="store_true")
            parser.add_argument("--force", action="store_true")
        return parser

    source = parser.add_mutually_exclusive_group(required=not review)
    source.add_argument("prompt", nargs="?")
    source.add_argument("--task-file", help="UTF-8 instructions, or - for stdin")
    parser.add_argument("--cwd", default=Path.cwd(), type=Path)
    parser.add_argument("--id")
    parser.add_argument("--config")
    parser.add_argument("-m", "--model")
    parser.add_argument("--effort", choices=("low", "medium", "high"))
    parser.add_argument("-o", "--output")
    parser.add_argument("--ephemeral", action="store_true")
    parser.add_argument("--max-seconds", type=float)
    if review:
        parser.set_defaults(policy="read-only")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--uncommitted", action="store_true")
        mode.add_argument("--base", metavar="REF")
    else:
        parser.add_argument(
            "--policy",
            choices=("read-only", "workspace-auto"),
            default="workspace-auto",
            help="Default workspace-auto permits writes and shell with host permissions. "
            "Use an OS sandbox or container for isolation.",
        )
        parser.add_argument("--lsp", choices=("auto", "off", "on"))
        parser.add_argument("--objective")
        parser.add_argument("--token-budget", type=int)
        parser.add_argument("--max-no-progress-turns", type=int)
        parser.add_argument("--protect", action="append", metavar="GLOB")
        parser.add_argument("--artifact", action="append", metavar="RELPATH")
        parser.add_argument("--check-argv", action="append", metavar="JSON_ARRAY")
        parser.add_argument("--no-commit", action="store_true")
        parser.add_argument("--worktree", action="store_true")
        parser.add_argument("--worktree-base", metavar="REF")
    return parser


def _query(command, args):
    store = ExecStore(args.store)
    if command == "list":
        return store.list_runs(alive_only=args.alive_only)
    if command == "status":
        return store.status(args.id)
    if command == "logs":
        events = store.read_logs(args.id, after=args.after, limit=args.limit)
        return {"events": events, "cursor": events[-1]["seq"] if events else args.after}
    return store.control(args.id, command)


def _cleanup(args):
    store = ExecStore(args.store)
    run_id = valid_exec_id(args.id)
    paths = store.paths(run_id)
    paths.spec_file.stat()  # Never create a lock file for an unknown run ID.
    remove_worktree = args.remove_worktree or not args.remove_state
    with lease(paths.run_lock):
        spec = store.spec(run_id)
        result = {
            "run_id": run_id,
            "worktree": None,
            "state_removed": False,
        }
        if spec.worktree and (remove_worktree or args.remove_state):
            if not paths.worktree_file.is_file():
                raise ValueError("Worktree record is missing")
            record = WorktreeRecord.from_dict(read_json(paths.worktree_file))
            if remove_worktree or record.state != "removed":
                topology = resolve_repo_topology(Path(spec.workspace))
                result["worktree"] = cleanup_worktree(
                    record,
                    expected_run_id=run_id,
                    expected_store_root=store.root,
                    expected_source_repo_root=topology.current_toplevel,
                    expected_base_sha=spec.worktree_base_sha,
                    worktree_file=paths.worktree_file,
                    force=args.force,
                )
        if args.remove_state:
            if paths.patch_file.exists() and not args.force:
                raise ValueError(
                    "changes.patch exists; pass --force to remove exec state"
                )
            store.remove_state(run_id)
            result["state_removed"] = True
        return result


def _launch(args, review, store):
    policy = get_execution_policy(args.policy)
    run_id = valid_exec_id(args.id) if args.id is not None else uuid4().hex
    topology = None
    base_ref = None
    base_sha = None
    if not review and args.worktree:
        topology = resolve_repo_topology(args.cwd)
        base_ref, base_sha = resolve_worktree_base_sha(
            topology, args.worktree_base
        )
    prompt = _text(args.task_file) if args.task_file is not None else args.prompt
    bundle = None
    if review:
        bundle = collect_review_diff(
            args.cwd,
            mode="base" if args.base is not None else "uncommitted",
            base_ref=args.base,
        )
        instructions = (
            "Review the changes for actionable defects and regressions. "
            "Give file and line references, explain impact, and note any coverage gaps."
        )
        prompt = f"{instructions}\n{prompt or ''}\n\n{bundle.prompt_block}"
    options = {}
    if not review:
        options = dict(
            lsp=args.lsp or ("auto" if policy.uses_goal else "off"),
            objective=args.objective or "",
            token_budget=200000
            if policy.uses_goal and args.token_budget is None
            else args.token_budget,
            max_no_progress_turns=3
            if policy.uses_goal and args.max_no_progress_turns is None
            else args.max_no_progress_turns,
            protect=tuple(args.protect or ()),
            artifacts=tuple(args.artifact or ()),
            checks=tuple(
                JobCheck(json.loads(value)) for value in args.check_argv or ()
            ),
            no_commit=args.no_commit,
            worktree=bool(args.worktree),
            worktree_base=base_ref if args.worktree else args.worktree_base,
            worktree_base_sha=base_sha,
        )
    spec = ExecSpec(
        prompt=prompt,
        workspace=str(args.cwd),
        policy=policy.name,
        config=args.config,
        model=args.model,
        effort=args.effort,
        ephemeral=args.ephemeral,
        output_path=args.output,
        max_seconds=args.max_seconds
        if args.max_seconds is not None
        else (900.0 if policy.uses_goal else 300.0),
        review_mode=bundle.mode if bundle else None,
        review_base=bundle.base_ref if bundle else None,
        **options,
    )
    paths = store.paths(run_id)
    if paths.run_dir.exists():
        if store.spec(run_id) != spec:
            raise ValueError("Exec ID already belongs to a different specification")
        state = store.status(run_id)
        _print(state)
        return EXIT_CODES.get(state["status"], 1)
    if args.output is not None:
        validate_output_path(
            Path(args.output),
            store_root=store.root,
            forbidden_lock_dirs=(
                paths.locks_dir,
                Path.home() / ".rcoder" / ".worktree-locks",
            ),
            forbidden_files=(
                resolve_workspace_lock_root(args.cwd)
                / ".rcoder"
                / "unattended.lock",
            ),
        )
    if spec.worktree:
        validate_store_layout(
            paths,
            topology.forbidden_store_roots,
            worktree_target=store.root
            / ".worktrees"
            / f"{topology.repo_hash}-{run_id}",
        )
    if (
        policy.requires_workspace_lease
        and not spec.worktree
        and is_locked(workspace_unattended_lock_path(spec.workspace))
    ):
        raise LeaseBusy("Another unattended run owns this workspace")
    run_id, created = store.create(spec, run_id)
    if not created:
        state = store.status(run_id)
        _print(state)
        return EXIT_CODES.get(state["status"], 1)
    if bundle:
        ExecJournal(store, run_id).update(review=bundle.metadata())

    from reuleauxcoder.interfaces.entrypoint.exec import run_exec

    with redirect_stdout(sys.stderr):
        code, handoff = run_exec(store, run_id, created)
    if spec.output_path is None:
        _print(handoff)
    return code


def _main(argv, *, review):
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv.pop(0) if not review and argv and argv[0] in _COMMANDS else None
    try:
        args = _parser(review, command).parse_args(argv)
    except SystemExit as exc:
        return exc.code
    try:
        if command == "cleanup":
            _print(_cleanup(args))
            return 0
        if command:
            _print(_query(command, args))
            return 0
        store = ExecStore(args.store)
        if not args.ephemeral or args.store is not None:
            ensure_store_outside_workspace(store.root, args.cwd)
        with ExitStack() as scope:
            if args.ephemeral:
                ensure_store_outside_workspace(Path(tempfile.gettempdir()), args.cwd)
                temp = scope.enter_context(
                    tempfile.TemporaryDirectory(prefix="rcoder-exec-")
                )
                store = ExecStore(temp)
            return _launch(args, review, store)
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        print(f"rcoder {'review' if review else 'exec'}: {error}", file=sys.stderr)
        return 2


def main_exec(argv=None):
    return _main(argv, review=False)


def main_review(argv=None):
    return _main(argv, review=True)
