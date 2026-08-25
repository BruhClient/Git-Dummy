from __future__ import annotations

import subprocess

from .base_ops import (
    _run, _capture, _never_raises, get_conflict_files, get_conflict_hunks,
    has_uncommitted_changes, write_resolved_file, _POPEN_FLAGS, REPO_MISSING,
)


def get_stash_files(path: str, stash_id: str = "") -> list[str]:
    ref = ""
    try:
        if stash_id:
            r = subprocess.run(
                ["git", "stash", "list"],
                cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, creationflags=_POPEN_FLAGS,
            )
            for line in r.stdout.strip().splitlines():
                if stash_id in line:
                    ref = line.split(":")[0].strip()
                    break
        args = ["git", "stash", "show", "--name-only"]
        if ref:
            args.append(ref)
        r = subprocess.run(args, cwd=path, capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=15, creationflags=_POPEN_FLAGS)
        if r.returncode != 0:
            return []
        return [f.strip() for f in r.stdout.strip().splitlines() if f.strip()]
    except (subprocess.TimeoutExpired, OSError):
        return []


def create_auto_stash(path: str) -> tuple[list[str], str]:
    """Stash uncommitted changes. Returns (stashed_files, stash_id) or ([], '') on failure."""
    import uuid
    stash_id = "evogit-autostash-" + uuid.uuid4().hex[:8]

    # Try with untracked files first, fall back to tracked-only if that fails.
    try:
        for cmd in [
            ["git", "stash", "push", "--include-untracked", "-m", stash_id],
            ["git", "stash", "push", "-m", stash_id],
        ]:
            r = subprocess.run(cmd, cwd=path, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               timeout=30, creationflags=_POPEN_FLAGS)
            output = (r.stdout or "") + (r.stderr or "")
            if r.returncode == 0 and "No local changes" not in output:
                return get_stash_files(path), stash_id
    except (subprocess.TimeoutExpired, OSError):
        pass

    return [], ""


