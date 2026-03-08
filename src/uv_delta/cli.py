"""Command-line interface for uv-delta.

Provides sub-commands:

* ``compare`` – compare the current branch against a base branch to find
  impacted packages in a UV workspace.
* ``run`` – like ``uv run`` but only for packages impacted by Git changes.
  Runs a command once per affected package via ``uv run --package <pkg>``.
* ``init`` – generate a default ``delta.toml`` configuration file.
* ``list-packages`` – list all packages in the workspace.

All diagnostic / progress output is written to **stderr** so that stdout remains
clean for machine-consumable JSON.

Examples::

    # Find impacted packages (compares current branch against main)
    uv-delta compare --base main

    # Verbose output (changed files, timing)
    uv-delta -v compare --base main

    # Full diagnostics (workspace graph, file counts, etc.)
    uv-delta -vv compare --base main

    # Compare two explicit branches
    uv-delta compare --base main --head feature-branch

    # Run pytest only for affected packages
    uv-delta run --base main -- pytest

    # Run ruff check only for modified packages
    uv-delta run --base main --category modified -- ruff check

    # Continue running even if a package fails
    uv-delta run --base main --no-fail-fast -- pytest

    # Generate a default config
    uv-delta init
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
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
from uv_delta.models import DeltaConfig, FileKind, GitConfig, Impact, WorkspaceTree
from uv_delta.workspace import WorkspaceError, analyze_workspace

__all__ = ["main"]

_VERSION = "0.2.0"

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
# Shared: delta computation (used by both `compare` and `run`)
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


def _compute_impact(
    base_ref: str,
    head_ref: str | None,
    config: DeltaConfig,
) -> tuple[Impact, int, dict[str, Path]]:
    """Run the full delta analysis and return (impact, total_packages, pkg_dirs).

    This is the shared core used by both ``compare`` and ``run``.

    Returns:
        A tuple of:
        - The :class:`Impact` result.
        - The total number of packages in the workspace.
        - A mapping from package name to its absolute directory on disk.
    """
    try:
        git_root = get_top_level()
    except GitError as exc:
        _fatal(str(exc))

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
        _stderr("No files have been changed or deleted.", level=0)
        return Impact(), len(current_tree.packages), {}

    for f in git_diff.changed:
        _stderr(f"Changed file: {f}", level=1)
    for f in git_diff.deleted:
        _stderr(f"Deleted file: {f}", level=1)
    _stderr(level=1)

    # --- Compute impact ---
    impact = get_impacted_packages(baseline_tree, current_tree, git_diff, config)

    # Build package name → absolute directory mapping from the file tree.
    pkg_dirs: dict[str, Path] = {}
    for child in current_tree.files.children:
        if child.kind == FileKind.PACKAGE and child.name:
            pkg_path = child.path
            pkg_dir = pkg_path.parent if pkg_path.name == "pyproject.toml" else pkg_path
            pkg_dirs[child.name] = git_root / pkg_dir

    return impact, len(current_tree.packages), pkg_dirs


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
            "  uv-delta compare --base main\n"
            "  uv-delta compare --base main --head feature-branch\n"
            "  uv-delta run --base main -- pytest\n"
            "  uv-delta run --base main --category modified -- ruff check\n"
            "  uv-delta -v compare --base main\n"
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

    # ── compare ───────────────────────────────────────────────────────
    compare_parser = subparsers.add_parser(
        "compare",
        help="Find impacted packages by comparing branches.",
        description=(
            "Determine which packages are impacted by Git changes.\n\n"
            "  uv-delta compare --base main\n"
            "  uv-delta compare --base main --head feature"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    compare_parser.add_argument(
        "--base",
        metavar="BRANCH",
        required=True,
        help=(
            "Base branch to compare against (e.g. 'main', 'origin/main'). "
            "The current working tree is used as the head unless --head is "
            "also given."
        ),
    )
    compare_parser.add_argument(
        "--head",
        metavar="BRANCH",
        help=(
            "Head branch to analyze. When omitted the current working tree "
            "is used."
        ),
    )
    compare_parser.add_argument(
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
    compare_parser.add_argument(
        "--category",
        choices=["modified", "affected", "required"],
        default="affected",
        help=(
            "Which impact category to output when using --format list or "
            "--format flags. Default: 'affected'."
        ),
    )

    # ── run ───────────────────────────────────────────────────────────
    run_parser = subparsers.add_parser(
        "run",
        help="Run a command for each impacted package (like uv run, but scoped).",
        description=(
            "Run a command for each package impacted by Git changes.\n\n"
            "By default, wraps with ``uv run --package <pkg>``:\n"
            "  uv-delta run --base main -- pytest\n"
            "  uv-delta run --base main --category modified -- ruff check\n\n"
            "Use ``{package}`` as a placeholder for direct execution:\n"
            "  uv-delta run --base main -- uv build --package {package}\n"
            "  uv-delta run --base main -- uv publish --package {package}\n"
            "  uv-delta run --base main -- docker build -t {package} .\n\n"
            "Everything after ``--`` is the command template."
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
        "--category",
        choices=["modified", "affected", "required"],
        default="affected",
        help=(
            "Which impact category to use for selecting packages. "
            "Default: 'affected'."
        ),
    )
    run_parser.add_argument(
        "--no-fail-fast",
        action="store_true",
        default=False,
        help=(
            "Continue running for remaining packages even if a package "
            "fails. By default, execution stops on the first failure."
        ),
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help=(
            "Print the uv run commands that would be executed without "
            "actually running them."
        ),
    )
    run_parser.add_argument(
        "remainder",
        nargs=argparse.REMAINDER,
        help=(
            "Command to run (everything after --). Use {package} as a "
            "placeholder for direct execution, e.g. "
            "'-- uv build --package {package}'. Without {package}, "
            "the command is wrapped as 'uv run --package <pkg> <cmd>'."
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
# compare
# ---------------------------------------------------------------------------


def _cmd_compare(args: argparse.Namespace, config: DeltaConfig) -> None:
    """Handle the ``compare`` sub-command."""
    start = time.monotonic()

    _stderr("Running delta comparison..", level=1)
    _stderr(level=1)

    impact, total_packages, _pkg_dirs = _compute_impact(args.base, args.head, config)

    # Handle empty impact (no changes)
    if not impact.modified and not impact.affected and not impact.required:
        if args.output_format == "json":
            print(json.dumps(impact.to_dict(), indent=2))
        _stderr(level=0)
        _stderr(format_impact_summary(impact, total_packages), level=0)
        _stderr(level=0)
        _stderr(f"Finished in {_elapsed(start)}", level=1)
        return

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
# run
# ---------------------------------------------------------------------------


def _get_packages_for_category(impact: Impact, category: str) -> list[str]:
    """Extract sorted package names from the given impact category."""
    category_lower = category.lower().strip()
    if category_lower == "modified":
        return sorted(impact.modified)
    elif category_lower == "affected":
        return sorted(impact.affected)
    elif category_lower == "required":
        return sorted(impact.required)
    else:
        return sorted(impact.affected)


def _cmd_run(args: argparse.Namespace, config: DeltaConfig) -> None:
    """Handle the ``run`` sub-command.

    Computes the delta, then runs a command for each impacted package.

    Two modes:

    * **Wrapped** (default) – ``uv run --package <pkg> <command>``
    * **Placeholder** – if ``{package}`` appears anywhere in the command,
      it is substituted with each package name and the command is run
      directly (no ``uv run`` wrapper).
    """
    start = time.monotonic()

    # --- Parse the remainder (command after --) ---
    remainder: list[str] = args.remainder
    # argparse.REMAINDER captures the ``--`` separator as the first element
    if remainder and remainder[0] == "--":
        remainder = remainder[1:]

    if not remainder:
        _fatal(
            "No command specified. Provide a command after '--', e.g.:\n"
            "  uv-delta run --base main -- pytest\n"
            "  uv-delta run --base main -- ruff check\n"
            "  uv-delta run --base main -- uv build --package {package}"
        )

    # --- Determine execution mode ---
    # If {package} appears anywhere in the command args, substitute it per
    # package and run directly.  Otherwise wrap with `uv run --package`.
    placeholder = "{package}"
    has_placeholder = any(placeholder in arg for arg in remainder)

    if has_placeholder:
        _stderr("Using {package} placeholder mode (direct execution).", level=1)

    _stderr("Running delta analysis..", level=1)
    _stderr(level=1)

    impact, total_packages, pkg_dirs = _compute_impact(args.base, args.head, config)

    packages = _get_packages_for_category(impact, args.category)

    _stderr(level=0)
    _stderr(format_impact_summary(impact, total_packages), level=0)
    _stderr(level=0)

    if not packages:
        _stderr("No impacted packages — nothing to run.", level=0)
        _stderr(f"Finished in {_elapsed(start)}", level=1)
        return

    command_str = " ".join(remainder)
    _stderr(
        f"Running '{command_str}' for {len(packages)} {args.category} "
        f"package(s): {', '.join(packages)}",
        level=0,
    )
    _stderr(level=0)

    # --- Find uv binary (only needed in wrapped mode) ---
    uv_bin: str | None = None
    if not has_placeholder:
        uv_bin = shutil.which("uv")
        if uv_bin is None:
            _fatal("Could not find 'uv' on PATH. Install uv first.")

    # --- Run for each package ---
    fail_fast = not args.no_fail_fast
    failures: list[tuple[str, int]] = []
    successes: list[str] = []

    for i, pkg in enumerate(packages, 1):
        header = f"[{i}/{len(packages)}] {pkg}"
        separator = "─" * max(len(header) + 4, 40)

        _stderr(separator, level=0)
        _stderr(f"  {header}", level=0)
        _stderr(separator, level=0)

        pkg_dir = pkg_dirs.get(pkg)

        if has_placeholder:
            cmd = [arg.replace(placeholder, pkg) for arg in remainder]
        else:
            assert uv_bin is not None
            cmd = [uv_bin, "run", "--package", pkg, *remainder]

        if args.dry_run:
            cwd_note = f" (in {pkg_dir})" if pkg_dir else ""
            _stderr(f"  (dry-run) {' '.join(cmd)}{cwd_note}", level=0)
            _stderr(level=0)
            successes.append(pkg)
            continue

        if pkg_dir:
            _stderr(f"  cwd: {pkg_dir}", level=1)
        _stderr(f"  $ {' '.join(cmd)}", level=1)
        _stderr(level=0)

        result = subprocess.run(
            cmd,
            cwd=pkg_dir,
            env={**os.environ},
        )

        if result.returncode != 0:
            failures.append((pkg, result.returncode))
            _stderr(
                f"  ✗ {pkg} failed (exit {result.returncode})",
                level=0,
            )
            _stderr(level=0)
            if fail_fast:
                _stderr("Stopping (--no-fail-fast not set).", level=0)
                break
        else:
            successes.append(pkg)
            _stderr(f"  ✓ {pkg} passed", level=0)
            _stderr(level=0)

    # --- Summary ---
    _stderr(level=0)
    _stderr("─" * 40, level=0)
    _stderr("  Summary", level=0)
    _stderr("─" * 40, level=0)
    _stderr(
        f"  Passed: {len(successes)}/{len(packages)}",
        level=0,
    )
    if failures:
        _stderr(
            f"  Failed: {len(failures)}/{len(packages)}",
            level=0,
        )
        for pkg, code in failures:
            _stderr(f"    ✗ {pkg} (exit {code})", level=0)
    skipped = len(packages) - len(successes) - len(failures)
    if skipped > 0:
        _stderr(f"  Skipped: {skipped}/{len(packages)}", level=0)
    _stderr(level=0)
    _stderr(f"Finished in {_elapsed(start)}", level=1)

    if failures:
        sys.exit(1)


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
        "compare": _cmd_compare,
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
