"""Impact analysis for uv-delta: compute Modified, Affected, and Required packages.

This module contains the core delta logic that determines which packages in a
UV workspace are impacted by a set of Git changes.  It mirrors the three-tier
classification used by cargo-delta:

* **Modified** – packages whose own files were directly changed, added, or
  deleted in the Git diff.
* **Affected** – modified packages *plus* every package that transitively
  depends on a modified package (i.e. the "blast radius").
* **Required** – affected packages *plus* all of their transitive
  dependencies (i.e. the minimal closure needed to build/test the affected
  set).

Typical usage from the CLI::

    baseline_tree = WorkspaceTree.from_json_file(baseline_path)
    current_tree  = WorkspaceTree.from_json_file(current_path)
    git_diff      = get_diff(git_root, config.git)
    impact        = get_impacted_packages(baseline_tree, current_tree, git_diff, config)
"""

from __future__ import annotations

import fnmatch
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from uv_delta.models import (
    DeltaConfig,
    GitDiff,
    Impact,
    WorkspaceTree,
)

if TYPE_CHECKING:
    pass


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_impacted_packages(
    baseline_tree: WorkspaceTree,
    current_tree: WorkspaceTree,
    git_diff: GitDiff,
    config: DeltaConfig | None = None,
) -> Impact:
    """Determine which workspace packages are impacted by a set of Git changes.

    The algorithm proceeds in four stages:

    1. **Trip-wire check** – if any changed or deleted file matches a
       trip-wire pattern the entire workspace is flagged as impacted and we
       return immediately.
    2. **Modified detection** – each changed file is mapped to the package(s)
       that own it via the file tree.  Deleted files are looked up in the
       *baseline* tree, changed/added files in the *current* tree.  Files
       that appear only in the current tree (new files) are also attributed.
    3. **Affected propagation** – for every modified package we walk the
       reverse-dependency graph (dependents) transitively and add them to
       the affected set.
    4. **Required closure** – for every affected package we walk the forward
       dependency graph transitively and add them to the required set.

    Args:
        baseline_tree: Workspace snapshot from the base branch (output of
            ``analyze`` on the baseline).
        current_tree: Workspace snapshot from the feature branch (output of
            ``analyze`` on the current branch).
        git_diff: The set of changed and deleted file paths as reported by
            Git (relative to the repository root).
        config: Delta configuration.  When ``None``, built-in defaults are
            used (no trip wires, no file exclusions beyond the defaults).

    Returns:
        An :class:`~uv_delta.models.Impact` instance with the three package
        sets.
    """
    if config is None:
        config = DeltaConfig()

    # ------------------------------------------------------------------
    # Stage 1: Trip-wire check
    # ------------------------------------------------------------------
    trip_wire_result = _check_trip_wires(current_tree, git_diff, config)
    if trip_wire_result is not None:
        return trip_wire_result

    # ------------------------------------------------------------------
    # Stage 2: Identify directly modified packages
    # ------------------------------------------------------------------
    modified: set[str] = set()

    # 2a. Deleted files – look up ownership in the *baseline* tree because
    #     the file no longer exists on the current branch.
    for deleted_file in git_diff.deleted:
        if _is_excluded(deleted_file, config.file_exclude_patterns):
            continue
        owners = baseline_tree.files.find_packages_containing_file(deleted_file)
        modified.update(owners)

    # 2b. Changed (modified / added / copied) files – look up in the
    #     *current* tree.
    for changed_file in git_diff.changed:
        if _is_excluded(changed_file, config.file_exclude_patterns):
            continue
        owners = current_tree.files.find_packages_containing_file(changed_file)
        modified.update(owners)

    # 2c. Handle changes to pyproject.toml files that belong to a package.
    #     A change to a package's pyproject.toml always marks it as modified,
    #     even if the file tree didn't explicitly list it (e.g. if only
    #     metadata changed).
    _check_pyproject_changes(modified, git_diff, current_tree)

    # ------------------------------------------------------------------
    # Stage 3: Propagate to affected (modified + transitive dependents)
    # ------------------------------------------------------------------
    affected: set[str] = set(modified)

    for pkg_name in modified:
        dependents = current_tree.packages.get_dependents_transitive(pkg_name)
        if dependents:
            affected.update(dependents)

    # ------------------------------------------------------------------
    # Stage 4: Compute required (affected + transitive dependencies)
    # ------------------------------------------------------------------
    required: set[str] = set(affected)

    for pkg_name in affected:
        dependencies = current_tree.packages.get_dependencies_transitive(pkg_name)
        if dependencies:
            required.update(dependencies)

    return Impact(
        modified=modified,
        affected=affected,
        required=required,
    )


