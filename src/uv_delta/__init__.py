"""uv-delta — detect impacted packages in a UV workspace from Git changes.

``uv-delta`` is a workspace-aware delta-build tool for Python monorepos managed
by `uv <https://docs.astral.sh/uv/>`_.  Inspired by
`cargo-delta <https://github.com/tekian/cargo-delta>`_ for Rust, it analyses
which packages in a UV workspace are affected by the changes on a Git feature
branch so that CI pipelines can **build, test, and lint only what changed**.

Quick start::

    # 1. Snapshot the baseline (e.g. main branch)
    git checkout main
    uv-delta analyze > baseline.json

    # 2. Snapshot the feature branch
    git checkout feature-branch
    uv-delta analyze > current.json

    # 3. Find impacted packages
    uv-delta run --baseline baseline.json --current current.json

The three impact tiers mirror cargo-delta's model:

* **Modified** – packages whose files were directly changed.
* **Affected** – modified packages *plus* all transitive dependents.
* **Required** – affected packages *plus* all transitive dependencies
  (the minimal set needed to build/test the affected packages).
"""

from __future__ import annotations

__version__ = "0.1.0"

# Public API re-exports — keep this deliberately slim so that downstream code
# can do ``from uv_delta import analyze_workspace, get_impacted_packages`` etc.
from uv_delta.config import load_config as load_config
from uv_delta.delta import (
    format_impact_summary as format_impact_summary,
    format_package_flags as format_package_flags,
    format_package_list as format_package_list,
    get_impacted_packages as get_impacted_packages,
)
from uv_delta.git import get_diff as get_diff, get_top_level as get_top_level
from uv_delta.models import (
    DeltaConfig as DeltaConfig,
    GitDiff as GitDiff,
    Impact as Impact,
    PackageGraph as PackageGraph,
    WorkspaceTree as WorkspaceTree,
)
from uv_delta.workspace import (
    analyze_workspace as analyze_workspace,
    find_workspace_root as find_workspace_root,
)

__all__ = [
    # Core analysis
    "analyze_workspace",
    "find_workspace_root",
    "get_impacted_packages",
    # Git
    "get_diff",
    "get_top_level",
    # Configuration
    "load_config",
    # Output formatting
    "format_impact_summary",
    "format_package_flags",
    "format_package_list",
    # Data models
    "DeltaConfig",
    "GitDiff",
    "Impact",
    "PackageGraph",
    "WorkspaceTree",
    # Metadata
    "__version__",
]
