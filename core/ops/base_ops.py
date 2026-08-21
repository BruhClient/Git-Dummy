from __future__ import annotations

import functools
import os
import subprocess
import sys

_POPEN_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

# Error sentinel for "the folder this repo lives in is gone".
#
# `subprocess.run(cwd=path)` raises NotADirectoryError — an OSError — when `path` no
# longer resolves to a directory, which happens routinely: the user renames the
# folder, moves it, or OneDrive/Dropbox unsyncs it while the app is open. Every
# function here documents that it never raises, and every one of them did, so the
# exception escaped into a worker thread and killed it.
#
# Deliberately *not* folded into "timed_out": the UI turns that into "Timed out.",
# which would send someone looking at their network for a missing folder.
REPO_MISSING = "repo_missing"

_commit_author: dict[str, str] = {}


def set_commit_author(name: str, email: str) -> None:
    global _commit_author
    _commit_author = {}
    if name:
        _commit_author["GIT_AUTHOR_NAME"]    = name
        _commit_author["GIT_COMMITTER_NAME"] = name
    if email:
        _commit_author["GIT_AUTHOR_EMAIL"]    = email
        _commit_author["GIT_COMMITTER_EMAIL"] = email


def clear_commit_author() -> None:
    global _commit_author
    _commit_author = {}


class _Failed:
    """
    Stands in for a `CompletedProcess` when the command could not run at all.

    Several functions here open with a bare `subprocess.run(...)` and read
    `.returncode` / `.stdout` / `.stderr` off the result. Wrapping each of those in
    its own try/except means repeating the caller's own "what do I return on
    failure?" answer at every site; handing back an object of the same shape lets the
    existing `if r.returncode != 0` branch do the work it already does.

    A pre-flight `os.path.isdir()` check would not be equivalent: the folder can go
    away between the check and the call, which is precisely what a syncing client
    does.
    """
    returncode = 1
    stdout = ""
    stderr = REPO_MISSING


def _never_raises(shape):
    """
    Backstop for functions with too many git calls to guard one at a time.

    `save_stash_as_commit` alone makes over twenty `subprocess.run` calls across its
    branches. Converting them individually is whack-a-mole — the sweep only ever
    reports the first one that blows up, and any call added later re-opens the hole.
    Guarding at the boundary covers the whole body, including future additions.

    `shape` takes the error string and returns the function's documented failure
    value, so each decorated function keeps its own return shape.

    The `os.path.isdir` check only chooses the *message*: a missing folder is by far
    the common case, but a full disk or a permission error is also an OSError and
    should not be reported as "your folder moved".
    """
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(path, *args, **kwargs):
            try:
                return fn(path, *args, **kwargs)
            except OSError as exc:
                return shape(REPO_MISSING if not os.path.isdir(path) else str(exc))
        return wrapper
    return deco


def _capture(path: str, cmd: list, timeout: int = 30):
    """`subprocess.run` with capture that never raises. Returns `_Failed` if it can't run."""
    try:
        return subprocess.run(
            cmd, cwd=path, capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return _Failed()


def _run(path: str, cmd: list, timeout: int = 30,
         env_extra: dict | None = None) -> tuple[bool, str]:
    """
    Run a git command with a timeout. Returns (ok, error_message).

    `env_extra` adds environment variables for this invocation only — used to pass
    credentials to git without writing them into the repo's config (see
    `github_ops._auth_env`).
    """
    try:
        overlay = {**_commit_author, **(env_extra or {})}
        env = ({**os.environ, **overlay} if overlay else None)
        r = subprocess.run(cmd, cwd=path, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", env=env,
                           creationflags=_POPEN_FLAGS)
        if r.returncode != 0:
            return False, r.stderr.strip() or r.stdout.strip()
        return True, ""
    except subprocess.TimeoutExpired:
        return False, "timed_out"
    except OSError:
        return False, REPO_MISSING


def has_uncommitted_changes(path: str) -> bool:
    try:
        r = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=_POPEN_FLAGS,
        )
        return bool(r.stdout.strip())
    except (subprocess.TimeoutExpired, OSError):
        return False


def checkout_commit(path: str, sha: str) -> tuple[bool, str]:
    try:
        r = subprocess.run(
            ["git", "checkout", sha],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=_POPEN_FLAGS,
        )
        return r.returncode == 0, r.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, "timed_out"
    except OSError:
        return False, REPO_MISSING


def checkout_branch(path: str, branch: str) -> tuple[bool, str]:
    try:
        r = subprocess.run(
            ["git", "checkout", branch],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=_POPEN_FLAGS,
        )
        return r.returncode == 0, r.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, "timed_out"
    except OSError:
        return False, REPO_MISSING


def current_branch(path: str) -> str:
    """Return the current branch name, or '' if in detached HEAD state."""
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, creationflags=_POPEN_FLAGS,
        )
        result = r.stdout.strip()
        return "" if result == "HEAD" else result
    except (subprocess.TimeoutExpired, OSError):
        return ""


def reset_hard(path: str) -> bool:
    """Reset index and working tree to HEAD, aborting any partial stash apply."""
    try:
        r = subprocess.run(
            ["git", "reset", "--hard", "HEAD"],
            cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=_POPEN_FLAGS,
        )
        return r.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def get_conflict_files(path: str) -> list:
    """Return list of files with unresolved merge conflicts (call before git merge --abort)."""
    try:
        r = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=path, capture_output=True, text=True, timeout=10,
            encoding="utf-8", errors="replace",
            creationflags=_POPEN_FLAGS,
        )
        return [f for f in r.stdout.strip().splitlines() if f]
    except Exception:
        return []


