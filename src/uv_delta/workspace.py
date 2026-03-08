"""UV workspace discovery, parsing, and file-tree construction.

This module is responsible for:

* Locating the UV workspace root (the ``pyproject.toml`` that contains a
  ``[tool.uv.workspace]`` section).
* Resolving workspace member packages from glob patterns declared in the
  ``members`` key.
* Parsing each member's ``pyproject.toml`` to extract package metadata and
  intra-workspace dependency edges.
* Building the :class:`~uv_delta.models.FileNode` tree and
  :class:`~uv_delta.models.PackageGraph` that together form a
  :class:`~uv_delta.models.WorkspaceTree`.
"""

from __future__ import annotations

import fnmatch
import sys
import tomllib
from pathlib import Path
from typing import Any

from uv_delta.models import (
    DeltaConfig,
    FileKind,
    FileNode,
    PackageGraph,
    ParserConfig,
    WorkspaceTree,
)

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class WorkspaceError(Exception):
    """Raised when workspace discovery or parsing fails."""


# ---------------------------------------------------------------------------
# pyproject.toml helpers
# ---------------------------------------------------------------------------


def _load_toml(path: Path) -> dict[str, Any]:
    """Read and parse a TOML file, returning the parsed dictionary.

    Raises ``WorkspaceError`` with a human-friendly message on failure.
    """
    if not path.is_file():
        raise WorkspaceError(f"File not found: {path}")
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise WorkspaceError(f"Failed to parse TOML in {path}: {exc}") from exc


