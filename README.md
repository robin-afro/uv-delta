# uv-delta

Detect which packages in a [UV](https://docs.astral.sh/uv/) workspace are impacted by changes in a Git feature branch. Build, test, and lint only the packages you need.

Inspired by [cargo-delta](https://github.com/tekian/cargo-delta) for Rust workspaces, `uv-delta` brings the same delta-build concept to Python monorepos managed by UV.

- [Installation](#installation)
- [Quick Start](#quick-start)
- [Commands](#commands)
  - [`compare`](#compare)
  - [`run`](#run)
  - [`init`](#init)
  - [`list-packages`](#list-packages)
- [CI/CD Integration](#cicd-integration)
- [Configuration](#configuration)
- [Impact Model](#impact-model)
- [Detection Methods](#detection-methods)
- [File Control](#file-control)
- [Output Formats](#output-formats)
- [Limitations](#limitations)
- [Workspace Structure](#workspace-structure)
- [Contributing](#contributing)
- [License](#license)

## Installation

```bash
uv tool install uv-delta
```

Or add it as a dev dependency:

```bash
uv add --dev uv-delta
```

## Quick Start

```bash
# See which packages are impacted by your changes (compared to main)
uv-delta compare --base main

# Run pytest only for affected packages
uv-delta run --base main -- pytest

# Run linting only for packages you directly modified
uv-delta run --base main --category modified -- ruff check

# Run type-checking for all affected packages, continuing past failures
uv-delta run --base main --no-fail-fast -- mypy .
```

`uv-delta` uses git worktrees to analyze both the base and head branches without touching your working tree. No snapshots, no JSON files to manage — just point it at a branch.

## Commands

### `compare`

Analyze which packages are impacted by Git changes and output the results.

```bash
# Compare current working tree against main
uv-delta compare --base main

# Compare two explicit branches
uv-delta compare --base main --head feature-branch

# Output as a newline-separated list of affected package names
uv-delta compare --base main --format list

# Output as -p flags for scripting
uv-delta compare --base main --format flags --category modified

# Verbose mode (show changed files, timing)
uv-delta -v compare --base main

# Full diagnostics (workspace graph, file counts)
uv-delta -vv compare --base main
```

| Option | Description |
|---|---|
| `--base BRANCH` | **(required)** Base branch to compare against (e.g. `main`, `origin/main`) |
| `--head BRANCH` | Head branch to analyze. Defaults to the current working tree |
| `--format FORMAT` | Output format: `json` (default), `list`, `flags`, `summary` |
| `--category CAT` | Impact category for `list`/`flags` output: `modified`, `affected` (default), `required` |

### `run`

Run a command for each impacted package. This is the primary workflow for CI — compute the delta, then run your test/lint/check/build commands only where they matter.

**Two modes:**

- **Wrapped (default)** — command is run via `uv run --package <pkg> <command>`. Best for tests, linters, and tools that need the package environment.
- **Placeholder** — if `{package}` appears anywhere in the command, it's substituted with each package name and run directly. Best for build, publish, Docker, or any custom command.

```bash
# ── Wrapped mode (default) ──────────────────────────────

# Run pytest for each affected package
uv-delta run --base main -- pytest

# Run ruff check only for directly modified packages
uv-delta run --base main --category modified -- ruff check

# Keep going even if one package fails
uv-delta run --base main --no-fail-fast -- pytest -x

# ── Placeholder mode ({package}) ────────────────────────

# Build each affected package
uv-delta run --base main -- uv build --package {package}

# Publish each affected package
uv-delta run --base main -- uv publish --package {package}

# Build Docker images
uv-delta run --base main -- docker build -t myregistry/{package}:latest .

# Any arbitrary command
uv-delta run --base main -- echo "Processing {package}"

# ── Common options ──────────────────────────────────────

# Preview what would run without executing anything
uv-delta run --base main --dry-run -- pytest

# Compare two explicit branches
uv-delta run --base main --head feature-branch -- pytest
```

| Option | Description |
|---|---|
| `--base BRANCH` | **(required)** Base branch to compare against |
| `--head BRANCH` | Head branch to analyze. Defaults to the current working tree |
| `--category CAT` | Impact category: `modified`, `affected` (default), `required` |
| `--no-fail-fast` | Continue running for remaining packages after a failure |
| `--dry-run` | Print commands that would be executed without running them |
| `-- COMMAND...` | **(required)** Command template. Use `{package}` for direct execution, or omit it to wrap with `uv run --package` |

The exit code is `0` if all packages pass, `1` if any package fails. Each command runs from inside the package's directory.

Output example:

```
Modified      2 (Packages directly modified by Git changes.)
Affected      3 (Modified packages plus all their dependents, direct and indirect.)
Required      4 (Affected packages plus all their dependencies, direct and indirect.)
Total         6 (Total packages in this workspace.)

Running 'pytest' for 3 affected package(s): my-api, my-app, my-utils

────────────────────────────────────────
  [1/3] my-api
────────────────────────────────────────
...test output...
  ✓ my-api passed

────────────────────────────────────────
  [2/3] my-app
────────────────────────────────────────
...test output...
  ✓ my-app passed

────────────────────────────────────────
  [3/3] my-utils
────────────────────────────────────────
...test output...
  ✓ my-utils passed

────────────────────────────────────────
  Summary
────────────────────────────────────────
  Passed: 3/3
```

### `init`

Generate a default `delta.toml` configuration file:

```bash
uv-delta init
uv-delta init -o custom-delta.toml
uv-delta init --force  # overwrite existing
```

### `list-packages`

List all packages discovered in the workspace:

```bash
uv-delta list-packages
uv-delta list-packages --workspace-root /path/to/monorepo
```

### Global Options

| Flag | Description |
|---|---|
| `-c, --config PATH` | Path to configuration file (default: auto-detect `delta.toml`) |
| `-v` | Verbose output (changed files, timing) |
| `-vv` | Full diagnostics (workspace graph, file counts) |
| `-V, --version` | Show version |

## CI/CD Integration

`uv-delta` is designed to speed up PR builds. Since detection is best-effort, a **backstop build** should run separately to catch anything delta missed.

**PR pipeline** — test and lint only impacted packages:

```yaml
name: PR Delta Build
on: [pull_request]
jobs:
  delta-build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0  # Full history needed for git diff

      - uses: astral-sh/setup-uv@v4

      - name: Install uv-delta
        run: uv tool install uv-delta

      - name: Test impacted packages
        run: uv-delta run --base origin/main -- pytest

      - name: Lint impacted packages
        run: uv-delta run --base origin/main --category modified -- ruff check
```

**Backstop pipeline** — full build, runs post-merge or nightly:

```yaml
name: Full Build (Backstop)
on:
  push:
    branches: [main]
  schedule:
    - cron: '0 2 * * *'
jobs:
  full-build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v4
      - run: uv sync --all-packages
      - run: uv run pytest
```

If the backstop fails on code that passed the delta build, it indicates a detection gap — adjust your [configuration](#configuration).

### Advanced CI: Using `compare` for Custom Workflows

If you need more control than `run` provides, use `compare` to get the package list and drive your own logic:

```yaml
- name: Get impacted packages
  id: delta
  run: |
    PACKAGES=$(uv-delta compare --base origin/main --format list --category affected)
    echo "packages=$PACKAGES" >> $GITHUB_OUTPUT

- name: Custom test logic
  if: steps.delta.outputs.packages != ''
  run: |
    for pkg in ${{ steps.delta.outputs.packages }}; do
      echo "::group::Testing $pkg"
      uv run --package "$pkg" pytest --junitxml="results/$pkg.xml"
      echo "::endgroup::"
    done
```

## Configuration

Provide a config file with `-c delta.toml`, or place `delta.toml` in the current directory or workspace root for auto-detection.

```bash
uv-delta init  # generate default config
```

### Configuration File Format

```toml
# Patterns for files/folders to exclude from analysis.
file_exclude_patterns = [".*", ".git/**", "__pycache__/**", "*.pyc"]

# Trip wire patterns — if ANY changed file matches, all packages are impacted.
trip_wire_patterns = ["uv.lock", ".github/**"]

[parser]
imports = true
import_patterns = ["**/*.py"]
assume = false
assume_patterns = []
resource_patterns = ["*.json", "*.yaml", "*.yml", "*.toml", "*.sql"]
exclude_patterns = ["__pycache__", "*.pyc", ".venv/**"]

[git]
base_branch = "origin/main"
```

## Impact Model

`uv-delta` classifies packages into three tiers:

| Tier | Definition | Use Case |
|---|---|---|
| **Modified** | Packages whose files were directly changed | Lint only what you touched |
| **Affected** | Modified + all transitive dependents (blast radius) | Test everything that could break |
| **Required** | Affected + all transitive dependencies (minimal buildable set) | Build the complete dependency closure |

Example: if `common-lib` is modified, and `my-api` depends on `common-lib`, and `my-app` depends on `my-api`:

- **Modified**: `common-lib`
- **Affected**: `common-lib`, `my-api`, `my-app`
- **Required**: `common-lib`, `my-api`, `my-app` (plus any other deps needed to build them)

## Detection Methods

### File Ownership

Every file under a workspace member's directory is attributed to that package. When a file changes, its owning package is marked as **Modified**.

### Dependency Graph

`uv-delta` parses each member's `pyproject.toml` to build the intra-workspace dependency graph. Dependencies are detected from:

- `[project].dependencies`
- `[project].optional-dependencies`
- `[dependency-groups]`
- `[build-system].requires`
- `[tool.uv.sources]` (workspace sources)

### Resource Tracking

Non-Python files matching `resource_patterns` (e.g. `*.json`, `*.yaml`, `*.sql`, `*.proto`) are tracked so that changes to configuration files, SQL migrations, protobuf schemas, etc. are detected.

### pyproject.toml Changes

Changes to a package's `pyproject.toml` (dependency bumps, metadata edits, build config) always mark it as modified, even if no source files changed.

## File Control

### File Exclusion

```toml
file_exclude_patterns = [
    ".*",
    ".git/**",
    "__pycache__/**",
    "*.pyc",
    ".venv/**",
    "dist/**",
    "build/**",
]
```

### Trip Wire

If any changed file matches a trip wire pattern, **all packages** are considered impacted — a safety net for files whose impact is hard to determine:

```toml
trip_wire_patterns = [
    "uv.lock",           # Lock file changes affect everything
    ".github/**",        # CI configuration
    "delta.toml",        # This config file itself
]
```

## Output Formats

The `compare` command supports multiple output formats via `--format`:

| Format | Description | Example |
|---|---|---|
| `json` | Full Impact JSON (default) | `{"Modified": [...], "Affected": [...], "Required": [...]}` |
| `list` | Package names, one per line | `pkg-a\npkg-b` |
| `flags` | `-p name` pairs for command composition | `-p pkg-a -p pkg-b` |
| `summary` | Human-readable summary table (stderr only) | `Modified  2 ...` |

Use `--category` to select which tier to output with `list` or `flags`:

```bash
# List only modified packages
uv-delta compare --base main --format list --category modified

# Get flags for all required packages
uv-delta compare --base main --format flags --category required
```

## Limitations

This tool is **best-effort** and may not detect all dependencies:

- Dynamic imports computed at runtime (e.g. `importlib.import_module(name)`)
- Conditional dependencies selected by environment markers
- Files referenced through dynamic path construction
- Cross-package file references not captured by the file tree
- Plugins or entry points discovered at runtime
- Changes to external (non-workspace) dependencies

Always run a **backstop build** to ensure correctness.

## Workspace Structure

`uv-delta` works with UV workspaces — monorepos where the root `pyproject.toml` declares workspace members:

```toml
# Root pyproject.toml
[tool.uv.workspace]
members = [
    "packages/*",
    "libs/*",
    "services/*",
]
```

Each member has its own `pyproject.toml`:

```
my-monorepo/
├── pyproject.toml          # Workspace root ([tool.uv.workspace])
├── uv.lock
├── delta.toml              # Optional uv-delta config
├── packages/
│   ├── my-api/
│   │   ├── pyproject.toml  # [project] name = "my-api"
│   │   └── src/
│   └── my-app/
│       ├── pyproject.toml  # [project] name = "my-app"
│       └── src/
└── libs/
    └── common-lib/
        ├── pyproject.toml  # [project] name = "common-lib"
        └── src/
```

## Contributing

Fork the repository and submit a pull request.

## License

[MIT](LICENSE)