def parse_conflict_hunks(lines: list) -> tuple:
    """Parse *every* `<<<<<<<` / `=======` / `>>>>>>>` conflict region out of `lines`.

    Returns (hunks, full_lines). `full_lines` is `lines` with trailing newlines
    stripped — the caller needs it to rebuild the file around the hunks.
    Each hunk is a dict:

        ours / theirs   the two sides' content lines
        ours_start      1-based line number of the first "ours" line in the file
        theirs_start    1-based line number of the first "theirs" line in the file
        marker_start    0-based index of the "<<<<<<<" line in full_lines
        marker_end      0-based index of the ">>>>>>>" line in full_lines

    marker_start/marker_end bracket the whole region *including* the markers, so
    `full_lines[marker_start:marker_end + 1]` is exactly what a resolution replaces.

    diff3-style `|||||||` base sections are recognised and dropped — we only ever
    offer the two sides for resolution.

    Strips `\\r` as well as `\\n`: on a CRLF checkout the separator line is
    "=======\\r", which never equals "=======", and a `\\n`-only strip silently
    swallows the entire file into the "ours" side. Callers re-apply the file's own
    newline convention when writing the resolution back."""
    full = [line.rstrip("\r\n") for line in lines]
    hunks: list = []
    cur = None
    state = "normal"
    for idx, s in enumerate(full):
        if s.startswith("<<<<<<<"):
            state = "ours"
            cur = {"ours": [], "theirs": [],
                   "ours_start": idx + 2, "theirs_start": idx + 2,
                   "marker_start": idx, "marker_end": idx}
        elif state == "ours" and s.startswith("|||||||"):
            state = "base"
        elif s == "=======" and state in ("ours", "base"):
            state = "theirs"
            if cur is not None:
                cur["theirs_start"] = idx + 2
        elif s.startswith(">>>>>>>") and state == "theirs":
            if cur is not None:
                cur["marker_end"] = idx
                hunks.append(cur)
            cur, state = None, "normal"
        elif state == "ours" and cur is not None:
            cur["ours"].append(s)
        elif state == "theirs" and cur is not None:
            cur["theirs"].append(s)
        # "base" lines are dropped; "normal" lines are untouched context

    # Unterminated final region (truncated or hand-mangled file) — keep what we got
    # rather than silently reporting "no conflicts".
    if cur is not None and (cur["ours"] or cur["theirs"]):
        cur["marker_end"] = len(full) - 1
        hunks.append(cur)
    return hunks, full


def rebuild_resolved(full_lines: list, hunks: list, choices: dict,
                     eof_newline: bool = True) -> str:
    """Rebuild a conflicted file with each hunk replaced by its resolved text.

    `choices` maps hunk index -> resolved text for that region. A hunk with no
    entry keeps its "ours" side. An empty string deletes the region entirely.
    Replacements are applied back-to-front so earlier marker offsets stay valid."""
    out = list(full_lines)
    for i in range(len(hunks) - 1, -1, -1):
        h = hunks[i]
        text = choices.get(i)
        if text is None:
            replacement = list(h["ours"])
        elif text == "":
            replacement = []
        else:
            replacement = text.replace("\r\n", "\n").split("\n")
        out[h["marker_start"]:h["marker_end"] + 1] = replacement
    return "\n".join(out) + ("\n" if eof_newline else "")


def parse_conflict_markers(lines: list) -> tuple:
    """First-hunk view of `parse_conflict_hunks`, kept for callers that only ever
    preview one region — notably `check_pr_conflicts`, which reads the stdout of
    `git merge-file -p`.

    Returns (original_lines, orig_start, incoming_lines, inc_start)."""
    hunks, _full = parse_conflict_hunks(lines)
    if not hunks:
        return [], 1, [], 1
    h = hunks[0]
    return h["ours"], h["ours_start"], h["theirs"], h["theirs_start"]


def get_conflict_content(repo_path: str, file_path: str) -> tuple:
    """Parse conflict markers, return (original_lines, orig_start, incoming_lines, inc_start).
    Line numbers correspond to their actual position in the file."""
    abs_path = os.path.join(repo_path, file_path.replace("/", os.sep))
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return [], 1, [], 1
    return parse_conflict_markers(lines)


def write_resolved_file(repo_path: str, file_path: str, text: str) -> bool:
    """Write resolved conflict text back to a working-tree file.

    Preserves the file's existing newline convention — a CRLF checkout stays CRLF —
    so resolving a conflict never rewrites every line of the file as a side effect."""
    abs_path = os.path.join(repo_path, file_path.replace("/", os.sep))
    newline = "\n"
    try:
        with open(abs_path, "rb") as f:
            if b"\r\n" in f.read():
                newline = "\r\n"
    except Exception:
        pass
    try:
        parent = os.path.dirname(abs_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(abs_path, "w", encoding="utf-8", newline="") as f:
            f.write(text.replace("\r\n", "\n").replace("\n", newline))
        return True
    except Exception:
        return False


def get_conflict_hunks(repo_path: str, file_path: str) -> tuple:
    """Every conflict region in a working-tree file. Returns (hunks, full_lines).
    Must be called while the merge is still in progress — i.e. before `merge --abort`,
    while the markers are physically present in the file."""
    abs_path = os.path.join(repo_path, file_path.replace("/", os.sep))
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return [], []
    return parse_conflict_hunks(lines)
