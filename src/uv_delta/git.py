"""Git operations for uv-delta: diff detection, merge-base, and file change tracking."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from uv_delta.models import GitConfig, GitDiff


class GitError(Exception):
    """Raised when a git operation fails."""


def run_git(
    *args: str,
    cwd: Path | None = None,
    check: bool = True,
) -> str:
    """Run a git command and return its stripped stdout.

    Args:
        *args: Arguments to pass to ``git``.
        cwd: Working directory for the command.
        check: If True, raise ``GitError`` on non-zero exit codes.

    Returns:
        The stripped stdout of the command.

    Raises:
        GitError: If the command fails and *check* is True, or if
            ``git`` is not found on the system.
    """
    cmd = ["git", *args]
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError:
        raise GitError(
            "git is not installed or not on PATH. "
            "Install git and ensure it is accessible."
        )
    except subprocess.TimeoutExpired:
        raise GitError(f"git command timed out: {' '.join(cmd)}")

    if check and result.returncode != 0:
        stderr = result.stderr.strip()
        raise GitError(
            f"git command failed (exit {result.returncode}): "
            f"{' '.join(cmd)}\n{stderr}"
        )

    return result.stdout.strip()


def get_top_level(cwd: Path | None = None) -> Path:
    """Return the absolute path of the git repository root.

    Args:
        cwd: Directory from which to run the lookup.  Defaults to the
            current working directory.

    Raises:
        GitError: If the directory is not inside a git repository.
    """
    try:
        output = run_git("rev-parse", "--show-toplevel", cwd=cwd)
    except GitError:
        raise GitError(
            "Not inside a git repository. "
            "Run this command from within a git working tree."
        )
    return Path(output).resolve()


def get_current_branch(cwd: Path | None = None) -> str:
    """Return the name of the currently checked-out branch.

    Falls back to the short commit SHA when in detached HEAD state.
    """
    try:
        return run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd)
    except GitError:
        return run_git("rev-parse", "--short", "HEAD", cwd=cwd)


def get_default_branch(cwd: Path | None = None) -> str:
    """Detect the remote default branch (e.g. ``origin/main``).

    Tries the following strategies in order:

    1. ``git symbolic-ref refs/remotes/origin/HEAD``
    2. ``git ls-remote --symref origin HEAD``
    3. Probe for ``origin/main`` or ``origin/master``.
    4. Fall back to ``"origin/main"``.
    """
    # Strategy 1: symbolic-ref
    try:
        ref = run_git(
            "symbolic-ref", "refs/remotes/origin/HEAD", cwd=cwd
        )
        # ref looks like "refs/remotes/origin/main"
        if ref:
            parts = ref.split("/")
            if len(parts) >= 4:
                branch_name = "/".join(parts[3:])
                return f"origin/{branch_name}"
    except GitError:
        pass

    # Strategy 2: ls-remote
    try:
        output = run_git("ls-remote", "--symref", "origin", "HEAD", cwd=cwd)
        for line in output.splitlines():
            if line.startswith("ref:") and "HEAD" in line:
                # "ref: refs/heads/main\tHEAD"
                ref_part = line.split()[1]
                parts = ref_part.split("/")
                if len(parts) >= 3:
                    branch_name = "/".join(parts[2:])
                    return f"origin/{branch_name}"
    except GitError:
        pass

    # Strategy 3: probe common names
    for candidate in ("origin/main", "origin/master"):
        try:
            run_git("rev-parse", "--verify", candidate, cwd=cwd)
            return candidate
        except GitError:
            continue

    # Final fallback
    return "origin/main"


def _resolve_base_ref(base_branch: str, cwd: Path | None = None) -> str:
    """Resolve the base reference to use for the diff.

    If *base_branch* looks like a remote branch (``origin/...``), we
    compute the merge-base between HEAD and that ref so we only see the
    changes introduced on the feature branch.  Otherwise we use it
    directly.
    """
    try:
        merge_base = run_git("merge-base", base_branch, "HEAD", cwd=cwd)
        return merge_base
    except GitError:
        # If merge-base fails (e.g. shallow clone), fall back to the
        # base branch ref directly.
        _print_stderr(
            f"Warning: could not compute merge-base with {base_branch}, "
            "falling back to direct diff."
        )
        return base_branch


def get_diff(
    git_root: Path,
    config: GitConfig | None = None,
) -> GitDiff:
    """Compute the set of changed and deleted files relative to a base branch.

    This uses ``git diff --name-status`` against the merge-base of HEAD
    and the configured base branch, giving us exactly the files that were
    introduced or modified on the current feature branch.

    Args:
        git_root: Root directory of the git repository.
        config: Git configuration.  Uses defaults when ``None``.

    Returns:
        A ``GitDiff`` containing lists of changed and deleted paths
        (relative to *git_root*).

    Raises:
        GitError: If any underlying git command fails.
    """
    if config is None:
        config = GitConfig()

    base_branch = config.base_branch
    base_ref = _resolve_base_ref(base_branch, cwd=git_root)

    # --name-status gives lines like:
    #   M\tpath/to/file.py
    #   D\tpath/to/deleted.py
    #   A\tpath/to/new.py
    #   R100\told/path.py\tnew/path.py
    output = run_git(
        "diff",
        "--name-status",
        "--no-renames",
        base_ref,
        "HEAD",
        cwd=git_root,
    )

    changed: list[Path] = []
    deleted: list[Path] = []

    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue

        parts = line.split("\t", maxsplit=1)
        if len(parts) < 2:
            continue

        status = parts[0].strip()
        file_path = Path(parts[1].strip())

        if status.startswith("D"):
            deleted.append(file_path)
        elif status.startswith(("A", "C", "M", "R", "T")):
            changed.append(file_path)

    return GitDiff(changed=changed, deleted=deleted)


def _add_uncommitted_changes(
    git_root: Path,
    changed: list[Path],
    deleted: list[Path],
) -> None:
    """Extend *changed* and *deleted* with uncommitted working-tree changes.

    This captures staged-but-uncommitted and unstaged modifications so that
    the user gets accurate results even without committing first.
    """
    try:
        output = run_git(
            "diff", "--name-status", "HEAD", cwd=git_root, check=False
        )
    except GitError:
        return

    existing_changed = {p for p in changed}
    existing_deleted = {p for p in deleted}

    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t", maxsplit=1)
        if len(parts) < 2:
            continue
        status = parts[0].strip()
        file_path = Path(parts[1].strip())

        if status.startswith("D"):
            if file_path not in existing_deleted:
                deleted.append(file_path)
                existing_deleted.add(file_path)
        elif file_path not in existing_changed:
            changed.append(file_path)
            existing_changed.add(file_path)


def get_diff_between_refs(
    git_root: Path,
    base_ref: str,
    head_ref: str,
) -> GitDiff:
    """Compute the diff between two explicit git refs.

    Useful when the caller already knows the exact refs to compare
    (e.g. two commit SHAs provided by CI).

    Args:
        git_root: Root directory of the git repository.
        base_ref: The "before" ref (commit, branch, tag).
        head_ref: The "after" ref.

    Returns:
        A ``GitDiff`` with changed and deleted paths.
    """
    output = run_git(
        "diff",
        "--name-status",
        "--no-renames",
        base_ref,
        head_ref,
        cwd=git_root,
    )

    changed: list[Path] = []
    deleted: list[Path] = []

    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue

        parts = line.split("\t", maxsplit=1)
        if len(parts) < 2:
            continue

        status = parts[0].strip()
        file_path = Path(parts[1].strip())

        if status.startswith("D"):
            deleted.append(file_path)
        elif status.startswith(("A", "C", "M", "R", "T")):
            changed.append(file_path)

    return GitDiff(changed=changed, deleted=deleted)


def is_inside_work_tree(cwd: Path | None = None) -> bool:
    """Return ``True`` if *cwd* is inside a git working tree."""
    try:
        result = run_git(
            "rev-parse", "--is-inside-work-tree", cwd=cwd, check=False
        )
        return result.lower() == "true"
    except GitError:
        return False


def has_commits(cwd: Path | None = None) -> bool:
    """Return ``True`` if the repository has at least one commit."""
    try:
        run_git("rev-parse", "HEAD", cwd=cwd)
        return True
    except GitError:
        return False


def _print_stderr(message: str) -> None:
    """Print a message to stderr."""
    print(message, file=sys.stderr)
