# uv-delta

Detect which packages in a [UV](https://docs.astral.sh/uv/) workspace are impacted by changes in a Git feature branch. Build, test, and lint only the packages you need.

Inspired by [cargo-delta](https://github.com/tekian/cargo-delta) for Rust workspaces, `uv-delta` brings the same delta-build concept to Python monorepos managed by UV.

- [Installation](#installation)
- [Usage](#usage)
  - [Quick Start](#quick-start)
  - [CI/CD Integration](#cicd-integration)
- [Configuration](#configuration)
- [Detection Methods](#detection-methods)
  - [File Ownership](#file-ownership)
  - [Dependency Graph](#dependency-graph)
  - [Resource Tracking](#resource-tracking)
  - [Pattern-based Assumptions](#pattern-based-assumptions)
- [File Control](#file-control)
  - [File Exclusion](#file-exclusion)
  - [Trip Wire](#trip-wire)
- [Output](#output)
  - [Analyze](#analyze)
  - [Run](#run)
  - [Output Formats](#output-formats)
- [Commands](#commands)
- [Limitations](#limitations)
- [Example](#example)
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

## Usage

### Quick Start

1. **Analyze the baseline branch:**
   ```bash
   git checkout main
   uv-delta analyze > baseline.json
   ```

2. **Analyze the feature branch:**
   ```bash
   git checkout feature-branch
   uv-delta analyze > current.json
   ```

3. **Compare to find impacted packages:**
   ```bash
   uv-delta run --baseline baseline.json --current current.json
   ```

### CI/CD Integration

`uv-delta` is designed to speed up PR builds by building and testing only impacted packages.
Since detection is best-effort, a **backstop build** must run separately to catch anything delta missed or was misconfigured for.

**PR pipeline** — runs delta, builds and tests only impacted packages:

```yaml
# GitHub Actions example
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

      - name: Analyze baseline
        run: |
          git checkout origin/main
          uv-delta analyze > baseline.json

      - name: Analyze current
        run: |
          git checkout ${{ github.head_ref }}
          uv-delta analyze > current.json

      - name: Determine impacted packages
        id: delta
        run: |
          uv-delta run --baseline baseline.json --current current.json > delta.json
          echo "affected=$(uv-delta run --baseline baseline.json --current current.json --format list --category affected)" >> $GITHUB_OUTPUT

      - name: Test impacted packages
        if: steps.delta.outputs.affected != ''
        run: |
          for pkg in $(uv-delta run --baseline baseline.json --current current.json --format list --category affected); do
            echo "Testing $pkg..."
            uv run --package "$pkg" pytest
          done
```

**Backstop pipeline** — full build without delta, runs post-merge and/or on a nightly schedule:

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

The backstop ensures correctness. If it fails on code that passed the delta-optimized PR build,
it indicates a gap in detection or a misconfigured delta — adjust the [configuration](#configuration) accordingly.

## Configuration

You can customize `uv-delta` by providing a `-c delta.toml` argument:

```bash
uv-delta analyze -c delta.toml
uv-delta run -c delta.toml --baseline baseline.json --current current.json
```

When no `-c` flag is provided, `uv-delta` looks for `delta.toml` in the current directory or workspace root.

To generate a default configuration file:

```bash
uv-delta init
```

### Configuration File Format

```toml
# Patterns for files/folders to exclude from analysis.
file_exclude_patterns = [".*", ".git/**", "__pycache__/**", "*.pyc"]

# Trip wire patterns — if ANY changed file matches, all packages are impacted.
trip_wire_patterns = ["uv.lock", "pyproject.toml"]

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

Default settings are provided in the generated `delta.toml`.

## Detection Methods

### File Ownership

Every file under a workspace member's directory is attributed to that package. When a file changes, its owning package is marked as **Modified**.

Source files (matching `import_patterns`, default `**/*.py`) and resource files (matching `resource_patterns`) are tracked in the workspace file tree.

### Dependency Graph

`uv-delta` parses each member's `pyproject.toml` to build the intra-workspace dependency graph. Dependencies are detected from:

- `[project].dependencies`
- `[project].optional-dependencies`
- `[dependency-groups]`
- `[build-system].requires`
- `[tool.uv.sources]` (workspace sources)

When a package is modified, all packages that transitively depend on it are marked as **Affected**.

### Resource Tracking

Non-Python files matching `resource_patterns` (e.g. `*.json`, `*.yaml`, `*.sql`, `*.proto`) are tracked so that changes to configuration files, SQL migrations, protobuf schemas, etc. are detected.

Config default:

```toml
[parser]
resource_patterns = [
    "*.json", "*.yaml", "*.yml", "*.toml", "*.cfg", "*.ini",
    "*.sql", "*.html", "*.jinja", "*.jinja2", "*.j2",
    "*.txt", "*.md", "*.rst", "*.csv", "*.xml",
    "*.proto", "*.graphql", "*.gql",
]
```

### Pattern-based Assumptions

For hard-to-detect dependencies, enable pattern-based assumption matching:

```toml
[parser]
assume = true
assume_patterns = ["*.proto", "*.pyi"]
```

This includes files matching these patterns as dependencies of the package they reside in, even without an explicit import.

## File Control

### File Exclusion

Exclude files and folders from analysis using glob patterns:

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

If any changed or deleted file matches a trip wire pattern, **all packages** are considered impacted:

```toml
trip_wire_patterns = [
    "uv.lock",           # Lock file changes affect everything
    "pyproject.toml",    # Root pyproject.toml
    ".github/**",        # CI configuration
    "delta.toml",        # This config file itself
]
```

This is a safety net for files whose impact is difficult to determine automatically.

## Output

### Analyze

The analyze phase produces a JSON snapshot of the workspace containing:

- **files**: Nested tree of file dependencies, mapping each package to its source and resource files.
- **packages**: Dependency relationships between packages within the workspace.

### Run

The run phase produces a JSON result with three tiers of impacted packages:

- **Modified**: Packages directly modified by Git changes.
- **Affected**: Modified packages plus all their dependents, direct and indirect.
- **Required**: Affected packages plus all their dependencies, direct and indirect.

### Output Formats

The `run` command supports several output formats via `--format`:

| Format    | Description                                | Example Output |
|-----------|--------------------------------------------|----------------|
| `json`    | Full Impact JSON (default)                 | `{"Modified": [...], "Affected": [...], "Required": [...]}` |
| `list`    | Package names, one per line                | `pkg-a\npkg-b` |
| `flags`   | `-p name` pairs for command composition    | `-p pkg-a -p pkg-b` |
| `summary` | Human-readable summary table (stderr only) | `Modified  2 ...` |

Use `--category` to select which tier to output with `list` or `flags`:

```bash
# List only modified packages
uv-delta run --baseline b.json --current c.json --format list --category modified

# Get flags for all affected packages
uv-delta run --baseline b.json --current c.json --format flags --category affected
```

## Commands

| Command         | Description |
|-----------------|-------------|
| `analyze`       | Snapshot the current workspace structure as JSON |
| `run`           | Compare baseline + current snapshots to find impacted packages |
| `init`          | Generate a default `delta.toml` configuration file |
| `list-packages` | List all packages in the workspace |

### Global Options

| Flag            | Description |
|-----------------|-------------|
| `-c, --config`  | Path to configuration file (default: auto-detect `delta.toml`) |
| `-q, --quiet`   | Suppress diagnostic output on stderr |
| `-V, --version` | Show version |

## Limitations

This tool is **best-effort** and may not detect all dependencies:

- Dynamic imports computed at runtime (e.g. `importlib.import_module(name)`)
- Conditional dependencies selected by environment markers
- Files referenced through dynamic path construction
- Cross-package file references not captured by the file tree
- Plugins or entry points discovered at runtime
- Changes to external (non-workspace) dependencies

Always run a **backstop build** to ensure correctness.

## Example

```bash
$ uv-delta run --baseline baseline.json --current current.json
Running delta..

Looking up git changes..

Changed file: packages/api/src/api/routes.py
Changed file: packages/utils/src/utils/helpers.py

Using baseline analysis : baseline.json
Using current analysis  : current.json

{
  "Modified": [
    "my-api",
    "my-utils"
  ],
  "Affected": [
    "my-api",
    "my-app",
    "my-utils"
  ],
  "Required": [
    "common-lib",
    "my-api",
    "my-app",
    "my-utils"
  ]
}

Modified      2 (Packages directly modified by Git changes.)
Affected      3 (Modified packages plus all their dependents, direct and indirect.)
Required      4 (Affected packages plus all their dependencies, direct and indirect.)
Total        15 (Total packages in this workspace.)
```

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

Each member directory contains its own `pyproject.toml` with a `[project]` table:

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