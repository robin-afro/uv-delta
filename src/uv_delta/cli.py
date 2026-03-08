"""Command-line interface for uv-delta.

Provides sub-commands:

* ``run`` – compare the current branch against a base branch to find impacted
  packages in a UV workspace.
* ``init`` – generate a default ``delta.toml`` configuration file.
* ``list-packages`` – list all packages in the workspace.

All diagnostic / progress output is written to **stderr** so that stdout remains
clean for machine-consumable JSON.

Examples::

    # Find impacted packages (compares current branch against main)
    uv-delta run --base main

    # Verbose output (changed files, timing)
    uv-delta -v run --base main

    # Full diagnostics (workspace graph, file counts, etc.)
    uv-delta -vv run --base main

    # Compare two explicit branches
    uv-delta run --base main --head feature-branch

    # Generate a default config
    uv-delta init
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import NoReturn, Sequence

from uv_delta.config import ConfigError, generate_default_config, load_config
from uv_delta.delta import (
    format_impact_summary,
    format_package_flags,
    format_package_list,
    get_impacted_packages,
)
from uv_delta.git import (
    GitError,
    get_diff,
    get_diff_between_refs,
    get_top_level,
    run_git,
)
from uv_delta.models import DeltaConfig, GitConfig, Impact, WorkspaceTree
from uv_delta.workspace import WorkspaceError, analyze_workspace

__all__ = ["main"]

_VERSION = "0.1.0"

# ---------------------------------------------------------------------------
# Verbosity
# ---------------------------------------------------------------------------

VERBOSITY = 0


def _stderr(message: str = "", level: int = 1) -> None:
    """Print a diagnostic message to stderr if verbosity is high enough.

    Levels:
        0 – always shown (summaries, errors).
        1 – shown with ``-v`` (changed files, branch info, timing).
        2 – shown with ``-vv`` (full workspace analysis details).
    """
    if VERBOSITY >= level:
        print(message, file=sys.stderr)


def _fatal(message: str, exit_code: int = 1) -> NoReturn:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(exit_code)


def _elapsed(start: float) -> str:
    dt = time.monotonic() - start
    if dt < 1:
        return f"{dt * 1000:.0f}ms"
    return f"{dt:.2f}s"


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="uv-delta",
        description=(
            "Detect which packages in a UV workspace are impacted by Git "
            "changes. Build, test, and lint only the packages you need."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  uv-delta run --base main\n"
            "  uv-delta run --base main --head feature-branch\n"
            "  uv-delta -v run --base main\n"
            "  uv-delta init\n"
            "\n"
            "All diagnostic output goes to stderr; results go to stdout."
        ),
    )
    parser.add_argument(
        "-V", "--version",
        action="version",
        version=f"%(prog)s {_VERSION}",
    )
    parser.add_argument(
        "-c", "--config",
        metavar="PATH",
        help=(
            "Path to a delta.toml configuration file. "
            "If omitted, looks for delta.toml in the current directory "
            "or workspace root."
        ),
    )
    parser.add_argument(
        "-v", "--verbose",
        action="count",
        default=0,
        help=(
            "Increase output verbosity. Use once (-v) for changed files "
            "and timing, twice (-vv) for full workspace analysis details."
        ),
    )

    subparsers = parser.add_subparsers(
        dest="command",
        title="commands",
        description="Available sub-commands",
        required=True,
    )

    # ── run ───────────────────────────────────────────────────────────
    run_parser = subparsers.add_parser(
        "run",
        help="Find impacted packages by comparing branches.",
        description=(
            "Determine which packages are impacted by Git changes.\n\n"
            "  uv-delta run --base main\n"
            "  uv-delta run --base main --head feature"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    run_parser.add_argument(
        "--base",
        metavar="BRANCH",
        required=True,
        help=(
            "Base branch to compare against (e.g. 'main', 'origin/main'). "
            "The current working tree is used as the head unless --head is "
            "also given."
        ),
    )
    run_parser.add_argument(
        "--head",
        metavar="BRANCH",
        help=(
            "Head branch to analyze. When omitted the current working tree "
            "is used."
        ),
    )
    run_parser.add_argument(
        "--format",
        choices=["json", "list", "flags", "summary"],
        default="json",
        dest="output_format",
        help=(
            "Output format.  'json' (default) emits the full Impact JSON; "
            "'list' prints package names one per line; 'flags' prints "
            "'-p name' pairs; 'summary' prints the summary table only."
        ),
    )
    run_parser.add_argument(
        "--category",
        choices=["modified", "affected", "required"],
        default="affected",
        help=(
            "Which impact category to output when using --format list or "
            "--format flags. Default: 'affected'."
        ),
    )

    # ── init ──────────────────────────────────────────────────────────
    init_parser = subparsers.add_parser(
        "init",
        help="Generate a default delta.toml configuration file.",
        description=(
            "Write a delta.toml file with all default values and explanatory "
            "comments to the current directory (or a specified path)."
        ),
    )
    init_parser.add_argument(
        "-o", "--output",
        metavar="PATH",
        default="delta.toml",
        help="Output file path (default: delta.toml).",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite the file if it already exists.",
    )

    # ── list-packages ─────────────────────────────────────────────────
    list_parser = subparsers.add_parser(
        "list-packages",
        help="List all packages in the workspace.",
        description=(
            "Discover and print the names of all member packages in the "
            "UV workspace, one per line."
        ),
    )
    list_parser.add_argument(
        "--workspace-root",
        metavar="DIR",
        help="Explicit workspace root directory (auto-detected when omitted).",
    )

    return parser


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def _analyze_at_ref(
    git_root: Path,
    ref: str,
    config: DeltaConfig,
) -> WorkspaceTree:
    """Check out *ref* in a temporary git worktree, analyze it, and clean up."""
    tmp_dir = tempfile.mkdtemp(prefix="uv-delta-")
    try:
        _stderr(f"Analyzing {ref} ..", level=1)
        run_git(
            "worktree", "add", "--detach", "--force", tmp_dir, ref,
            cwd=git_root,
        )
        try:
            tree = analyze_workspace(
                workspace_root=Path(tmp_dir),
                config=config,
                quiet=(VERBOSITY < 2),
            )
            tree.files.make_relative_paths(Path(tmp_dir))
            return tree
        finally:
            run_git(
                "worktree", "remove", "--force", tmp_dir,
                cwd=git_root, check=False,
            )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _cmd_run(args: argparse.Namespace, config: DeltaConfig) -> None:
    """Handle the ``run`` sub-command."""
    start = time.monotonic()

    _stderr("Running delta..", level=1)
    _stderr(level=1)

    try:
        git_root = get_top_level()
    except GitError as exc:
        _fatal(str(exc))

    base_ref: str = args.base
    head_ref: str | None = args.head

    # --- Analyze baseline (base branch via worktree) ---
    try:
        baseline_tree = _analyze_at_ref(git_root, base_ref, config)
    except (GitError, WorkspaceError, OSError) as exc:
        _fatal(f"Failed to analyze base branch '{base_ref}': {exc}")

    # --- Analyze current (head branch or working tree) ---
    if head_ref:
        try:
            current_tree = _analyze_at_ref(git_root, head_ref, config)
        except (GitError, WorkspaceError, OSError) as exc:
            _fatal(f"Failed to analyze head branch '{head_ref}': {exc}")
    else:
        _stderr("Analyzing current working tree..", level=1)
        try:
            current_tree = analyze_workspace(
                config=config,
                quiet=(VERBOSITY < 2),
            )
            current_tree.files.make_relative_paths(git_root)
        except WorkspaceError as exc:
            _fatal(str(exc))

    # --- Git diff ---
    _stderr(level=1)
    _stderr("Looking up git changes..", level=1)
    _stderr(level=1)

    try:
        if head_ref:
            git_diff = get_diff_between_refs(git_root, base_ref, head_ref)
        else:
            git_config = GitConfig(base_branch=base_ref)
            git_diff = get_diff(git_root, git_config)
    except GitError as exc:
        _fatal(str(exc))

    # --- Handle no changes ---
    if not git_diff.changed and not git_diff.deleted:
        _stderr("No files have been changed or deleted, quitting.", level=0)
        empty = Impact()
        print(json.dumps(empty.to_dict(), indent=2))
        sys.exit(0)

    for f in git_diff.changed:
        _stderr(f"Changed file: {f}", level=1)
    for f in git_diff.deleted:
        _stderr(f"Deleted file: {f}", level=1)
    _stderr(level=1)

    # --- Compute impact ---
    impact = get_impacted_packages(baseline_tree, current_tree, git_diff, config)
    total_packages = len(current_tree.packages)

    # --- Output ---
    fmt = args.output_format

    if fmt == "json":
        print(json.dumps(impact.to_dict(), indent=2))
    elif fmt == "list":
        result = format_package_list(impact, args.category)
        if result:
            print(result)
    elif fmt == "flags":
        result = format_package_flags(impact, args.category)
        if result:
            print(result)
    # "summary" → only the summary table on stderr (below)

    _stderr(level=0)
    _stderr(format_impact_summary(impact, total_packages), level=0)
    _stderr(level=0)
    _stderr(f"Finished in {_elapsed(start)}", level=1)


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def _cmd_init(args: argparse.Namespace, _config: DeltaConfig) -> None:
    output_path = Path(args.output)

    if output_path.exists() and not args.force:
        _fatal(f"{output_path} already exists. Use --force to overwrite.")

    content = generate_default_config()
    output_path.write_text(content, encoding="utf-8")
    _stderr(f"Created {output_path}", level=0)
    _stderr(level=0)
    _stderr("Edit this file to customise uv-delta behaviour for your workspace.", level=0)


# ---------------------------------------------------------------------------
# list-packages
# ---------------------------------------------------------------------------


def _cmd_list_packages(args: argparse.Namespace, _config: DeltaConfig) -> None:
    workspace_root: Path | None = None
    if args.workspace_root:
        workspace_root = Path(args.workspace_root).resolve()

    try:
        from uv_delta.workspace import get_workspace_package_names
        names = get_workspace_package_names(workspace_root)
    except WorkspaceError as exc:
        _fatal(str(exc))

    for name in sorted(names):
        print(name)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> None:
    """Main entry point for the ``uv-delta`` CLI."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    global VERBOSITY
    VERBOSITY = args.verbose

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        _fatal(str(exc))

    handlers = {
        "run": _cmd_run,
        "init": _cmd_init,
        "list-packages": _cmd_list_packages,
    }

    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        sys.exit(1)

    handler(args, config)


if __name__ == "__main__":
    main()
