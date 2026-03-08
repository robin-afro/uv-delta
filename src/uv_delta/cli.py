"""Command-line interface for uv-delta.

Provides three sub-commands:

* ``analyze`` – snapshot the current workspace structure (file tree + dependency
  graph) and emit it as JSON on stdout.
* ``run`` – compare a baseline and current workspace snapshot against a Git diff
  to determine which packages are impacted, emitting the result as JSON on stdout.
* ``init`` – generate a default ``delta.toml`` configuration file in the current
  directory.

All diagnostic / progress output is written to **stderr** so that stdout remains
clean for machine-consumable JSON.

Examples::

    # 1. Analyze baseline (main branch)
    git checkout main
    uv-delta analyze > baseline.json

    # 2. Analyze feature branch
    git checkout feature-branch
    uv-delta analyze > current.json

    # 3. Determine impacted packages
    uv-delta run --baseline baseline.json --current current.json

    # Generate a default config
    uv-delta init
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import NoReturn, Sequence

from uv_delta.config import ConfigError, generate_default_config, load_config
from uv_delta.delta import (
    compute_unrelated_files,
    format_impact_summary,
    format_package_flags,
    format_package_list,
    get_impacted_packages,
)
from uv_delta.git import GitError, get_diff, get_top_level, is_inside_work_tree
from uv_delta.models import DeltaConfig, WorkspaceTree
from uv_delta.workspace import WorkspaceError, analyze_workspace, find_workspace_root

__all__ = ["main"]

# ---------------------------------------------------------------------------
# Version
# ---------------------------------------------------------------------------

_VERSION = "0.1.0"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _stderr(message: str = "") -> None:
    """Print a diagnostic/progress message to stderr."""
    print(message, file=sys.stderr)


def _fatal(message: str, exit_code: int = 1) -> NoReturn:
    """Print an error message to stderr and exit."""
    _stderr(f"Error: {message}")
    sys.exit(exit_code)


def _elapsed(start: float) -> str:
    """Return a human-friendly elapsed-time string."""
    dt = time.monotonic() - start
    if dt < 1:
        return f"{dt * 1000:.0f}ms"
    return f"{dt:.2f}s"


# ---------------------------------------------------------------------------
# Argument parser construction
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    """Construct the top-level argument parser."""
    parser = argparse.ArgumentParser(
        prog="uv-delta",
        description=(
            "Detect which packages in a UV workspace are impacted by Git "
            "changes. Build, test, and lint only the packages you need."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  uv-delta analyze > baseline.json\n"
            "  uv-delta run --baseline baseline.json --current current.json\n"
            "  uv-delta init\n"
            "\n"
            "All diagnostic output goes to stderr; JSON results go to stdout."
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
        "-q", "--quiet",
        action="store_true",
        default=False,
        help="Suppress diagnostic output on stderr.",
    )

    subparsers = parser.add_subparsers(
        dest="command",
        title="commands",
        description="Available sub-commands",
        required=True,
    )

    # ── analyze ───────────────────────────────────────────────────────
    analyze_parser = subparsers.add_parser(
        "analyze",
        help="Analyze current workspace and produce a JSON snapshot on stdout.",
        description=(
            "Walk the UV workspace, discover member packages, parse their "
            "pyproject.toml files, collect source/resource files, and emit "
            "a JSON workspace-tree snapshot on stdout."
        ),
    )
    analyze_parser.add_argument(
        "--workspace-root",
        metavar="DIR",
        help="Explicit workspace root directory (auto-detected when omitted).",
    )
    analyze_parser.add_argument(
        "--show-unrelated",
        action="store_true",
        default=False,
        help="Show files in the repo that are not covered by the analysis.",
    )

    # ── run ───────────────────────────────────────────────────────────
    run_parser = subparsers.add_parser(
        "run",
        help="Compare baseline and current snapshots to find impacted packages.",
        description=(
            "Given two workspace-tree JSON snapshots (baseline and current), "
            "compute which packages were modified, affected, and required by "
            "the Git changes on the current branch."
        ),
    )
    run_parser.add_argument(
        "--baseline",
        metavar="PATH",
        required=True,
        help="Baseline workspace analysis JSON file (e.g. from main branch).",
    )
    run_parser.add_argument(
        "--current",
        metavar="PATH",
        required=True,
        help="Current workspace analysis JSON file (e.g. from feature branch).",
    )
    run_parser.add_argument(
        "--base-ref",
        metavar="REF",
        help=(
            "Explicit Git base ref to diff against (overrides git.base_branch "
            "from configuration). Useful in CI where the merge-base is known."
        ),
    )
    run_parser.add_argument(
        "--head-ref",
        metavar="REF",
        help=(
            "Explicit Git head ref. When provided together with --base-ref, "
            "the diff is computed between the two refs instead of using the "
            "working tree."
        ),
    )
    run_parser.add_argument(
        "--format",
        choices=["json", "list", "flags", "summary"],
        default="json",
        dest="output_format",
        help=(
            "Output format.  'json' (default) emits the full Impact JSON; "
            "'list' prints affected package names one per line; 'flags' "
            "prints '-p name' pairs; 'summary' prints the summary table only."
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
# Sub-command handlers
# ---------------------------------------------------------------------------


def _cmd_analyze(args: argparse.Namespace, config: DeltaConfig) -> None:
    """Handle the ``analyze`` sub-command."""
    start = time.monotonic()
    _stderr("Analyzing workspace..")

    # Resolve workspace root
    workspace_root: Path | None = None
    if args.workspace_root:
        workspace_root = Path(args.workspace_root).resolve()

    try:
        tree = analyze_workspace(workspace_root=workspace_root, config=config)
    except WorkspaceError as exc:
        _fatal(str(exc))

    # Determine git root for relative-path normalization and unrelated file check
    git_root: Path | None = None
    try:
        actual_root = workspace_root or find_workspace_root()
        if is_inside_work_tree(actual_root):
            git_root = get_top_level(actual_root)
            _stderr(f"Detected Git root    : {git_root}")
            _stderr(f"Detected workspace   : {actual_root}")
            _stderr()

            # Normalize file-tree paths relative to git root
            tree.files.make_relative_paths(git_root)
    except (GitError, WorkspaceError):
        _stderr("Warning: not inside a git repository; skipping git-relative normalization.")
        _stderr()

    # Emit the JSON workspace tree to stdout
    json_output = tree.to_json(indent=2)
    print(json_output)

    # Show unrelated files diagnostic if requested
    if args.show_unrelated and git_root is not None:
        _stderr()
        filtered, trip_wire, unaccounted = compute_unrelated_files(
            git_root, tree, config
        )

        if config.file_exclude_patterns:
            _stderr(f"Excluded patterns    : {', '.join(config.file_exclude_patterns)}")
        if config.trip_wire_patterns:
            _stderr(f"Trip wire patterns   : {', '.join(config.trip_wire_patterns)}")

        if filtered:
            _stderr()
            _stderr("Excluded file(s): (filtered out by exclude patterns)")
            for f in filtered[:50]:
                _stderr(f"  {f}")
            if len(filtered) > 50:
                _stderr(f"  ... and {len(filtered) - 50} more")

        if trip_wire:
            _stderr()
            _stderr("Trip wire file(s): (changes to these trigger a full rebuild)")
            for f in trip_wire:
                _stderr(f"  {f}")

        if unaccounted:
            _stderr()
            _stderr("Needs triage: (unknown impact, not matched by any rule)")
            for f in unaccounted[:50]:
                _stderr(f"  {f}")
            if len(unaccounted) > 50:
                _stderr(f"  ... and {len(unaccounted) - 50} more")

    _stderr()
    _stderr(f"Analysis finished in {_elapsed(start)}")


def _cmd_run(args: argparse.Namespace, config: DeltaConfig) -> None:
    """Handle the ``run`` sub-command."""
    _stderr("Running delta..")
    _stderr()

    # Validate input files exist
    baseline_path = Path(args.baseline)
    current_path = Path(args.current)

    if not baseline_path.is_file():
        _fatal(f"Baseline file not found: {baseline_path}")
    if not current_path.is_file():
        _fatal(f"Current file not found: {current_path}")

    # Load workspace trees
    try:
        baseline_tree = WorkspaceTree.from_json_file(baseline_path)
    except (json.JSONDecodeError, KeyError, OSError) as exc:
        _fatal(f"Failed to load baseline workspace tree: {exc}")

    try:
        current_tree = WorkspaceTree.from_json_file(current_path)
    except (json.JSONDecodeError, KeyError, OSError) as exc:
        _fatal(f"Failed to load current workspace tree: {exc}")

    # Get the git diff
    try:
        git_root = get_top_level()
    except GitError as exc:
        _fatal(str(exc))

    _stderr("Looking up git changes..")
    _stderr()

    try:
        if args.base_ref and args.head_ref:
            # Explicit ref-to-ref diff
            from uv_delta.git import get_diff_between_refs
            git_diff = get_diff_between_refs(git_root, args.base_ref, args.head_ref)
        elif args.base_ref:
            # Override the config base branch
            override_config = DeltaConfig(
                file_exclude_patterns=config.file_exclude_patterns,
                trip_wire_patterns=config.trip_wire_patterns,
                parser=config.parser,
                git=config.git,
            )
            override_config.git.base_branch = args.base_ref
            git_diff = get_diff(git_root, override_config.git)
        else:
            git_diff = get_diff(git_root, config.git)
    except GitError as exc:
        _fatal(str(exc))

    if not git_diff.changed and not git_diff.deleted:
        _stderr("No files have been changed or deleted, quitting.")
        # Still output valid empty impact JSON
        from uv_delta.models import Impact
        empty_impact = Impact()
        print(json.dumps(empty_impact.to_dict(), indent=2))
        sys.exit(0)

    for changed in git_diff.changed:
        _stderr(f"Changed file: {changed}")
    for deleted in git_diff.deleted:
        _stderr(f"Deleted file: {deleted}")

    _stderr()
    _stderr(f"Using baseline analysis : {baseline_path}")
    _stderr(f"Using current analysis  : {current_path}")
    _stderr()

    # Compute impact
    impact = get_impacted_packages(baseline_tree, current_tree, git_diff, config)
    total_packages = len(current_tree.packages)

    # Output based on chosen format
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
    elif fmt == "summary":
        pass  # summary only goes to stderr (below)

    # Always print summary to stderr
    _stderr()
    _stderr(format_impact_summary(impact, total_packages))
    _stderr()


def _cmd_init(args: argparse.Namespace, _config: DeltaConfig) -> None:
    """Handle the ``init`` sub-command."""
    output_path = Path(args.output)

    if output_path.exists() and not args.force:
        _fatal(
            f"{output_path} already exists. Use --force to overwrite."
        )

    content = generate_default_config()
    output_path.write_text(content, encoding="utf-8")
    _stderr(f"Created {output_path}")
    _stderr()
    _stderr("Edit this file to customise uv-delta behaviour for your workspace.")


def _cmd_list_packages(args: argparse.Namespace, _config: DeltaConfig) -> None:
    """Handle the ``list-packages`` sub-command."""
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
    """Main entry point for the ``uv-delta`` CLI.

    Args:
        argv: Command-line arguments.  When ``None``, ``sys.argv[1:]`` is used.
            Passing an explicit list is useful for testing.
    """
    parser = _build_parser()
    args = parser.parse_args(argv)

    # Redirect stderr output when --quiet is requested
    if args.quiet:
        global _stderr

        def _stderr(message: str = "") -> None:  # noqa: F811 – intentional
            pass

    # Load configuration
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        _fatal(str(exc))

    # Dispatch to the appropriate sub-command handler
    command = args.command
    handlers = {
        "analyze": _cmd_analyze,
        "run": _cmd_run,
        "init": _cmd_init,
        "list-packages": _cmd_list_packages,
    }

    handler = handlers.get(command)
    if handler is None:
        parser.print_help()
        sys.exit(1)

    handler(args, config)


if __name__ == "__main__":
    main()