def pop_auto_stash(path: str, stash_id: str = "") -> bool:
    try:
        if stash_id:
            r = subprocess.run(
                ["git", "stash", "list"],
                cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, creationflags=_POPEN_FLAGS,
            )
            for line in r.stdout.strip().splitlines():
                if stash_id in line:
                    ref = line.split(":")[0].strip()
                    r2 = subprocess.run(
                        ["git", "stash", "pop", ref],
                        cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=30, creationflags=_POPEN_FLAGS,
                    )
                    return r2.returncode == 0
            return False
        r = subprocess.run(
            ["git", "stash", "pop"],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=_POPEN_FLAGS,
        )
        return r.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def apply_stash(path: str, stash_ref: str) -> bool:
    """Apply a stash to the working directory without removing it from the stash list."""
    try:
        r = subprocess.run(
            ["git", "stash", "apply", stash_ref],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=_POPEN_FLAGS,
        )
        return r.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def drop_stash(path: str, stash_ref: str) -> bool:
    """Remove a stash entry from the stash list without applying it."""
    try:
        r = subprocess.run(
            ["git", "stash", "drop", stash_ref],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=_POPEN_FLAGS,
        )
        return r.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def get_stash_ref_for_commit(path: str, commit_sha: str) -> str:
    """Return the stash ref (e.g. 'stash@{0}') whose parent is commit_sha, or ''."""
    try:
        r = subprocess.run(
            ["git", "stash", "list", "--format=%gd %P"],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=_POPEN_FLAGS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    for line in r.stdout.strip().splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == commit_sha:
            return parts[0]
    return ""


def get_stash_commit_shas(path: str) -> set[str]:
    """Return the set of commit SHAs that have a stash sitting on top of them."""
    try:
        r = subprocess.run(
            ["git", "stash", "list", "--format=%P"],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=_POPEN_FLAGS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return set()
    shas = set()
    for line in r.stdout.strip().splitlines():
        parts = line.strip().split()
        if parts:
            shas.add(parts[0])
    return shas


def get_stash_list_id(path: str) -> str:
    """Return a cheap fingerprint of the current stash list for change detection."""
    try:
        r = subprocess.run(
            ["git", "stash", "list", "--format=%H"],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=_POPEN_FLAGS,
        )
        return r.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        return ""


def migrate_stash_after_pull(path: str, old_head_sha: str) -> tuple[bool, str]:
    """After a pull, apply and drop any stash whose parent was the old HEAD.

    This moves the stash's content into the working tree on the new HEAD so the
    stash indicator disappears from the old commit.  If the apply conflicts with
    the current working tree the stash is left untouched.

    Returns (migrated, reason). reason is "" normally, or "conflict" when a
    stash existed for old_head_sha but couldn't be cleanly applied onto the
    new HEAD (caller can use this to surface a toast).
    """
    stash_ref = get_stash_ref_for_commit(path, old_head_sha)
    if not stash_ref:
        return False, ""
    if has_uncommitted_changes(path):
        # Working tree already has unrelated changes — too risky to touch;
        # leave the stash where it is rather than risk discarding them.
        return False, ""
    try:
        r = subprocess.run(
            ["git", "stash", "apply", stash_ref],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=_POPEN_FLAGS,
        )
    except subprocess.TimeoutExpired:
        r = None
    except OSError:
        # The folder went away mid-operation. Return before the rollback below:
        # those are two more subprocess calls against the same missing `cwd`, so
        # they would raise straight back out of a function that promises not to.
        # There is also nothing to roll back — the working tree is not there.
        return False, REPO_MISSING
    if r is None or r.returncode != 0:
        # Conflict (or timeout): git stash apply leaves conflict markers/dirty
        # state behind despite failing. Roll back completely so the working
        # tree is genuinely clean and the stash stays solely on old_head_sha.
        subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=path, capture_output=True,
                       timeout=10, creationflags=_POPEN_FLAGS)
        subprocess.run(["git", "clean", "-fd"], cwd=path, capture_output=True,
                       timeout=10, creationflags=_POPEN_FLAGS)
        return False, "timed_out" if r is None else "conflict"
    subprocess.run(
        ["git", "stash", "drop", stash_ref],
        cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=10, creationflags=_POPEN_FLAGS,
    )
    return True, ""


def _stage(path: str, files=None) -> None:
    """Stage everything, or only `files` when the user picked a subset.

    `files is None` keeps the historic `git add -A` behaviour byte-for-byte, so
    every existing caller is unaffected. A subset uses `add --` with explicit
    paths, which is what lets a beginner leave an accidental .env or a 400 MB
    asset out of the commit instead of rewriting history afterwards."""
    if files:
        cmd = ["git", "add", "--"] + list(files)
    else:
        cmd = ["git", "add", "-A"]
    subprocess.run(cmd, cwd=path, capture_output=True,
                   timeout=30, creationflags=_POPEN_FLAGS)


@_never_raises(lambda err: (False, err, [], {}))
def save_stash_as_commit(path: str, stash_ref: str = "", message: str = "",
                         branch: str = "", files=None) -> tuple[bool, str, list, dict]:
    """Commit saved changes at the tip of branch.

    Two paths depending on whether the target branch already exists locally:

    A) Remote-only branch (no local ref):
       Detached HEAD is at the same commit as origin/branch, so checking out
       -b preserves the working tree.  Checkout FIRST, then commit directly —
       produces one clean commit with no spurious intermediate D + merge M.

    B) Local branch exists (possibly at a different tip):
       Commit in detached HEAD → D, checkout branch, merge --no-ff D.
       On conflict: abort, restore original position.
    """
    original_sha = _capture(path, ["git", "rev-parse", "HEAD"],
                            timeout=5).stdout.strip()

    # 1. Apply stash so working tree has the changes.
    if stash_ref:
        r = _capture(path, ["git", "stash", "apply", stash_ref], timeout=30)
        if r.returncode != 0:
            conflict_files = get_conflict_files(path)
            if conflict_files:
                content = {f: get_conflict_hunks(path, f) for f in conflict_files}
                subprocess.run(["git", "reset", "HEAD"], cwd=path, capture_output=True,
                               timeout=10, creationflags=_POPEN_FLAGS)
                subprocess.run(["git", "checkout", "--", "."], cwd=path, capture_output=True,
                               timeout=10, creationflags=_POPEN_FLAGS)
                subprocess.run(["git", "clean", "-fd"], cwd=path, capture_output=True,
                               timeout=10, creationflags=_POPEN_FLAGS)
                return False, "save_conflict", conflict_files, content
            return False, (r.stderr.strip() or r.stdout.strip() or
                           "Could not apply saved changes."), [], {}

    # Determine whether we need to switch branches.
    cur = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=5, creationflags=_POPEN_FLAGS,
    ).stdout.strip()
    need_switch = bool(branch) and cur != branch

    if need_switch:
        local_exists = subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{branch}"],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, creationflags=_POPEN_FLAGS,
        ).returncode == 0

        if not local_exists:
            # ── Path A: remote-only branch ────────────────────────────────
            ok_co, err_co = _run(
                path, ["git", "checkout", "-b", branch, f"origin/{branch}"]
            )
            if not ok_co:
                subprocess.run(["git", "checkout", "--", "."],
                               cwd=path, capture_output=True, timeout=10, creationflags=_POPEN_FLAGS)
                subprocess.run(["git", "clean", "-fd"],
                               cwd=path, capture_output=True, timeout=10, creationflags=_POPEN_FLAGS)
                return False, f"Could not create local branch '{branch}': {err_co}", [], {}
            # Fall through to the shared stage-and-commit block below.

        else:
            # ── Path B: local branch exists at a (possibly different) tip ─
            _stage(path, files)
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=10, creationflags=_POPEN_FLAGS,
            ).stdout.strip()
            if not status:
                return False, "Nothing new to commit — changes already in branch.", [], {}

            ok, err = _run(path, ["git", "commit", "-m", message or "saved changes"])
            if not ok:
                subprocess.run(["git", "reset", "HEAD"], cwd=path,
                               capture_output=True, timeout=10, creationflags=_POPEN_FLAGS)
                return False, err, [], {}

            saved_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=5, creationflags=_POPEN_FLAGS,
            ).stdout.strip()

            ok_co, err_co = _run(path, ["git", "checkout", branch])
            if not ok_co:
                subprocess.run(["git", "checkout", original_sha],
                               cwd=path, capture_output=True, timeout=10, creationflags=_POPEN_FLAGS)
                # Prefer re-applying the stash (never popped, still exists) over cherry-pick.
                restored = False
                if stash_ref:
                    r_sa = subprocess.run(
                        ["git", "stash", "apply", stash_ref],
                        cwd=path, capture_output=True, timeout=30, creationflags=_POPEN_FLAGS,
                    )
                    restored = r_sa.returncode == 0
                if not restored:
                    r_cp = subprocess.run(
                        ["git", "cherry-pick", "--no-commit", saved_sha],
                        cwd=path, capture_output=True, timeout=30, creationflags=_POPEN_FLAGS,
                    )
                    if r_cp.returncode != 0:
                        subprocess.run(["git", "cherry-pick", "--abort"],
                                       cwd=path, capture_output=True, timeout=10, creationflags=_POPEN_FLAGS)
                return False, f"Could not switch to '{branch}': {err_co}", [], {}

            ok_m, err_m = _run(path, ["git", "merge", "--no-ff", saved_sha,
                                       "-m", message or "saved changes"])
            if not ok_m:
                conflict_files   = get_conflict_files(path)
                conflict_content = {f: get_conflict_hunks(path, f) for f in conflict_files}
                subprocess.run(["git", "merge", "--abort"],
                               cwd=path, capture_output=True, timeout=10, creationflags=_POPEN_FLAGS)
                subprocess.run(["git", "checkout", original_sha],
                               cwd=path, capture_output=True, timeout=10, creationflags=_POPEN_FLAGS)
                # Prefer re-applying the stash (never popped, still exists) over cherry-pick.
                restored = False
                if stash_ref:
                    r_sa = subprocess.run(
                        ["git", "stash", "apply", stash_ref],
                        cwd=path, capture_output=True, timeout=30, creationflags=_POPEN_FLAGS,
                    )
                    restored = r_sa.returncode == 0
                if not restored:
                    r_cp = subprocess.run(
                        ["git", "cherry-pick", "--no-commit", saved_sha],
                        cwd=path, capture_output=True, timeout=30, creationflags=_POPEN_FLAGS,
                    )
                    if r_cp.returncode != 0:
                        subprocess.run(["git", "cherry-pick", "--abort"],
                                       cwd=path, capture_output=True, timeout=10, creationflags=_POPEN_FLAGS)
                return False, "save_conflict", conflict_files, conflict_content

            if stash_ref:
                subprocess.run(["git", "stash", "drop", stash_ref],
                               cwd=path, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=10, creationflags=_POPEN_FLAGS)
            return True, "", [], {}

    # ── Shared: stage + commit directly on the current (or freshly-checked-out) branch ──
    _stage(path, files)
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=10, creationflags=_POPEN_FLAGS,
    ).stdout.strip()
    if not status:
        return False, "Nothing new to commit — changes already in branch.", [], {}

    ok, err = _run(path, ["git", "commit", "-m", message or "saved changes"])
    if not ok:
        subprocess.run(["git", "reset", "HEAD"], cwd=path,
                       capture_output=True, timeout=10, creationflags=_POPEN_FLAGS)
        return False, err, [], {}

    if stash_ref:
        subprocess.run(["git", "stash", "drop", stash_ref],
                       cwd=path, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=10, creationflags=_POPEN_FLAGS)
    return True, "", [], {}


