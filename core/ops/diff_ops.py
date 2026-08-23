from __future__ import annotations

import os
import subprocess

from .base_ops import _POPEN_FLAGS, _capture


def _parse_patch_to_diff_by_path(patch_stdout: str) -> dict[str, list]:
    """Parse unified-diff patch text into {file path: [(kind, text), ...]}."""
    diff_by_path: dict[str, list] = {}
    current: list = []
    current_path = ""
    # A deletion's header is `--- a/<path>` / `+++ /dev/null`: there is no `b/` side
    # to read the name from, so keying only off `+++ b/` left current_path empty and
    # every removed line was dropped. The panel then drew a file marked "deleted"
    # with an empty diff underneath it.
    old_path = ""
    for line in (patch_stdout or "").splitlines():
        if line.startswith("diff --git "):
            if current_path:
                diff_by_path[current_path] = current
            current = []
            current_path = ""
            old_path = ""
        elif line.startswith("+++ b/"):
            current_path = line[6:]
        elif line.startswith("--- a/"):
            old_path = line[6:]
        elif line.startswith("+++ /dev/null"):
            current_path = old_path          # deletion — name it by its old path
        elif line.startswith("--- /dev/null"):
            old_path = ""                    # addition — no old side to fall back to
        elif current_path:
            if line.startswith("+") and not line.startswith("+++"):
                current.append(("added",   line[1:]))
            elif line.startswith("-") and not line.startswith("---"):
                current.append(("removed", line[1:]))
            elif line.startswith("@@"):
                current.append(("hunk",    line))
            elif line.startswith(" "):
                current.append(("context", line[1:]))
    if current_path:
        diff_by_path[current_path] = current
    return diff_by_path


def get_stash_diff_files(path: str, stash_ref: str) -> list[dict]:
    """Return per-file diff info for a stash, in the same format as commit_files."""
    r     = _capture(path, ["git", "show", "--format=", "--numstat", stash_ref])
    patch = _capture(path, ["git", "stash", "show", "-p", stash_ref])

    # Build a map of file path → diff lines from the patch
    diff_by_path = _parse_patch_to_diff_by_path(patch.stdout)

    result = []
    for line in r.stdout.strip().splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        ins_s, dels_s, fpath = parts[0], parts[1], parts[2]
        is_binary = ins_s == "-"
        try:
            ins  = int(ins_s)  if not is_binary else 0
            dels = int(dels_s) if not is_binary else 0
        except ValueError:
            ins = dels = 0
        lines = diff_by_path.get(fpath, [])
        result.append({
            "path":       fpath,
            "name":       fpath.split("/")[-1],
            "status":     "modified",
            "insertions": ins,
            "deletions":  dels,
            "is_binary":  is_binary,
            "lines":      lines,
        })
    return result


def get_working_dir_diff_files(path: str) -> list[dict]:
    """Return per-file diff info for the current dirty working directory (staged + unstaged)."""
    r     = _capture(path, ["git", "diff", "HEAD", "--numstat"])
    patch = _capture(path, ["git", "diff", "HEAD"])

    diff_by_path = _parse_patch_to_diff_by_path(patch.stdout)

    result = []
    seen_paths: set[str] = set()

    for line in (r.stdout or "").strip().splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        ins_s, dels_s, fpath = parts[0], parts[1], parts[2]
        is_binary = ins_s == "-"
        try:
            ins  = int(ins_s)  if not is_binary else 0
            dels = int(dels_s) if not is_binary else 0
        except ValueError:
            ins = dels = 0
        # numstat alone can't distinguish "file deleted" from "only lines
        # removed" (both show dels > 0, ins == 0) — check the working tree.
        abs_path = os.path.join(path, fpath.replace("/", os.sep))
        status = "deleted" if (dels > 0 and ins == 0 and not os.path.exists(abs_path)) else "modified"
        result.append({
            "path":       fpath,
            "name":       fpath.split("/")[-1],
            "status":     status,
            "insertions": ins,
            "deletions":  dels,
            "is_binary":  is_binary,
            "lines":      diff_by_path.get(fpath, []),
        })
        seen_paths.add(fpath)

    # Include untracked (new) files that git diff HEAD misses entirely
    untracked = _capture(path, ["git", "ls-files", "--others", "--exclude-standard"])
    for fpath in untracked.stdout.strip().splitlines():
        fpath = fpath.strip()
        if not fpath or fpath in seen_paths:
            continue
        abs_path = os.path.join(path, fpath.replace("/", os.sep))
        lines: list = []
        ins = 0
        is_binary = False
        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                for i, raw in enumerate(f):
                    if i >= 500:
                        break
                    lines.append(("added", raw.rstrip("\n")))
                    ins += 1
        except Exception:
            is_binary = True
        result.append({
            "path":       fpath,
            "name":       fpath.split("/")[-1],
            "status":     "added",
            "insertions": ins,
            "deletions":  0,
            "is_binary":  is_binary,
            "lines":      lines,
        })

    return result