def get_impacted_packages_from_files(
    baseline_path: Path,
    current_path: Path,
    git_diff: GitDiff,
    config: DeltaConfig | None = None,
) -> Impact:
    """Convenience wrapper that loads workspace trees from JSON files.

    Args:
        baseline_path: Path to the baseline workspace analysis JSON file.
        current_path: Path to the current workspace analysis JSON file.
        git_diff: The set of changed and deleted file paths.
        config: Delta configuration (uses defaults when ``None``).

    Returns:
        An :class:`~uv_delta.models.Impact` instance.

    Raises:
        FileNotFoundError: If either JSON file does not exist.
        json.JSONDecodeError: If either file contains invalid JSON.
        KeyError: If the JSON structure is not a valid workspace tree.
    """
    baseline_tree = WorkspaceTree.from_json_file(baseline_path)
    current_tree = WorkspaceTree.from_json_file(current_path)
    return get_impacted_packages(baseline_tree, current_tree, git_diff, config)


def format_impact_summary(
    impact: Impact,
    total_packages: int,
) -> str:
    """Format a human-readable summary of the impact analysis.

    Produces output similar to::

        Modified      2 (Packages directly modified by Git changes.)
        Affected      3 (Modified packages plus all their dependents, direct and indirect.)
        Required      4 (Affected packages plus all their dependencies, direct and indirect.)
        Total        15 (Total packages in this workspace.)

    Args:
        impact: The computed impact result.
        total_packages: Total number of packages in the workspace.

    Returns:
        A multi-line string suitable for printing to stderr.
    """
    modified_n = len(impact.modified)
    affected_n = len(impact.affected)
    required_n = len(impact.required)

    lines = [
        f"Modified    {modified_n:>3} (Packages directly modified by Git changes.)",
        f"Affected    {affected_n:>3} (Modified packages plus all their dependents, direct and indirect.)",
        f"Required    {required_n:>3} (Affected packages plus all their dependencies, direct and indirect.)",
        f"Total       {total_packages:>3} (Total packages in this workspace.)",
    ]
    return "\n".join(lines)


def format_package_list(
    impact: Impact,
    category: str = "affected",
    separator: str = "\n",
) -> str:
    """Return a flat list of package names for a given impact category.

    This is useful for scripting / piping into other tools::

        uv-delta run ... --format list --category affected | xargs -I{} uv run -p {} pytest

    Args:
        impact: The computed impact result.
        category: One of ``"modified"``, ``"affected"``, or ``"required"``.
        separator: String to join names with.  Defaults to newline.

    Returns:
        A string of sorted package names joined by *separator*.

    Raises:
        ValueError: If *category* is not one of the recognised values.
    """
    category_lower = category.lower().strip()
    if category_lower == "modified":
        names = sorted(impact.modified)
    elif category_lower == "affected":
        names = sorted(impact.affected)
    elif category_lower == "required":
        names = sorted(impact.required)
    else:
        raise ValueError(
            f"Unknown impact category {category!r}. "
            f"Choose from 'modified', 'affected', 'required'."
        )
    return separator.join(names)


