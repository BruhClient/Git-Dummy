from __future__ import annotations

import subprocess

from .base_ops import _run, has_uncommitted_changes, _POPEN_FLAGS


def discard_all_changes(path: str) -> tuple[bool, str]:
    for cmd in (["git", "reset", "--hard", "HEAD"], ["git", "clean", "-fd"]):
        ok, err = _run(path, cmd)
        if not ok:
            return False, err
    return True, ""


def _would_discard_remote_commits(path: str, branch: str, local_tip_sha: str) -> tuple[bool, str]:
    """Would force-pushing to origin/`branch` delete commits nobody here has seen?
    Returns (blocked, plain_language_reason).

    `local_tip_sha` is the branch tip *before* the reset, not the revert target. The
    commits between the target and that tip are the user's own, and discarding them is
    the entire point of Delete Snapshot — comparing against the target instead would block
    every ordinary revert. What must never be silently destroyed is work that exists
    only on the remote, i.e. `local_tip_sha..origin/branch`.

    Fails closed: if we can't reach the remote we refuse rather than force-push blind,
    because the whole point is protecting work we can't see yet."""
    ok_fetch, err_fetch = _run(path, ["git", "fetch", "origin", branch], timeout=30)
    if not ok_fetch:
        if "timed_out" in err_fetch:
            return True, ("Couldn't check GitHub for other people's changes — the "
                          "connection timed out. Nothing was changed. Try again in a moment.")
        return True, ("Couldn't check GitHub for other people's changes, so this was "
                      "stopped to avoid deleting someone's work. Check your connection "
                      "and try again.")

    # exit 0 => origin/branch is already contained in our local tip => the only thing
    # the force-push removes is our own history, which is what was asked for.
    anc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", f"origin/{branch}", local_tip_sha],
        cwd=path, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=15,
        creationflags=_POPEN_FLAGS,
    )
    if anc.returncode == 0:
        return False, ""

    count = 0
    authors: list[str] = []
    try:
        rl = subprocess.run(
            ["git", "log", "--format=%an", f"{local_tip_sha}..origin/{branch}"],
            cwd=path, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=15,
            creationflags=_POPEN_FLAGS,
        )
        names = [n.strip() for n in rl.stdout.splitlines() if n.strip()]
        count = len(names)
        seen: set[str] = set()
        for n in names:
            if n not in seen:
                seen.add(n)
                authors.append(n)
    except Exception:
        pass

    who = ""
    if authors:
        shown = ", ".join(authors[:3])
        if len(authors) > 3:
            shown += f" and {len(authors) - 3} other(s)"
        who = f" from {shown}"
    if count == 1:
        n_txt, verb = "1 change", "isn't"
    elif count:
        n_txt, verb = f"{count} changes", "aren't"
    else:
        n_txt, verb = "changes", "aren't"
    return True, (
        f"Can't revert — this would delete {n_txt}{who} that {verb} on your computer "
        f"yet. Pull the latest changes first, then try again. Nothing was changed."
    )