@_never_raises(lambda err: (False, err))
def save_stash_with_decisions(path: str, stash_ref: str, message: str,
                              decisions: dict, files=None) -> tuple[bool, str]:
    """Re-apply a conflicting stash, resolve per-file, commit."""
    subprocess.run(
        ["git", "stash", "apply", stash_ref],
        cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30, creationflags=_POPEN_FLAGS,
    )
    for filepath, choice in decisions.items():
        # Hunk-level resolution: the dialog already built the final file text.
        # Whole-file "ours"/"theirs" remains for modify/delete conflicts.
        if isinstance(choice, dict) and "content" in choice:
            write_resolved_file(path, filepath, choice["content"])
        elif choice == "ours":
            _run(path, ["git", "checkout", "--ours", filepath])
        else:
            _run(path, ["git", "checkout", "--theirs", filepath])
        _run(path, ["git", "add", "--", filepath])
    _stage(path, files)
    ok, err = _run(path, ["git", "commit", "-m", message or "saved changes"])
    if not ok:
        subprocess.run(["git", "merge", "--abort"], cwd=path, capture_output=True,
                       timeout=10, encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS)
        subprocess.run(["git", "reset", "HEAD"], cwd=path, capture_output=True,
                       timeout=10, creationflags=_POPEN_FLAGS)
        subprocess.run(["git", "checkout", "--", "."], cwd=path, capture_output=True,
                       timeout=10, creationflags=_POPEN_FLAGS)
        subprocess.run(["git", "clean", "-fd"], cwd=path, capture_output=True,
                       timeout=10, creationflags=_POPEN_FLAGS)
        return False, err
    if stash_ref:
        subprocess.run(["git", "stash", "drop", stash_ref],
                       cwd=path, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=10, creationflags=_POPEN_FLAGS)
    return True, ""