def format_package_flags(
    impact: Impact,
    category: str = "affected",
    flag: str = "-p",
) -> str:
    """Format impacted packages as command-line flags.

    Produces output like ``-p pkg-a -p pkg-b`` that can be spliced directly
    into a build or test command.  This mirrors how cargo-delta output is
    commonly consumed::

        cargo test -p impacted-crate-a -p impacted-crate-b

    In the UV/Python world this might be used like::

        uv run $(uv-delta run ... --format flags) pytest

    Args:
        impact: The computed impact result.
        category: One of ``"modified"``, ``"affected"``, or ``"required"``.
        flag: The flag prefix to use.  Defaults to ``"-p"``.

    Returns:
        A string of space-separated flag-name pairs, or an empty string if
        the category is empty.
    """
    names = format_package_list(impact, category, separator="\x00").split("\x00")
    if not names or names == [""]:
        return ""
    return " ".join(f"{flag} {name}" for name in names)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _check_trip_wires(
    current_tree: WorkspaceTree,
    git_diff: GitDiff,
    config: DeltaConfig,
) -> Impact | None:
    """Check whether any changed/deleted file matches a trip-wire pattern.

    If a trip wire is activated, **all** packages in the workspace are marked
    as modified, affected, and required.

    Returns:
        An :class:`Impact` covering the entire workspace if a trip wire
        fires, or ``None`` if no trip wire was matched.
    """
    if not config.trip_wire_patterns:
        return None

    tripped_files: list[str] = []

    all_changed = list(git_diff.changed) + list(git_diff.deleted)
    for file_path in all_changed:
        file_str = str(file_path)
        for pattern in config.trip_wire_patterns:
            if fnmatch.fnmatch(file_str, pattern) or fnmatch.fnmatch(
                file_path.name, pattern
            ):
                tripped_files.append(file_str)
                break

    if not tripped_files:
        _print_stderr(
            "Trip wire is enabled, but no matching files were found, good."
        )
        _print_stderr("")
        return None

    _print_stderr(
        "WARNING: Trip wire activated due to changes in the following file(s):"
    )
    for f in tripped_files:
        _print_stderr(f"  - {f}")
    _print_stderr("")

    all_packages = set(current_tree.packages.get_all_package_names())
    return Impact(
        modified=set(all_packages),
        affected=set(all_packages),
        required=set(all_packages),
    )


def _check_pyproject_changes(
    modified: set[str],
    git_diff: GitDiff,
    current_tree: WorkspaceTree,
) -> None:
    """Detect changes to pyproject.toml files and mark their packages.

    When a package's ``pyproject.toml`` is changed (e.g. dependency version
    bumps, metadata edits, build-system changes), the package should be
    considered modified even if none of its source files were touched.

    This function mutates *modified* in place.
    """
    all_pyprojects = [
        p for p in (git_diff.changed + git_diff.deleted) if p.name == "pyproject.toml"
    ]

    if not all_pyprojects:
        return

    # Build a quick lookup from pyproject.toml relative path -> package name
    # by inspecting the current tree's package nodes.
    pyproject_to_package: dict[str, str] = {}
    for child in current_tree.files.children:
        # child.kind == FileKind.PACKAGE, child.path is like "packages/my-pkg/pyproject.toml"
        path_str = str(child.path)
        if path_str.endswith("pyproject.toml"):
            # Derive the package name from the tree structure.
            # The package name comes from the graph, so we try to match by
            # directory prefix.
            pkg_dir = str(Path(child.path).parent)
            for pkg_name in current_tree.packages.get_all_package_names():
                # Normalize for comparison: the package directory in the tree
                # may match the package name (after normalization) or we can
                # look at the actual path.
                if _dir_matches_package(pkg_dir, pkg_name, current_tree):
                    pyproject_to_package[path_str] = pkg_name
                    break

    for pyproject_path in all_pyprojects:
        path_str = str(pyproject_path)
        if path_str in pyproject_to_package:
            modified.add(pyproject_to_package[path_str])


