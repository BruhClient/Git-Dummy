from __future__ import annotations

import fnmatch
import os
import subprocess

from .base_ops import _run, get_conflict_files, _POPEN_FLAGS


# Files whose *name* says they hold a credential. Extends the four the ignore
# template already lists (see ignore_templates.UNIVERSAL) with the ones a beginner
# actually trips over.
#
# Name matching only — nothing here opens a file. That misses an API key pasted
# into config.py, but it never cries wolf, and a warning that fires on innocent
# files trains the user to click straight through the one that matters.
RISKY_PATTERNS = (
    ".env", ".env.*",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "credentials.json", "service-account*.json", "serviceaccount*.json",
    ".npmrc", ".pypirc", ".netrc",
    "secrets.yml", "secrets.yaml", "secrets.json",
)

# Checked before RISKY_PATTERNS. These exist to be committed — they are the
# template a teammate copies to make their own .env — so flagging them would be
# wrong every single time.
SAFE_PATTERNS = (
    ".env.example", ".env.sample", ".env.template", ".env.defaults",
    "*.pub",
)


def _is_risky(rel_path: str) -> bool:
    """Does this path look like a credential file? Judged on the file name alone."""
    name = os.path.basename(rel_path).lower()
    if any(fnmatch.fnmatch(name, p) for p in SAFE_PATTERNS):
        return False
    return any(fnmatch.fnmatch(name, p) for p in RISKY_PATTERNS)


