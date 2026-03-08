"""Configuration loading for uv-delta.

Loads and validates ``delta.toml`` configuration files, merging user-provided
values with built-in defaults.  The configuration file is optional — when
absent, all defaults from :class:`~uv_delta.models.DeltaConfig` are used.

Configuration file format
-------------------------

.. code-block:: toml

    # Patterns for files/folders to exclude from analysis.
    file_exclude_patterns = [".*", ".git/**", "__pycache__/**", "*.pyc"]

    # Trip wire patterns — if ANY changed file matches one of these,
    # every package in the workspace is considered impacted.
    trip_wire_patterns = ["uv.lock", "pyproject.toml"]

    [parser]
    imports = true
    import_patterns = ["**/*.py"]
    assume = false
    assume_patterns = []
    resource_patterns = ["*.json", "*.yaml", "*.yml", "*.toml"]
    exclude_patterns = ["__pycache__", "*.pyc", ".venv/**"]

    # Per-package parser overrides
    [parser.my-package]
    assume = true
    assume_patterns = ["*.proto", "*.sql"]

    [git]
    base_branch = "origin/main"
    diff_filter = "ACMRT"
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from typing import Any

from uv_delta.models import DeltaConfig, GitConfig, ParserConfig

# The default configuration file name that uv-delta looks for.
DEFAULT_CONFIG_FILENAME = "delta.toml"


class ConfigError(Exception):
    """Raised when configuration loading or validation fails."""


def load_config(config_path: Path | str | None = None) -> DeltaConfig:
    """Load a :class:`DeltaConfig` from a TOML file, falling back to defaults.

    Resolution order:

    1. If *config_path* is explicitly provided, load that file.  Raise
       :class:`ConfigError` if it does not exist or cannot be parsed.
    2. If *config_path* is ``None``, look for ``delta.toml`` in the current
       working directory.  If it exists, load it; otherwise return the
       built-in defaults silently.

    Args:
        config_path: Explicit path to a configuration file, or ``None`` to
            use auto-discovery.

    Returns:
        A fully-populated :class:`DeltaConfig` instance.

    Raises:
        ConfigError: If an explicitly-requested config file is missing or
            contains invalid TOML / unexpected values.
    """
    if config_path is not None:
        path = Path(config_path)
        if not path.is_file():
            raise ConfigError(
                f"Configuration file not found: {path}\n"
                f"Provide a valid path with -c/--config or remove the flag "
                f"to use defaults."
            )
        return _load_from_file(path)

    # Auto-discover delta.toml in the current directory.
    candidate = Path.cwd() / DEFAULT_CONFIG_FILENAME
    if candidate.is_file():
        _print_stderr(f"Auto-detected config : {candidate}")
        return _load_from_file(candidate)

    # No config file found — use built-in defaults.
    return DeltaConfig()


def load_config_from_workspace(
    workspace_root: Path,
    config_path: Path | str | None = None,
) -> DeltaConfig:
    """Load configuration, searching the workspace root when auto-discovering.

    This is like :func:`load_config` but also checks the *workspace_root*
    directory for a ``delta.toml`` when no explicit path is given.

    Args:
        workspace_root: The UV workspace root directory.
        config_path: Explicit config path, or ``None`` for auto-discovery.

    Returns:
        A :class:`DeltaConfig`.
    """
    if config_path is not None:
        return load_config(config_path)

    # Check cwd first, then workspace root.
    for search_dir in (Path.cwd(), workspace_root):
        candidate = search_dir / DEFAULT_CONFIG_FILENAME
        if candidate.is_file():
            _print_stderr(f"Auto-detected config : {candidate}")
            return _load_from_file(candidate)

    return DeltaConfig()


def generate_default_config() -> str:
    """Return the default configuration as a TOML-formatted string.

    Useful for ``uv-delta init`` or ``uv-delta config --default`` style
    commands that bootstrap a configuration file for the user.
    """
    return _DEFAULT_CONFIG_TOML


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _load_from_file(path: Path) -> DeltaConfig:
    """Parse a TOML file and return a merged :class:`DeltaConfig`."""
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            f"Failed to parse configuration file {path}: {exc}"
        ) from exc
    except OSError as exc:
        raise ConfigError(
            f"Could not read configuration file {path}: {exc}"
        ) from exc

    try:
        return _merge_config(raw)
    except (TypeError, ValueError, KeyError) as exc:
        raise ConfigError(
            f"Invalid configuration in {path}: {exc}"
        ) from exc


def _merge_config(raw: dict[str, Any]) -> DeltaConfig:
    """Merge raw TOML data with built-in defaults to produce a :class:`DeltaConfig`.

    Unknown top-level keys are silently ignored so that forward-compatible
    config files don't break older versions of the tool.
    """
    defaults = DeltaConfig()

    # --- Top-level lists ---
    file_exclude_patterns = _get_string_list(
        raw, "file_exclude_patterns", defaults.file_exclude_patterns
    )
    trip_wire_patterns = _get_string_list(
        raw, "trip_wire_patterns", defaults.trip_wire_patterns
    )

    # --- [parser] section ---
    parser_raw = raw.get("parser", {})
    if not isinstance(parser_raw, dict):
        raise ConfigError(
            "[parser] must be a TOML table, "
            f"got {type(parser_raw).__name__}"
        )
    parser_config = _merge_parser_config(parser_raw, defaults.parser)

    # --- [git] section ---
    git_raw = raw.get("git", {})
    if not isinstance(git_raw, dict):
        raise ConfigError(
            "[git] must be a TOML table, "
            f"got {type(git_raw).__name__}"
        )
    git_config = _merge_git_config(git_raw, defaults.git)

    return DeltaConfig(
        file_exclude_patterns=file_exclude_patterns,
        trip_wire_patterns=trip_wire_patterns,
        parser=parser_config,
        git=git_config,
    )


def _merge_parser_config(
    raw: dict[str, Any],
    defaults: ParserConfig,
) -> ParserConfig:
    """Merge the ``[parser]`` table with defaults.

    Per-package overrides (sub-tables like ``[parser.my-package]``) are
    currently stored in the raw dictionary but not yet applied — they are
    reserved for future use when the analyzer supports per-package
    configuration.
    """
    # Filter out sub-tables (per-package overrides) from scalar keys.
    scalar_keys: dict[str, Any] = {}
    _package_overrides: dict[str, dict[str, Any]] = {}

    for key, value in raw.items():
        if isinstance(value, dict):
            _package_overrides[key] = value
        else:
            scalar_keys[key] = value

    imports = _get_bool(scalar_keys, "imports", defaults.imports)
    import_patterns = _get_string_list(
        scalar_keys, "import_patterns", defaults.import_patterns
    )
    assume = _get_bool(scalar_keys, "assume", defaults.assume)
    assume_patterns = _get_string_list(
        scalar_keys, "assume_patterns", defaults.assume_patterns
    )
    resource_patterns = _get_string_list(
        scalar_keys, "resource_patterns", defaults.resource_patterns
    )
    exclude_patterns = _get_string_list(
        scalar_keys, "exclude_patterns", defaults.exclude_patterns
    )

    return ParserConfig(
        imports=imports,
        import_patterns=import_patterns,
        assume=assume,
        assume_patterns=assume_patterns,
        resource_patterns=resource_patterns,
        exclude_patterns=exclude_patterns,
    )


def _merge_git_config(
    raw: dict[str, Any],
    defaults: GitConfig,
) -> GitConfig:
    """Merge the ``[git]`` table with defaults."""
    base_branch = _get_str(raw, "base_branch", defaults.base_branch)
    diff_filter = _get_str(raw, "diff_filter", defaults.diff_filter)

    return GitConfig(
        base_branch=base_branch,
        diff_filter=diff_filter,
    )


# ---------------------------------------------------------------------------
# Type-safe value extraction helpers
# ---------------------------------------------------------------------------


def _get_bool(data: dict[str, Any], key: str, default: bool) -> bool:
    """Extract a boolean value from *data*, returning *default* if absent."""
    value = data.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ConfigError(
            f"Expected boolean for '{key}', got {type(value).__name__}: {value!r}"
        )
    return value


def _get_str(data: dict[str, Any], key: str, default: str) -> str:
    """Extract a string value from *data*, returning *default* if absent."""
    value = data.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConfigError(
            f"Expected string for '{key}', got {type(value).__name__}: {value!r}"
        )
    return value


def _get_string_list(
    data: dict[str, Any],
    key: str,
    default: list[str],
) -> list[str]:
    """Extract a list-of-strings from *data*, returning *default* if absent.

    Raises :class:`ConfigError` if the value exists but is not a list of
    strings.
    """
    value = data.get(key)
    if value is None:
        return list(default)  # copy to avoid mutating the default
    if not isinstance(value, list):
        raise ConfigError(
            f"Expected list for '{key}', got {type(value).__name__}: {value!r}"
        )
    for i, item in enumerate(value):
        if not isinstance(item, str):
            raise ConfigError(
                f"Expected string at '{key}[{i}]', "
                f"got {type(item).__name__}: {item!r}"
            )
    return value


# ---------------------------------------------------------------------------
# Stderr helper
# ---------------------------------------------------------------------------


def _print_stderr(message: str) -> None:
    """Print a diagnostic message to stderr."""
    print(message, file=sys.stderr)


# ---------------------------------------------------------------------------
# Default configuration template
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG_TOML = """\
# uv-delta configuration file
# This file shows the default configuration values used by uv-delta.
# Place this file as `delta.toml` in your workspace root or pass it
# explicitly with `uv-delta -c delta.toml ...`.