def _get_nested(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """Safely traverse nested dictionaries.

    >>> _get_nested({"a": {"b": 1}}, "a", "b")
    1
    >>> _get_nested({"a": {"b": 1}}, "a", "c", default=42)
    42
    """
    current: Any = data
    for key in keys:
        if not isinstance(current, dict):
            return default
        current = current.get(key, default)
        if current is default:
            return default
    return current


# ---------------------------------------------------------------------------
# Workspace root discovery
# ---------------------------------------------------------------------------


def find_workspace_root(start: Path | None = None) -> Path:
    """Walk upward from *start* to locate the UV workspace root.

    The workspace root is the directory containing a ``pyproject.toml`` with
    a ``[tool.uv.workspace]`` table.  If *start* is ``None`` the current
    working directory is used.

    Returns:
        The resolved absolute path to the workspace root **directory**.

    Raises:
        WorkspaceError: If no workspace root can be found.
    """
    if start is None:
        start = Path.cwd()
    start = start.resolve()

    # If *start* is a file (e.g. a pyproject.toml path), use its parent.
    if start.is_file():
        start = start.parent

    current = start
    while True:
        candidate = current / "pyproject.toml"
        if candidate.is_file():
            try:
                data = _load_toml(candidate)
            except WorkspaceError:
                pass
            else:
                workspace_table = _get_nested(data, "tool", "uv", "workspace")
                if workspace_table is not None and isinstance(workspace_table, dict):
                    return current
        parent = current.parent
        if parent == current:
            break
        current = parent

    raise WorkspaceError(
        f"Could not find a UV workspace root (pyproject.toml with "
        f"[tool.uv.workspace]) starting from {start}"
    )


def is_workspace_root(directory: Path) -> bool:
    """Return ``True`` if *directory* contains a UV workspace ``pyproject.toml``."""
    candidate = directory / "pyproject.toml"
    if not candidate.is_file():
        return False
    try:
        data = _load_toml(candidate)
    except WorkspaceError:
        return False
    workspace_table = _get_nested(data, "tool", "uv", "workspace")
    return workspace_table is not None and isinstance(workspace_table, dict)


# ---------------------------------------------------------------------------
# Member resolution
# ---------------------------------------------------------------------------


def _resolve_members(
    workspace_root: Path,
    member_patterns: list[str],
    exclude_patterns: list[str] | None = None,
) -> list[Path]:
    """Expand workspace member glob patterns into concrete package directories.

    Each pattern in *member_patterns* is resolved relative to the workspace
    root.  A member is accepted if its directory contains a ``pyproject.toml``
    with a ``[project]`` table (i.e. it looks like a proper Python package).

    Patterns in *exclude_patterns* use ``fnmatch``-style matching against the
    member path relative to the workspace root; any match causes the member
    to be skipped.

    Returns:
        A sorted list of absolute ``Path`` objects pointing to member
        directories.
    """
    if exclude_patterns is None:
        exclude_patterns = []

    members: dict[Path, None] = {}  # ordered set

    for pattern in member_patterns:
        # UV member patterns behave like globs resolved relative to the root.
        # Examples: "packages/*", "libs/my-lib", "services/**"
        matched_dirs: list[Path] = []

        # Glob it
        for match in sorted(workspace_root.glob(pattern)):
            if match.is_dir():
                matched_dirs.append(match)
            elif match.is_file() and match.name == "pyproject.toml":
                matched_dirs.append(match.parent)

        for member_dir in matched_dirs:
            pyproject = member_dir / "pyproject.toml"
            if not pyproject.is_file():
                continue

            # Make sure it's actually a package (has [project] section)
            try:
                data = _load_toml(pyproject)
            except WorkspaceError:
                continue

            if "project" not in data:
                continue

            # Check excludes
            rel = member_dir.relative_to(workspace_root)
            rel_str = str(rel)
            if any(
                fnmatch.fnmatch(rel_str, exc) or fnmatch.fnmatch(rel.name, exc)
                for exc in exclude_patterns
            ):
                continue

            members[member_dir.resolve()] = None

    # The workspace root itself might also be a package.
    root_pyproject = workspace_root / "pyproject.toml"
    if root_pyproject.is_file():
        try:
            root_data = _load_toml(root_pyproject)
        except WorkspaceError:
            root_data = {}
        if "project" in root_data:
            root_resolved = workspace_root.resolve()
            # Only add if not already in the member set (e.g. matched by
            # a ``"."`` member pattern).
            if root_resolved not in members:
                members[root_resolved] = None

    return sorted(members)


# ---------------------------------------------------------------------------
# Package metadata extraction
# ---------------------------------------------------------------------------


def _extract_package_name(data: dict[str, Any]) -> str | None:
    """Return the ``[project].name`` from a parsed ``pyproject.toml``, or ``None``."""
    return _get_nested(data, "project", "name")


def _normalize_name(name: str) -> str:
    """Normalize a Python package name for comparison.

    PEP 503 mandates that names are compared case-insensitively with runs of
    hyphens, underscores, and periods collapsed to a single hyphen.
    """
    import re

    return re.sub(r"[-_.]+", "-", name).lower()


def _extract_dependency_names(data: dict[str, Any]) -> list[str]:
    """Extract all dependency names from a parsed ``pyproject.toml``.

    This gathers names from:
    * ``[project].dependencies``
    * ``[project].optional-dependencies``
    * ``[dependency-groups]``
    * ``[build-system].requires``

    Each dependency specifier is reduced to just its package name (stripping
    version constraints, extras, markers, etc.).
    """
    names: list[str] = []

    # [project].dependencies
    for dep in _get_nested(data, "project", "dependencies", default=[]):
        name = _dep_specifier_to_name(dep)
        if name:
            names.append(name)

    # [project].optional-dependencies
    opt_deps: dict[str, list[str]] = _get_nested(
        data, "project", "optional-dependencies", default={}
    )
    if isinstance(opt_deps, dict):
        for group_deps in opt_deps.values():
            if isinstance(group_deps, list):
                for dep in group_deps:
                    name = _dep_specifier_to_name(dep)
                    if name:
                        names.append(name)

    # [dependency-groups]
    dep_groups: dict[str, list[Any]] = data.get("dependency-groups", {})
    if isinstance(dep_groups, dict):
        for group_deps in dep_groups.values():
            if isinstance(group_deps, list):
                for dep in group_deps:
                    if isinstance(dep, str):
                        name = _dep_specifier_to_name(dep)
                        if name:
                            names.append(name)
                    # include-group entries are dicts, skip them.

    # [build-system].requires
    for dep in _get_nested(data, "build-system", "requires", default=[]):
        name = _dep_specifier_to_name(dep)
        if name:
            names.append(name)

    return names


def _dep_specifier_to_name(specifier: str) -> str | None:
    """Extract the bare package name from a PEP 508 dependency specifier.

    Examples::

        "requests>=2.28"       -> "requests"
        "my-lib[extra]>=1.0"   -> "my-lib"
        "numpy ; python_version >= '3.9'"  -> "numpy"
        ""                     -> None
    """
    specifier = specifier.strip()
    if not specifier:
        return None

    # The name is everything before the first version/extra/marker delimiter.
    # PEP 508 grammar: name ( extras ) versionspec? (';' marker)?
    name_chars: list[str] = []
    for ch in specifier:
        if ch in " \t><=!~;@[({":
            break
        name_chars.append(ch)

    name = "".join(name_chars).strip().rstrip(",")
    return name if name else None


def _extract_workspace_sources(data: dict[str, Any]) -> set[str]:
    """Return the set of dependency names declared as workspace sources.

    UV's ``[tool.uv.sources]`` maps dependency names to source descriptors.
    A workspace source looks like::

        [tool.uv.sources]
        my-lib = { workspace = true }

    Returns:
        A set of **normalized** dependency names that are workspace sources.
    """
    sources: dict[str, Any] = _get_nested(data, "tool", "uv", "sources", default={})
    if not isinstance(sources, dict):
        return set()

    workspace_sources: set[str] = set()
    for dep_name, source_spec in sources.items():
        if isinstance(source_spec, dict) and source_spec.get("workspace") is True:
            workspace_sources.add(_normalize_name(dep_name))

    return workspace_sources


# ---------------------------------------------------------------------------
# Package info aggregation
# ---------------------------------------------------------------------------


class PackageInfo:
    """Collected metadata for a single workspace member package."""

    __slots__ = (
        "name",
        "normalized_name",
        "directory",
        "pyproject_path",
        "pyproject_data",
        "all_dependency_names",
        "workspace_source_names",
    )

    def __init__(
        self,
        name: str,
        directory: Path,
        pyproject_path: Path,
        pyproject_data: dict[str, Any],
    ) -> None:
        self.name = name
        self.normalized_name = _normalize_name(name)
        self.directory = directory
        self.pyproject_path = pyproject_path
        self.pyproject_data = pyproject_data
        self.all_dependency_names = _extract_dependency_names(pyproject_data)
        self.workspace_source_names = _extract_workspace_sources(pyproject_data)

    def __repr__(self) -> str:
        return f"PackageInfo(name={self.name!r}, directory={self.directory})"


def _collect_package_infos(
    workspace_root: Path,
    member_dirs: list[Path],
) -> list[PackageInfo]:
    """Parse each member's ``pyproject.toml`` and return a list of ``PackageInfo``.

    Packages whose ``pyproject.toml`` lacks a ``[project].name`` are skipped
    with a warning on stderr.
    """
    infos: list[PackageInfo] = []

    for member_dir in member_dirs:
        pyproject_path = member_dir / "pyproject.toml"
        try:
            data = _load_toml(pyproject_path)
        except WorkspaceError as exc:
            _print_stderr(f"Warning: skipping {member_dir}: {exc}")
            continue

        name = _extract_package_name(data)
        if name is None:
            _print_stderr(
                f"Warning: skipping {member_dir} — "
                f"pyproject.toml has no [project].name"
            )
            continue

        infos.append(
            PackageInfo(
                name=name,
                directory=member_dir,
                pyproject_path=pyproject_path,
                pyproject_data=data,
            )
        )

    return infos


# ---------------------------------------------------------------------------
# Dependency graph construction
# ---------------------------------------------------------------------------


def _build_package_graph(packages: list[PackageInfo]) -> PackageGraph:
    """Build the intra-workspace dependency graph from ``PackageInfo`` objects.

    A dependency edge ``A -> B`` means package *A* depends on workspace
    member *B*.  We detect workspace dependencies in two ways:

    1. **Explicit workspace sources** – the dependency name appears in
       ``[tool.uv.sources]`` with ``workspace = true``.
    2. **Implicit name match** – the dependency name, after PEP 503
       normalization, matches the name of another workspace member.  This
       covers projects that do not use ``[tool.uv.sources]`` (e.g. using
       path dependencies declared elsewhere, or relying on UV's automatic
       workspace resolution).
    """
    graph = PackageGraph()

    # Build a lookup: normalized name -> canonical (as-declared) name
    name_lookup: dict[str, str] = {}
    for pkg in packages:
        name_lookup[pkg.normalized_name] = pkg.name

    # Initialize every package node (even those with no workspace deps)
    for pkg in packages:
        graph.packages[pkg.name] = []

    for pkg in packages:
        seen_deps: set[str] = set()

        for raw_dep_name in pkg.all_dependency_names:
            norm = _normalize_name(raw_dep_name)

            # Skip self-references
            if norm == pkg.normalized_name:
                continue

            # Check if this dependency is a workspace member
            canonical = name_lookup.get(norm)
            if canonical is None:
                continue

            # Accept if it's an explicit workspace source **or** if its
            # normalized name matches a member (implicit).
            if norm in pkg.workspace_source_names or canonical in name_lookup.values():
                if canonical not in seen_deps:
                    graph.packages[pkg.name].append(canonical)
                    seen_deps.add(canonical)

    return graph


# ---------------------------------------------------------------------------
# File-tree construction
# ---------------------------------------------------------------------------


def _should_exclude(
    rel_path: Path,
    exclude_patterns: list[str],
) -> bool:
    """Return ``True`` if *rel_path* matches any of the exclude patterns."""
    rel_str = str(rel_path)
    name = rel_path.name

    for pattern in exclude_patterns:
        if fnmatch.fnmatch(rel_str, pattern):
            return True
        if fnmatch.fnmatch(name, pattern):
            return True
        # Handle directory-prefix patterns like "__pycache__/**"
        if pattern.endswith("/**"):
            dir_prefix = pattern[:-3]
            if rel_str.startswith(dir_prefix + "/") or rel_str == dir_prefix:
                return True
            # Also match by directory component
            for part in rel_path.parts:
                if fnmatch.fnmatch(part, dir_prefix):
                    return True
        # Match if any path component matches the pattern directly (handles
        # patterns like "__pycache__", ".git", etc.)
        if "/" not in pattern and "*" not in pattern:
            for part in rel_path.parts:
                if part == pattern:
                    return True

    return False


def _collect_package_files(
    package_dir: Path,
    workspace_root: Path,
    parser_config: ParserConfig,
    other_member_dirs: list[Path] | None = None,
) -> list[FileNode]:
    """Recursively collect source and resource files belonging to a package.

    When *other_member_dirs* is provided, any file that resides under one of
    those directories is skipped.  This prevents the workspace-root package
    from claiming files that belong to an explicit member package.

    Returns a flat list of ``FileNode`` objects with paths relative to
    *workspace_root*.
    """
    nodes: list[FileNode] = []
    exclude = parser_config.exclude_patterns
    _other_dirs = [d.resolve() for d in (other_member_dirs or [])]

    source_globs = parser_config.import_patterns  # e.g. ["**/*.py"]
    resource_globs = parser_config.resource_patterns  # e.g. ["*.json", ...]

    # Walk the package directory for source files
    for source_pattern in source_globs:
        for match in sorted(package_dir.glob(source_pattern)):
            if not match.is_file():
                continue
            if _other_dirs and any(match.resolve().is_relative_to(d) for d in _other_dirs):
                continue
            try:
                rel = match.relative_to(workspace_root)
            except ValueError:
                rel = match
            if _should_exclude(rel, exclude):
                continue
            nodes.append(FileNode(path=rel, kind=FileKind.SOURCE))

    # Walk for resource files
    if parser_config.assume:
        all_resource_patterns = resource_globs + parser_config.assume_patterns
    else:
        all_resource_patterns = resource_globs

    seen_paths: set[Path] = {n.path for n in nodes}
    for resource_pattern in all_resource_patterns:
        glob_pattern = resource_pattern
        if not glob_pattern.startswith("**/"):
            glob_pattern = "**/" + glob_pattern
        for match in sorted(package_dir.glob(glob_pattern)):
            if not match.is_file():
                continue
            if _other_dirs and any(match.resolve().is_relative_to(d) for d in _other_dirs):
                continue
            try:
                rel = match.relative_to(workspace_root)
            except ValueError:
                rel = match
            if _should_exclude(rel, exclude):
                continue
            if rel in seen_paths:
                continue
            seen_paths.add(rel)
            nodes.append(FileNode(path=rel, kind=FileKind.RESOURCE))

    # Always include pyproject.toml itself
    pyproject_rel = package_dir.relative_to(workspace_root) / "pyproject.toml"
    if pyproject_rel not in seen_paths:
        nodes.append(FileNode(path=pyproject_rel, kind=FileKind.RESOURCE))

    return nodes


def _build_file_tree(
    workspace_root: Path,
    packages: list[PackageInfo],
    config: DeltaConfig,
) -> FileNode:
    """Build the complete workspace file tree.

    The tree has the following shape::

        workspace (root pyproject.toml)
        +-- package-a (pyproject.toml)
        |   +-- source files...
        |   +-- resource files...
        +-- package-b (pyproject.toml)
            +-- ...
    """
    root_pyproject_rel = Path("pyproject.toml")
    root_node = FileNode(path=root_pyproject_rel, kind=FileKind.WORKSPACE)

    # Pre-compute the set of member directories so that the root package
    # (whose directory == workspace_root) does not glob into members.
    all_member_dirs = [pkg.directory.resolve() for pkg in packages]

    for pkg in packages:
        try:
            pkg_rel = pkg.directory.relative_to(workspace_root)
        except ValueError:
            pkg_rel = Path(pkg.directory.name)

        pyproject_rel = pkg_rel / "pyproject.toml"
        package_node = FileNode(path=pyproject_rel, kind=FileKind.PACKAGE, name=pkg.name)

        # Only exclude member directories that are *children* of this package
        # directory.  This prevents the current package from claiming files
        # that belong to a nested member, while still allowing a nested
        # member to keep its own files (it won't exclude its parent).
        pkg_resolved = pkg.directory.resolve()
        other_dirs = [
            d for d in all_member_dirs
            if d != pkg_resolved and d.is_relative_to(pkg_resolved)
        ]
        file_nodes = _collect_package_files(
            pkg.directory, workspace_root, config.parser, other_dirs
        )
        for file_node in file_nodes:
            package_node.add_child(file_node)

        root_node.add_child(package_node)

    return root_node


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def discover_workspace(
    start: Path | None = None,
) -> tuple[Path, dict[str, Any], list[str], list[str]]:
    """Discover the UV workspace root and its member/exclude patterns.

    Returns:
        A tuple of ``(workspace_root, root_data, member_patterns,
        exclude_patterns)`` where *root_data* is the parsed root
        ``pyproject.toml``.

    Raises:
        WorkspaceError: If no workspace root is found.
    """
    workspace_root = find_workspace_root(start)
    root_data = _load_toml(workspace_root / "pyproject.toml")

    workspace_table = _get_nested(root_data, "tool", "uv", "workspace", default={})
    member_patterns: list[str] = workspace_table.get("members", [])
    exclude_patterns: list[str] = workspace_table.get("exclude", [])

    return workspace_root, root_data, member_patterns, exclude_patterns


def analyze_workspace(
    workspace_root: Path | None = None,
    config: DeltaConfig | None = None,
    quiet: bool = False,
) -> WorkspaceTree:
    """Perform a full workspace analysis and return a ``WorkspaceTree``.

    This is the main entry point for the *analyze* phase of uv-delta.  It:

    1. Discovers (or uses the provided) workspace root.
    2. Resolves member packages from glob patterns.
    3. Parses each member's ``pyproject.toml``.
    4. Builds the intra-workspace dependency graph.
    5. Collects source and resource files into a file tree.

    Args:
        workspace_root: Explicit workspace root directory.  When ``None``,
            the root is discovered by walking upward from the cwd.
        config: Delta configuration.  Defaults are used when ``None``.
        quiet: Suppress diagnostic output on stderr.

    Returns:
        A ``WorkspaceTree`` containing the file tree and package graph.

    Raises:
        WorkspaceError: On any discovery or parsing failure.
    """
    def log(msg: str) -> None:
        if not quiet:
            _print_stderr(msg)

    if config is None:
        config = DeltaConfig()

    # --- Discover workspace root ---
    if workspace_root is None:
        workspace_root = find_workspace_root()
    else:
        workspace_root = workspace_root.resolve()
        if not is_workspace_root(workspace_root):
            raise WorkspaceError(
                f"{workspace_root} does not appear to be a UV workspace root "
                f"(missing [tool.uv.workspace] in pyproject.toml)"
            )

    root_data = _load_toml(workspace_root / "pyproject.toml")
    workspace_table = _get_nested(root_data, "tool", "uv", "workspace", default={})

    member_patterns: list[str] = workspace_table.get("members", [])
    exclude_patterns: list[str] = workspace_table.get("exclude", [])

    log(f"Workspace root       : {workspace_root}")
    log(f"Member patterns      : {member_patterns}")
    if exclude_patterns:
        log(f"Exclude patterns     : {exclude_patterns}")

    # --- Resolve member directories ---
    member_dirs = _resolve_members(workspace_root, member_patterns, exclude_patterns)

    if not member_dirs:
        log(
            "Warning: no workspace members found. "
            "Check [tool.uv.workspace].members patterns."
        )

    log(f"Resolved {len(member_dirs)} member package(s):")
    for d in member_dirs:
        try:
            rel = d.relative_to(workspace_root)
        except ValueError:
            rel = d
        log(f"  - {rel}")
    log("")

    # --- Collect package info ---
    packages = _collect_package_infos(workspace_root, member_dirs)

    # --- Build dependency graph ---
    graph = _build_package_graph(packages)

    log(f"Package dependency graph ({len(graph)} packages):")
    for pkg_name, deps in sorted(graph.packages.items()):
        if deps:
            log(f"  {pkg_name} -> {', '.join(sorted(deps))}")
        else:
            log(f"  {pkg_name} (no workspace deps)")
    log("")

    # --- Build file tree ---
    file_tree = _build_file_tree(workspace_root, packages, config)

    log(f"Collected {file_tree.file_count()} file node(s) in the workspace tree.")
    log("")

    return WorkspaceTree(files=file_tree, packages=graph)


def get_workspace_package_names(
    workspace_root: Path | None = None,
) -> list[str]:
    """Return the list of package names in the workspace (convenience helper).

    Useful for quick queries without doing a full analysis.
    """
    if workspace_root is None:
        workspace_root = find_workspace_root()
    else:
        workspace_root = workspace_root.resolve()

    root_data = _load_toml(workspace_root / "pyproject.toml")
    workspace_table = _get_nested(root_data, "tool", "uv", "workspace", default={})

    member_patterns: list[str] = workspace_table.get("members", [])
    exclude_patterns: list[str] = workspace_table.get("exclude", [])

    member_dirs = _resolve_members(workspace_root, member_patterns, exclude_patterns)
    packages = _collect_package_infos(workspace_root, member_dirs)

    return [pkg.name for pkg in packages]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _print_stderr(message: str) -> None:
    """Print a diagnostic message to stderr."""
    print(message, file=sys.stderr)