def _file_state(path: str, rel_path: str) -> str:
    """Where this file stands with git: "untracked", "tracked", or "published".

    The three need different advice and only one of them has a real fix:

      untracked  .gitignore alone genuinely keeps it out
      tracked    .gitignore does nothing on its own — git keeps committing a file
                 it already tracks — so it also has to be untracked
      published  it is on GitHub already; nothing done here can un-see it, and the
                 only honest advice is to change the credential it holds
    """
    try:
        tracked = subprocess.run(
            ["git", "ls-files", "--", rel_path],
            cwd=path, capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        if not (tracked.stdout or "").strip():
            return "untracked"
        pushed = subprocess.run(
            ["git", "rev-list", "--remotes=origin", "--max-count=1", "--", rel_path],
            cwd=path, capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        return "published" if (pushed.stdout or "").strip() else "tracked"
    except Exception:
        # Fail towards the louder warning: claiming a secret is merely "untracked"
        # when we couldn't check is the one error that costs the user something.
        return "tracked"


def risky_files(path: str, only=None) -> list:
    """Credential-looking files in the working tree. Returns [(relpath, state)].

    The Save gate. Uses `git status --porcelain`, which already honours .gitignore,
    so a file the user has protected never warns again.

    `only` is the file subset chosen in the changes panel (None means "all of them"),
    so the warning describes what is actually about to be saved."""
    out: list = []
    try:
        r = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=path, capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        wanted = None if only is None else {p.replace("\\", "/") for p in only}
        seen = set()
        for line in r.stdout.splitlines():
            if len(line) < 4:
                continue
            status, rel = line[:2], line[3:].strip().strip('"')
            if " -> " in rel:            # rename: only the destination exists
                rel = rel.split(" -> ", 1)[1]
            if not rel or rel in seen or status.startswith("D"):
                continue
            seen.add(rel)
            if wanted is not None and rel.replace("\\", "/") not in wanted:
                continue
            if _is_risky(rel):
                out.append((rel, _file_state(path, rel)))
    except Exception:
        return []
    return sorted(out)


def unpublished_risky_files(path: str, branch: str = "") -> list:
    """Credential-looking files this push would expose. Returns [(relpath, state)].

    The Upload gate, and the only one that catches a secret committed before this
    check existed — by an older build, or by `git` on the command line. Reads the
    tracked file list rather than the working tree, because a file committed last
    week shows up in neither `git status` nor the changes panel."""
    out: list = []
    try:
        r = subprocess.run(
            ["git", "ls-files"],
            cwd=path, capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        for rel in (r.stdout or "").splitlines():
            rel = rel.strip().strip('"')
            if not rel or not _is_risky(rel):
                continue
            state = _file_state(path, rel)
            if state != "published":     # already public — this push doesn't change that
                out.append((rel, state))
    except Exception:
        return []
    return sorted(out)


def protect_files(path: str, rel_paths) -> tuple[bool, str]:
    """Stop git uploading these files, and stop it tracking the ones it already does.

    Two steps, and the second is the one that matters: adding a path to .gitignore
    does *nothing* for a file git has already committed — it keeps tracking it, and
    every later save keeps including it. `git rm --cached` unstages it while leaving
    the user's copy on disk untouched.

    Only ever called because the user pressed the button, never on its own."""
    rels = [p.replace("\\", "/") for p in (rel_paths or []) if p]
    if not rels:
        return True, ""

    ignore_path = os.path.join(path, ".gitignore")
    try:
        existing: list = []
        if os.path.exists(ignore_path):
            with open(ignore_path, "r", encoding="utf-8", errors="replace") as f:
                existing = [ln.strip() for ln in f.read().splitlines()]

        new = [r for r in rels if r not in existing]
        if new:
            # Keep the user's own file intact: append, never rewrite.
            needs_nl = bool(existing) and bool(existing[-1])
            with open(ignore_path, "a", encoding="utf-8", newline="\n") as f:
                if needs_nl:
                    f.write("\n")
                f.write("# Added by Git Dummy — keep private files out of this project\n")
                for r in new:
                    f.write(r + "\n")
    except Exception as e:
        return False, str(e)

    for rel in rels:
        try:
            tracked = subprocess.run(
                ["git", "ls-files", "--", rel],
                cwd=path, capture_output=True, text=True, timeout=15,
                encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
            )
            if (tracked.stdout or "").strip():
                ok, err = _run(path, ["git", "rm", "--cached", "-q", "--", rel])
                if not ok:
                    return False, err
        except Exception as e:
            return False, str(e)

    return True, ""


def scaffold_repo_hygiene(path: str) -> list:
    """Create `.gitignore` and `.gitattributes` if the folder has none.

    Runs *before* the first `git add .` so build output, virtualenvs and `.env`
    never enter history in the first place. Returns the names of files created
    (possibly empty) so the UI can tell the user what it did. Never raises — a
    failure here must not block tracking the project."""
    created: list = []
    try:
        from .ignore_templates import detect_stack, GITATTRIBUTES

        ignore_path = os.path.join(path, ".gitignore")
        if not os.path.exists(ignore_path):
            _label, body = detect_stack(path)
            with open(ignore_path, "w", encoding="utf-8", newline="\n") as f:
                f.write(body)
            created.append(".gitignore")

        attrs_path = os.path.join(path, ".gitattributes")
        if not os.path.exists(attrs_path):
            with open(attrs_path, "w", encoding="utf-8", newline="\n") as f:
                f.write(GITATTRIBUTES)
            created.append(".gitattributes")
    except Exception:
        pass
    return created


def oversized_files(path: str, limit_mb: int = 50) -> list:
    """Files staged-or-untracked that exceed `limit_mb`. Returns [(relpath, bytes)].

    GitHub warns above 50 MB and hard-rejects above 100 MB, and a rejected push
    surfaces in this app as a generic "couldn't push" — so it is worth catching
    before the commit rather than after. Uses `git status --porcelain`, which
    already honours .gitignore, so ignored build output is never reported."""
    out: list = []
    try:
        r = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=path, capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        limit = limit_mb * 1024 * 1024
        seen = set()
        for line in r.stdout.splitlines():
            if len(line) < 4:
                continue
            status, rel = line[:2], line[3:].strip().strip('"')
            if " -> " in rel:            # rename: only the destination exists
                rel = rel.split(" -> ", 1)[1]
            if not rel or rel in seen or status.startswith("D"):
                continue
            seen.add(rel)
            abs_p = os.path.join(path, rel.replace("/", os.sep))
            try:
                if os.path.isfile(abs_p):
                    size = os.path.getsize(abs_p)
                    if size > limit:
                        out.append((rel, size))
            except OSError:
                continue
    except Exception:
        return []
    return sorted(out, key=lambda t: -t[1])


def init_repo(path: str, user_name: str = "", user_email: str = "") -> tuple[bool, str]:
    try:
        ok, err = _run(path, ["git", "init", "-b", "main"])
        if not ok:
            # git < 2.28 does not support -b; init then manually point HEAD at main.
            ok, err = _run(path, ["git", "init"])
            if not ok:
                return False, err
            _run(path, ["git", "symbolic-ref", "HEAD", "refs/heads/main"])

        # Set identity from the logged-in user; fall back only if nothing provided
        _run(path, ["git", "config", "user.name",  user_name  or "User"])
        _run(path, ["git", "config", "user.email", user_email or "user@evogit.local"])

        # Must precede `git add .` — otherwise venv/, __pycache__/ and .env are
        # already in the first commit and the only way out is a force-push.
        scaffold_repo_hygiene(path)

        _run(path, ["git", "add", "."])
        return _run(path, ["git", "commit", "--allow-empty", "-m", "Initial commit"])
    except Exception as e:
        return False, str(e)


def make_first_commit(path: str) -> tuple[bool, str]:
    scaffold_repo_hygiene(path)
    _run(path, ["git", "add", "."])
    return _run(path, ["git", "commit", "--allow-empty", "-m", "Initial commit"])


def clone_repo(url: str, dest_parent: str) -> tuple[bool, str, str]:
    """Clone url into dest_parent/<repo-name>. Returns (ok, error, cloned_path)."""
    try:
        name = url.rstrip("/").removesuffix(".git").split("/")[-1]
        dest = os.path.join(dest_parent, name)
        r = subprocess.run(
            ["git", "clone", url, dest],
            capture_output=True, text=True, timeout=120,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        if r.returncode != 0:
            return False, r.stderr.strip(), ""
        return True, "", dest
    except Exception as e:
        return False, str(e), ""


def pull_ff(path: str, branch: str) -> tuple[bool, str, bool]:
    """Fast-forward a local branch to its remote without needing to check it out."""
    old_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=5, creationflags=_POPEN_FLAGS,
    ).stdout.strip()
    current = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=5, creationflags=_POPEN_FLAGS,
    ).stdout.strip()
    if current == branch:
        ok, err = _run(path, ["git", "pull", "--ff-only", "origin", branch], timeout=30)
    else:
        ok, err = _run(path, ["git", "fetch", "origin", f"{branch}:{branch}"], timeout=30)
    stash_conflict = False
    if ok and old_head:
        from .stash_ops import migrate_stash_after_pull
        _, reason = migrate_stash_after_pull(path, old_head)
        stash_conflict = reason == "conflict"
    return ok, err, stash_conflict


def pull_stash_apply(path: str, branch: str) -> tuple[bool, str]:
    """Stash changes (including untracked files), fast-forward to remote, re-apply stash."""
    old_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=5, creationflags=_POPEN_FLAGS,
    ).stdout.strip()
    ok, err = _run(path, ["git", "stash", "--include-untracked"])
    if not ok:
        return False, err
    ok, err = _run(path, ["git", "fetch", "origin"])
    if not ok:
        # Restore stash before returning — user's changes must not be lost.
        subprocess.run(["git", "stash", "pop"], cwd=path, capture_output=True,
                       timeout=30, creationflags=_POPEN_FLAGS)
        return False, err
    ok, err = _run(path, ["git", "reset", "--hard", f"origin/{branch}"])
    if not ok:
        subprocess.run(["git", "stash", "pop"], cwd=path, capture_output=True,
                       timeout=30, creationflags=_POPEN_FLAGS)
        return False, err
    r = subprocess.run(["git", "stash", "pop"],
                       cwd=path, capture_output=True, text=True, timeout=30,
                       encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS)
    if r.returncode != 0:
        # Pop conflicted — reset working tree cleanly; stash entry is preserved.
        subprocess.run(["git", "reset", "--hard", "HEAD"],
                       cwd=path, capture_output=True, text=True, timeout=10,
                       encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS)
        return False, "stash_conflict"
    if old_head:
        from .stash_ops import migrate_stash_after_pull
        migrate_stash_after_pull(path, old_head)
    return True, ""


def pull_save_merge(path: str, branch: str) -> tuple[bool, str, list]:
    """Commit unsaved changes then merge remote into local."""
    _run(path, ["git", "add", "-A"])
    # Only commit when there are actual staged changes; nothing-to-commit is not an error.
    status_r = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=path, capture_output=True, text=True, timeout=5,
        encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
    )
    if status_r.stdout.strip():
        ok, err = _run(path, ["git", "commit", "-m", "saved changes before pull"])
        if not ok:
            return False, err, []
    ok, err = _run(path, ["git", "fetch", "origin"])
    if not ok:
        return False, err, []
    ok3, err3 = _run(path, ["git", "merge", f"origin/{branch}"])
    if not ok3:
        conflict_files = get_conflict_files(path)
        subprocess.run(["git", "merge", "--abort"],
                       cwd=path, capture_output=True, text=True, timeout=10,
                       encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS)
        if "conflict" in err3.lower() or "CONFLICT" in err3:
            return False, "merge_conflict", conflict_files
        return False, err3, []
    return True, "", []


def pull_discard(path: str, branch: str) -> tuple[bool, str]:
    """Discard all local changes and fast-forward to remote."""
    for cmd in (["git", "reset", "--hard", "HEAD"],
                ["git", "clean", "-fd"],
                ["git", "fetch", "origin"],
                ["git", "reset", "--hard", f"origin/{branch}"]):
        ok, err = _run(path, cmd)
        if not ok:
            return False, err
    return True, ""