def _dir_matches_package(
    dir_path: str,
    pkg_name: str,
    tree: WorkspaceTree,
) -> bool:
    """Heuristic: check if a directory path corresponds to a package.

    We check whether the package node in the file tree has a path whose
    parent matches the given directory path.
    """
    for child in tree.files.children:
        child_dir = str(Path(child.path).parent)
        if child_dir == dir_path:
            # This child node's directory matches.  Now see if this child
            # is associated with the given package name by checking if any
            # of its source files appear in the package's file set.
            # A simple heuristic: the package name (normalized) appears
            # somewhere in the directory path, or we can check the graph.
            #
            # The most reliable way: check if the package graph has this
            # name and the child node "owns" source files that the file tree
            # maps to this package.
            owners = tree.files.find_packages_containing_file(child.path)
            if pkg_name in owners:
                return True

            # Fallback: check by normalized name appearing in path
            import re

            normalized = re.sub(r"[-_.]+", "-", pkg_name).lower()
            dir_normalized = re.sub(r"[-_.]+", "-", dir_path).lower()
            if normalized in dir_normalized or dir_normalized.endswith(normalized):
                return True

    return False


def _is_excluded(file_path: Path, exclude_patterns: list[str]) -> bool:
    """Return ``True`` if *file_path* should be excluded from analysis.

    Matches the file's string representation and its individual name against
    each pattern using ``fnmatch``.
    """
    file_str = str(file_path)
    name = file_path.name

    for pattern in exclude_patterns:
        if fnmatch.fnmatch(file_str, pattern):
            return True
        if fnmatch.fnmatch(name, pattern):
            return True
        # Handle "prefix/**" patterns
        if pattern.endswith("/**"):
            prefix = pattern[:-3]
            if file_str.startswith(prefix + "/") or file_str == prefix:
                return True
            # Also match any path component
            for part in file_path.parts:
                if fnmatch.fnmatch(part, prefix):
                    return True
        # Match bare directory names against path components
        if "/" not in pattern and "*" not in pattern:
            for part in file_path.parts:
                if part == pattern:
                    return True

    return False


def compute_unrelated_files(
    git_root: Path,
    workspace_tree: WorkspaceTree,
    config: DeltaConfig,
) -> tuple[list[Path], list[Path], list[Path]]:
    """Classify files in the repository that are NOT in the workspace tree.

    Walks the git repository (respecting exclude patterns) and partitions
    files that are not accounted for in the workspace file tree into:

    * **filtered** – matched by a file-exclude pattern.
    * **trip_wire** – matched by a trip-wire pattern.
    * **unaccounted** – not matched by any rule; these may indicate gaps
      in the analysis configuration.

    This is a diagnostic aid shown during the ``analyze`` phase.

    Args:
        git_root: Root of the git repository.
        workspace_tree: The analyzed workspace tree.
        config: Delta configuration.

    Returns:
        A tuple of ``(filtered, trip_wire, unaccounted)`` path lists.
    """
    known_paths = workspace_tree.files.distinct_paths()
    known_strs = {str(p) for p in known_paths}

    filtered: list[Path] = []
    trip_wire: list[Path] = []
    unaccounted: list[Path] = []

    for path in sorted(git_root.rglob("*")):
        if not path.is_file():
            continue

        try:
            rel = path.relative_to(git_root)
        except ValueError:
            continue

        rel_str = str(rel)

        # Skip if already known
        if rel_str in known_strs:
            continue

        # Check exclude patterns
        if _is_excluded(rel, config.file_exclude_patterns):
            filtered.append(rel)
            continue

        # Also skip files inside parser exclude directories
        if _is_excluded(rel, config.parser.exclude_patterns):
            filtered.append(rel)
            continue

        # Check trip wire patterns
        is_trip = False
        for tw_pattern in config.trip_wire_patterns:
            if fnmatch.fnmatch(rel_str, tw_pattern) or fnmatch.fnmatch(
                rel.name, tw_pattern
            ):
                trip_wire.append(rel)
                is_trip = True
                break
        if is_trip:
            continue

        unaccounted.append(rel)

    return filtered, trip_wire, unaccounted


# ---------------------------------------------------------------------------
# Stderr helper
# ---------------------------------------------------------------------------


def _print_stderr(message: str) -> None:
    """Print a diagnostic message to stderr."""
    print(message, file=sys.stderr)