# Patterns for files and folders to exclude from analysis.
# Uses fnmatch-style glob patterns.
file_exclude_patterns = [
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

# Trip wire patterns — if any changed or deleted file matches one of these
# patterns, ALL packages in the workspace are considered impacted.
# This is a safety net for files whose impact is hard to determine
# automatically (e.g. the root lock file or CI configuration).
trip_wire_patterns = []

# Examples:
# trip_wire_patterns = [
#     "uv.lock",          # Lock file changes affect everything
#     "pyproject.toml",   # Root pyproject.toml
#     ".github/**",       # CI configuration
#     "delta.toml",       # This config file itself
# ]

[parser]
# Whether to scan Python files for import statements to discover
# module-level dependencies between packages.
imports = true

# Glob patterns (relative to each package directory) for files to
# scan for import statements.
import_patterns = ["**/*.py"]

# Whether to assume that files matching certain patterns are
# dependencies of the package they reside in, even without an
# explicit import or reference.
assume = false

# Glob patterns for files to treat as assumed dependencies.
# Only used when `assume = true`.
assume_patterns = []

# Examples:
# [parser.my-grpc-service]
# assume = true
# assume_patterns = ["*.proto", "*.pyi"]

# Patterns for resource files to track. These are always included
# in the file tree regardless of the `assume` flag.
resource_patterns = [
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

# Patterns for files/directories to skip during file collection
# within each package.
exclude_patterns = [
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

[git]
# The remote branch to compare against for determining changed files.
# This is used to compute the merge-base for the diff.
base_branch = "origin/main"

# Git diff status filter characters:
#   A = Added, C = Copied, M = Modified, R = Renamed, T = Type-changed
diff_filter = "ACMRT"
"""
