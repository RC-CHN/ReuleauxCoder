"""Machine-readable read-only exec and review commands."""

from __future__ import annotations

import argparse
import sys
import tempfile
from contextlib import ExitStack, redirect_stdout
from pathlib import Path

from reuleauxcoder.domain.exec import ExecSpec
from reuleauxcoder.domain.jobs import EXIT_CODES
from reuleauxcoder.infrastructure.persistence.run_paths import (
    ExecJournal,
    ExecStore,
    ensure_store_outside_workspace,
)
from reuleauxcoder.infrastructure.version_control.review_diff import collect_review_diff
from reuleauxcoder.interfaces.jobs import _print, _text

_COMMANDS = ("status", "list", "logs", "pause", "cancel")


def _parser(review, command):
    prog = "rcoder review" if review else "rcoder exec"
    parser = argparse.ArgumentParser(
        prog=f"{prog} {command}" if command else prog,
        description="Review Git changes" if review else "Run a single read-only task",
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
    parser.add_argument("--max-seconds", type=float, default=300.0)
    if review:
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--uncommitted", action="store_true")
        mode.add_argument("--base", metavar="REF")
    else:
        parser.add_argument(
            "--policy", choices=("read-only", "workspace-auto"), default="read-only"
        )
        parser.add_argument("--lsp", choices=("off", "on"), default="off")
        parser.add_argument(
            "--check-argv", action="append", help="Unavailable in read-only mode"
        )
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


def _launch(args, review, store):
    if getattr(args, "check_argv", None):
        raise ValueError("read-only does not permit --check-argv")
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
    spec = ExecSpec(
        prompt=prompt,
        workspace=str(args.cwd),
        policy=getattr(args, "policy", "read-only"),
        config=args.config,
        model=args.model,
        effort=args.effort,
        lsp=getattr(args, "lsp", "off"),
        ephemeral=args.ephemeral,
        output_path=args.output,
        max_seconds=args.max_seconds,
        review_mode=bundle.mode if bundle else None,
        review_base=bundle.base_ref if bundle else None,
    )
    run_id, created = store.create(spec, args.id)
    if not created:
        state = store.status(run_id)
        _print(state)
        return EXIT_CODES.get(state["status"], 1)
    if bundle:
        ExecJournal(store, run_id).update(review=bundle.metadata())

    from reuleauxcoder.interfaces.entrypoint.exec import run_exec

    with redirect_stdout(sys.stderr):
        code, handoff = run_exec(store, run_id)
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
