"""Data models for uv-delta workspace analysis and impact detection."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class FileKind(str, Enum):
    """Classification of a node in the file tree."""

    WORKSPACE = "workspace"
    PACKAGE = "package"
    SOURCE = "source"
    RESOURCE = "resource"


@dataclass
class FileNode:
    """A node in the workspace file dependency tree.

    Represents either the workspace root, a package, or an individual source/resource file.
    Children represent files that belong to or are referenced by this node.
    """

    path: Path
    kind: FileKind
    name: str | None = None
    children: list[FileNode] = field(default_factory=list)

    def add_child(self, child: FileNode) -> None:
        """Add a child node to this file node."""
        self.children.append(child)

    def find_packages_containing_file(self, file_path: Path) -> list[str]:
        """Find which packages own a given file path.

        Searches the tree for package nodes whose children (or the package
        node itself) match the given file path. Returns a list of package
        names (derived from the package directory name or pyproject.toml parent).
        """
        results: list[str] = []
        self._find_packages_containing_file(file_path, results)
        return results

    def _find_packages_containing_file(
        self, file_path: Path, results: list[str]
    ) -> None:
        if self.kind == FileKind.PACKAGE:
            package_name = self.name if self.name else _package_name_from_node(self)
            if package_name and self._contains_file(file_path):
                results.append(package_name)
        else:
            for child in self.children:
                child._find_packages_containing_file(file_path, results)

    def _contains_file(self, file_path: Path) -> bool:
        """Check whether this node or any of its children match the file path."""
        normalized = Path(file_path)
        if _paths_match(self.path, normalized):
            return True
        for child in self.children:
            if child._contains_file(normalized):
                return True
        return False

    def distinct_paths(self) -> set[Path]:
        """Return all distinct file paths in this tree."""
        paths: set[Path] = set()
        self._collect_paths(paths)
        return paths

    def _collect_paths(self, paths: set[Path]) -> None:
        paths.add(self.path)
        for child in self.children:
            child._collect_paths(paths)

    def file_count(self) -> int:
        """Return the total number of file nodes in the tree."""
        count = 1
        for child in self.children:
            count += child.file_count()
        return count

    def make_relative_paths(self, base: Path) -> None:
        """Convert all paths in the tree to be relative to the given base directory."""
        try:
            self.path = self.path.relative_to(base)
        except ValueError:
            pass
        for child in self.children:
            child.make_relative_paths(base)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        result: dict[str, Any] = {
            "path": str(self.path),
            "kind": self.kind.value,
        }
        if self.name:
            result["name"] = self.name
        if self.children:
            result["children"] = [child.to_dict() for child in self.children]
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FileNode:
        """Deserialize from a dictionary."""
        node = cls(
            path=Path(data["path"]),
            kind=FileKind(data["kind"]),
            name=data.get("name"),
        )
        for child_data in data.get("children", []):
            node.add_child(cls.from_dict(child_data))
        return node


def _package_name_from_node(node: FileNode) -> str:
    """Extract a package name from a package FileNode.

    Uses the parent directory of the pyproject.toml as the package name,
    or falls back to the path stem.
    """
    p = node.path
    if p.name == "pyproject.toml":
        return p.parent.name
    return p.stem


def _paths_match(a: Path, b: Path) -> bool:
    """Check if two paths refer to the same location (normalized comparison)."""
    try:
        return Path(a) == Path(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


@dataclass
class PackageGraph:
    """Dependency graph of packages within a UV workspace.

    Maps each package name to the list of workspace package names it depends on.
    """

    packages: dict[str, list[str]] = field(default_factory=dict)

    def get_dependencies(self, package_name: str) -> list[str] | None:
        """Get direct workspace dependencies of a package."""
        return self.packages.get(package_name)

    def get_dependents(self, package_name: str) -> list[str] | None:
        """Get packages that directly depend on the given package."""
        if package_name not in self.packages:
            return None
        dependents: list[str] = []
        for name, deps in self.packages.items():
            if package_name in deps:
                dependents.append(name)
        return dependents

    def get_dependencies_transitive(self, package_name: str) -> list[str] | None:
        """Get all transitive dependencies of a package (BFS)."""
        if package_name not in self.packages:
            return None
        all_deps: set[str] = set()
        to_visit: list[str] = [package_name]
        visited: set[str] = set()
        while to_visit:
            current = to_visit.pop()
            if current in visited:
                continue
            visited.add(current)
            deps = self.get_dependencies(current)
            if deps:
                for dep in deps:
                    if dep not in all_deps:
                        all_deps.add(dep)
                        to_visit.append(dep)
        return list(all_deps)

    def get_dependents_transitive(self, package_name: str) -> list[str] | None:
        """Get all transitive dependents (reverse dependencies) of a package (BFS)."""
        if package_name not in self.packages:
            return None
        all_dependents: set[str] = set()
        to_visit: list[str] = [package_name]
        visited: set[str] = set()
        while to_visit:
            current = to_visit.pop()
            if current in visited:
                continue
            visited.add(current)
            dependents = self.get_dependents(current)
            if dependents:
                for dep in dependents:
                    if dep not in all_dependents:
                        all_dependents.add(dep)
                        to_visit.append(dep)
        return list(all_dependents)

    def get_all_package_names(self) -> list[str]:
        """Return all package names in the graph."""
        return list(self.packages.keys())

    def __len__(self) -> int:
        return len(self.packages)

    def to_dict(self) -> dict[str, list[str]]:
        """Serialize to a JSON-compatible dictionary."""
        return {name: list(deps) for name, deps in self.packages.items()}

    @classmethod
    def from_dict(cls, data: dict[str, list[str]]) -> PackageGraph:
        """Deserialize from a dictionary."""
        graph = cls()
        for name, deps in data.items():
            graph.packages[name] = list(deps)
        return graph


@dataclass
class Impact:
    """The result of a delta analysis: which packages are impacted by changes.

    Attributes:
        modified: Packages directly modified by Git changes.
        affected: Modified packages plus all their transitive dependents.
        required: Affected packages plus all their transitive dependencies
                  (the minimal set needed to build/test the affected packages).
    """

    modified: set[str] = field(default_factory=set)
    affected: set[str] = field(default_factory=set)
    required: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, list[str]]:
        """Serialize to a JSON-compatible dictionary with sorted lists."""
        return {
            "Modified": sorted(self.modified),
            "Affected": sorted(self.affected),
            "Required": sorted(self.required),
        }

    @classmethod
    def from_dict(cls, data: dict[str, list[str]]) -> Impact:
        """Deserialize from a dictionary."""
        return cls(
            modified=set(data.get("Modified", [])),
            affected=set(data.get("Affected", [])),
            required=set(data.get("Required", [])),
        )


@dataclass
class WorkspaceTree:
    """Complete snapshot of a workspace's file tree and package dependency graph.

    This is the output of the `analyze` phase and the input to the `run` phase.
    """

    files: FileNode
    packages: PackageGraph

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "files": self.files.to_dict(),
            "packages": self.packages.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkspaceTree:
        """Deserialize from a dictionary."""
        return cls(
            files=FileNode.from_dict(data["files"]),
            packages=PackageGraph.from_dict(data["packages"]),
        )

    def to_json(self, indent: int = 2) -> str:
        """Serialize to a pretty-printed JSON string."""
        return json.dumps(self.to_dict(), indent=indent)

    @classmethod
    def from_json(cls, json_str: str) -> WorkspaceTree:
        """Deserialize from a JSON string."""
        return cls.from_dict(json.loads(json_str))

    @classmethod
    def from_json_file(cls, path: Path) -> WorkspaceTree:
        """Load a WorkspaceTree from a JSON file."""
        with open(path) as f:
            return cls.from_dict(json.load(f))


@dataclass
class GitDiff:
    """Represents the set of files changed and deleted between two Git states."""

    changed: list[Path] = field(default_factory=list)
    deleted: list[Path] = field(default_factory=list)


@dataclass
class ParserConfig:
    """Configuration for how the analyzer discovers file dependencies.

    Attributes:
        imports: Whether to follow Python import statements to discover module dependencies.
        import_patterns: Glob patterns of files to scan for imports.
        assume: Whether to assume files matching certain patterns are dependencies.
        assume_patterns: Glob patterns for assumed dependencies.
        resource_patterns: Patterns for resource files that should be tracked
                          (e.g., "*.json", "*.yaml", "*.toml", "*.sql").
        exclude_patterns: Patterns for files/directories to skip during analysis.
    """

    imports: bool = True
    import_patterns: list[str] = field(
        default_factory=lambda: ["**/*.py"]
    )
    assume: bool = False
    assume_patterns: list[str] = field(default_factory=list)
    resource_patterns: list[str] = field(
        default_factory=lambda: [
            "*.json",
            "*.yaml",
            "*.yml",
            "*.toml",
            "*.cfg",
            "*.ini",
            "*.sql",
            "*.html",
            "*.jinja",
            "*.jinja2",
            "*.j2",
            "*.txt",
            "*.md",
            "*.rst",
            "*.csv",
            "*.xml",
            "*.proto",
            "*.graphql",
            "*.gql",
        ]
    )
    exclude_patterns: list[str] = field(
        default_factory=lambda: [
            "__pycache__",
            "*.pyc",
            "*.pyo",
            ".git",
            ".venv",
            "venv",
            "node_modules",
            ".tox",
            ".nox",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",
            "dist",
            "build",
            "*.egg-info",
        ]
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "imports": self.imports,
            "import_patterns": self.import_patterns,
            "assume": self.assume,
            "assume_patterns": self.assume_patterns,
            "resource_patterns": self.resource_patterns,
            "exclude_patterns": self.exclude_patterns,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ParserConfig:
        return cls(
            imports=data.get("imports", True),
            import_patterns=data.get("import_patterns", cls().import_patterns),
            assume=data.get("assume", False),
            assume_patterns=data.get("assume_patterns", []),
            resource_patterns=data.get(
                "resource_patterns", cls().resource_patterns
            ),
            exclude_patterns=data.get(
                "exclude_patterns", cls().exclude_patterns
            ),
        )


@dataclass
class GitConfig:
    """Configuration for git operations.

    Attributes:
        base_branch: The branch to compare against (e.g., "origin/main").
        diff_filter: Git diff filter string (default: "ACMRT" for
                     Added, Copied, Modified, Renamed, Type-changed).
    """

    base_branch: str = "origin/main"
    diff_filter: str = "ACMRT"

    def to_dict(self) -> dict[str, str]:
        return {
            "base_branch": self.base_branch,
            "diff_filter": self.diff_filter,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GitConfig:
        return cls(
            base_branch=data.get("base_branch", "origin/main"),
            diff_filter=data.get("diff_filter", "ACMRT"),
        )


@dataclass
class DeltaConfig:
    """Top-level configuration for uv-delta.

    Attributes:
        file_exclude_patterns: Glob patterns for files/directories to exclude from analysis.
        trip_wire_patterns: If any changed file matches a trip wire pattern,
                           ALL packages are considered impacted.
        parser: Parser/analyzer configuration.
        git: Git operation configuration.
    """

    file_exclude_patterns: list[str] = field(
        default_factory=lambda: [
            ".*",
            ".git/**",
            "__pycache__/**",
            "*.pyc",
            ".venv/**",
            "venv/**",
            "dist/**",
            "build/**",
            "*.egg-info/**",
        ]
    )
    trip_wire_patterns: list[str] = field(default_factory=list)
    parser: ParserConfig = field(default_factory=ParserConfig)
    git: GitConfig = field(default_factory=GitConfig)

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_exclude_patterns": self.file_exclude_patterns,
            "trip_wire_patterns": self.trip_wire_patterns,
            "parser": self.parser.to_dict(),
            "git": self.git.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeltaConfig:
        return cls(
            file_exclude_patterns=data.get(
                "file_exclude_patterns", cls().file_exclude_patterns
            ),
            trip_wire_patterns=data.get("trip_wire_patterns", []),
            parser=ParserConfig.from_dict(data.get("parser", {})),
            git=GitConfig.from_dict(data.get("git", {})),
        )