def hard_revert_to(path: str, branch: str, target_sha: str, force_push: bool = True) -> tuple[bool, str]:
    try:
        cur = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                             cwd=path, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=5,
                             creationflags=_POPEN_FLAGS)
        current = cur.stdout.strip()
        if current == "HEAD":
            current = ""
    except Exception:
        current = ""
    if current != branch:
        ok, err = _run(path, ["git", "checkout", branch])
        if not ok:
            return False, err

    pre_r = subprocess.run(
        ["git", "rev-parse", branch],
        cwd=path, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=5,
        creationflags=_POPEN_FLAGS,
    )
    pre_reset_sha = pre_r.stdout.strip() if pre_r.returncode == 0 else ""

    if not pre_reset_sha:
        return False, "Could not determine current branch tip — aborting to avoid leaving the repo in a broken state."

    if has_uncommitted_changes(path):
        return False, "You have uncommitted changes. Please commit or discard them first."

    ok, err = _run(path, ["git", "reset", "--hard", target_sha])
    if not ok:
        return False, err

    has_remote = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=path, capture_output=True, timeout=5, creationflags=_POPEN_FLAGS,
    ).returncode == 0
    branch_on_remote = False
    if has_remote:
        ls = subprocess.run(
            ["git", "ls-remote", "--heads", "origin", branch],
            cwd=path, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10,
            creationflags=_POPEN_FLAGS,
        )
        branch_on_remote = ls.returncode == 0 and bool(ls.stdout.strip())
    if branch_on_remote and force_push:
        # A force-push only rewrites *our own* history if the remote tip is already
        # contained in what we're about to push. If a teammate pushed commits we
        # never fetched, --force deletes them from the remote for everyone — and the
        # rollback below never fires, because the push itself succeeds.
        blocked, block_msg = _would_discard_remote_commits(path, branch, pre_reset_sha)
        if blocked:
            _run(path, ["git", "reset", "--hard", pre_reset_sha])
            return False, block_msg
        try:
            r = subprocess.run(
                ["git", "push", "--force", "origin", "--", branch],
                cwd=path, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
                creationflags=_POPEN_FLAGS,
            )
        except subprocess.TimeoutExpired:
            if pre_reset_sha:
                _run(path, ["git", "reset", "--hard", pre_reset_sha])
            return False, "Push timed out — local branch was rolled back."
        except OSError:
            # The rollback would need the folder that just disappeared, so there is
            # nothing truthful to promise about local state. Say only what is known.
            return False, ("This project's folder is no longer where the app left "
                           "it — it may have been moved, renamed, or is still "
                           "syncing. Nothing was uploaded.")
        if r.returncode != 0:
            combined = r.stderr.strip() or r.stdout.strip()
            if pre_reset_sha:
                roll_ok, _ = _run(path, ["git", "reset", "--hard", pre_reset_sha])
                if not roll_ok:
                    return False, f"Push failed and rollback failed — manual recovery needed: {combined}"
            if "GH006" in combined or "protected branch" in combined.lower():
                return False, (
                    f"'{branch}' is protected on GitHub — force-push rejected. "
                    f"Remove branch protection in GitHub → Settings → Branches to delete a snapshot."
                )
            return False, f"Remote push failed — local branch was rolled back: {combined}"
    return True, ""


def soft_revert_to(path: str, branch: str, tip_sha: str, parent_sha: str = "") -> tuple[bool, str]:
    target = parent_sha if parent_sha else f"{tip_sha}^"
    short  = parent_sha[:7] if parent_sha else "prev"
    msg    = f"reverted to {short}"

    try:
        cur = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                             cwd=path, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=5,
                             creationflags=_POPEN_FLAGS)
        current = cur.stdout.strip()
        if current == "HEAD":
            current = ""
    except Exception:
        current = ""
    if current != branch:
        ok, err = _run(path, ["git", "checkout", branch])
        if not ok:
            return False, err

    # Restore files from target commit into working tree.
    # Use read-tree --reset -u instead of "checkout <sha> -- ." because the latter
    # resolves "." against the current index — if the index is empty (e.g. the repo
    # was initialised on an empty directory) git raises "pathspec '.' did not match
    # any files known to git".  read-tree needs no pathspec, handles empty trees
    # gracefully, and also removes files not in the target (which checkout -- . misses).
    ok, err = _run(path, ["git", "read-tree", "--reset", "-u", target])
    if not ok:
        # Restore index to HEAD so the working tree is not left in a half-reset state.
        subprocess.run(["git", "reset", "HEAD"], cwd=path, capture_output=True,
                       timeout=10, creationflags=_POPEN_FLAGS)
        return False, err

    ok, err = _run(path, ["git", "add", "-A"])
    if not ok:
        subprocess.run(["git", "reset", "HEAD"], cwd=path, capture_output=True,
                       timeout=10, creationflags=_POPEN_FLAGS)
        return False, err

    ok, err = _run(path, ["git", "commit", "-m", msg])
    if not ok:
        subprocess.run(["git", "reset", "HEAD"], cwd=path, capture_output=True,
                       timeout=10, creationflags=_POPEN_FLAGS)
        if "nothing to commit" in err.lower():
            return False, (
                "Nothing to restore — the merged branch introduced no file changes, "
                "so this snapshot's content is identical to the previous one. "
                "On a protected branch, Delete Snapshot (which removes snapshots from "
                "the history) is blocked."
            )
        return False, err
    return True, ""
