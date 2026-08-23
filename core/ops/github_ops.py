from __future__ import annotations

import base64
import os
import re
import subprocess

from .base_ops import _run, _POPEN_FLAGS, REPO_MISSING
from . import github_api as _api


# ── Credentials ───────────────────────────────────────────────────────────────
#
# These used to be written into the repo's own .git/config as
# `http.<url>.extraHeader = Authorization: Basic <base64(login:token)>`.
# base64 is not encryption, nothing ever unset the key, and .git/config lives
# outside $HOME — so the token survived logout and got copied by any backup or
# `cp -r` of the project folder.  Now the header is passed per invocation.

_GIT_CONFIG_ENV_MIN = (2, 31)   # GIT_CONFIG_COUNT support


def _git_version() -> tuple:
    try:
        r = subprocess.run(["git", "--version"], capture_output=True, text=True,
                           timeout=10, encoding="utf-8", errors="replace",
                           creationflags=_POPEN_FLAGS)
        m = re.search(r"(\d+)\.(\d+)", r.stdout or "")
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    except Exception:
        return (0, 0)


def _auth_header(username: str, token: str) -> str:
    b64 = base64.b64encode(f"{username}:{token}".encode()).decode()
    return f"Authorization: Basic {b64}"


def _auth_env(url: str, username: str, token: str) -> dict:
    """
    Environment that hands git the auth header for one command.

    Preferred over `git -c http.<url>.extraHeader=...` because `-c` puts the
    credential in the process command line, where any other local process can
    read it; environment variables are not exposed the same way.
    Returns {} when we can't use it, in which case callers fall back to `-c`.
    """
    if not (url and username and token) or _git_version() < _GIT_CONFIG_ENV_MIN:
        return {}
    return {
        "GIT_CONFIG_COUNT":   "2",
        "GIT_CONFIG_KEY_0":   f"http.{url}.extraHeader",
        "GIT_CONFIG_VALUE_0": _auth_header(username, token),
        # Stop the OS credential helper from prompting or double-sending.
        "GIT_CONFIG_KEY_1":   "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_1": "",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _auth_args(url: str, username: str, token: str) -> list:
    """Fallback for git < 2.31, which has no GIT_CONFIG_COUNT."""
    if not (url and username and token):
        return []
    return [
        "-c", f"http.{url}.extraHeader={_auth_header(username, token)}",
        "-c", "credential.https://github.com.helper=",
    ]


def origin_url(path: str) -> str:
    """The URL git will really contact for `origin`, verbatim.

    Deliberately *not* `GitTracker.remote_url()`, which looks equivalent but is a
    display value: it rewrites SSH to HTTPS and strips the `.git` suffix. Feeding a
    normalised URL to `_auth_env` silently disables authentication, because git
    matches `http.<url>.*` config against the URL it actually requests and a path
    matches only exactly, or as a prefix ending at a `/`. Config registered for
    `https://github.com/o/r` therefore does not apply to a push to
    `https://github.com/o/r.git` — which is the URL both `git clone` and the GitHub
    API's `clone_url` hand out, i.e. very nearly every repo. With the header
    dropped, the credential helper disabled and prompts suppressed, the push failed
    with no credentials at all and the UI called it a connection problem.

    Returns "" when origin can't be read; callers fall back to what they were given.
    """
    try:
        r = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=path, capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def purge_stored_credentials(path: str) -> tuple[bool, str]:
    """
    Remove any auth headers earlier versions wrote into this repo's config.

    Called on push and on sign-out so a token can't outlive the account it
    belonged to.  A repo with nothing to purge is a no-op success.
    """
    try:
        r = subprocess.run(
            ["git", "config", "--local", "--name-only",
             "--get-regexp", r"^http\..*\.extraheader$"],
            cwd=path, capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
    except Exception as e:
        return False, str(e)

    keys = [k.strip() for k in (r.stdout or "").split("\n") if k.strip()]
    for key in keys:
        subprocess.run(
            ["git", "config", "--local", "--unset-all", key],
            cwd=path, capture_output=True, timeout=15, creationflags=_POPEN_FLAGS,
        )
    return True, ""


def parse_github_owner_repo(url: str) -> "tuple[str, str] | None":
    """Extract (owner, repo) from a GitHub remote URL, or None if it doesn't match."""
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", url or "")
    if not m:
        return None
    return m.group(1), m.group(2)


def create_github_repo(name: str, private: bool, token: str) -> tuple[bool, str, str]:
    """Returns (success, error, clone_url)."""
    ok, err, body = _api.post(
        "/user/repos", token,
        json={"name": name, "private": private, "auto_init": False},
        ok_codes=(201,),
    )
    if not ok:
        return False, err, ""
    return True, "", (body or {}).get("clone_url", "")


def push_branch(
    path: str,
    branch: str,
    username: str = "",
    token: str = "",
    remote_url: str = "",
) -> tuple[bool, str]:
    # Clear anything a previous version persisted here before authenticating, so
    # an old token belonging to a signed-out account can't be the one git uses.
    purge_stored_credentials(path)

    # Authenticate against the URL git will really contact. `remote_url` reaches us
    # from GitTracker.remote_url(), which strips `.git` for display — see origin_url
    # for why that made every upload fail. The argument is kept only as a fallback
    # for the odd case where origin can't be read.
    auth_url  = origin_url(path) or remote_url
    env_extra = _auth_env(auth_url, username, token)
    pre_args  = [] if env_extra else _auth_args(auth_url, username, token)
    env = {**os.environ, **env_extra} if env_extra else None

    try:
        r = subprocess.run(
            ["git", *pre_args, "push", "-u", "origin", "--", branch],
            cwd=path, capture_output=True, text=True, timeout=60,
            encoding="utf-8", errors="replace", env=env,
            creationflags=_POPEN_FLAGS,
        )
    except subprocess.TimeoutExpired:
        return False, "timed_out"
    except OSError:
        return False, REPO_MISSING
    if r.returncode == 0:
        return True, ""

    # git puts [rejected] / non-fast-forward in stdout; errors in stderr
    combined = (r.stdout + r.stderr).lower()

    if "non-fast-forward" in combined or "rejected" in combined:
        return False, "behind_remote"

    return False, r.stderr.strip() or r.stdout.strip()


def push_to_github(
    path: str,
    clone_url: str,
    username: str,
    token: str,
    user_name: str = "",
    user_email: str = "",
) -> tuple[bool, str]:
    """
    Stages everything, makes an initial commit if needed, adds remote, pushes.
    Returns (success, error).
    """
    try:
        def run(*args, timeout=30):
            ok, err = _run(path, list(args), timeout=timeout)
            if not ok:
                raise RuntimeError(err)

        _run(path, ["git", "config", "user.name",  user_name  or username or "User"], timeout=15)
        _run(path, ["git", "config", "user.email", user_email or "user@evogit.local"], timeout=15)

        # Stage and commit if no commits yet
        try:
            log = subprocess.run(
                ["git", "log", "--oneline", "-1"],
                cwd=path, capture_output=True, timeout=15, creationflags=_POPEN_FLAGS,
            )
            has_commit = log.returncode == 0 and bool(log.stdout.strip())
        except (subprocess.TimeoutExpired, OSError):
            has_commit = False
        if not has_commit:
            run("git", "add", ".")
            run("git", "commit", "--allow-empty", "-m", "Initial commit")

        # Add remote with the clean URL — the token never appears in the remote URL
        # or in `git remote -v` output.
        _run(path, ["git", "remote", "remove", "origin"], timeout=15)
        run("git", "remote", "add", "origin", clone_url)

        # Authenticate for this push only. Earlier versions persisted the header in
        # .git/config, where it outlived the account it belonged to.
        purge_stored_credentials(path)
        env_extra = _auth_env(clone_url, username, token)
        pre_args  = [] if env_extra else _auth_args(clone_url, username, token)

        ok_push, err_push = _run(
            path, ["git", *pre_args, "push", "-u", "origin", "HEAD"],
            timeout=60, env_extra=env_extra,
        )
        if not ok_push:
            raise RuntimeError(err_push)

        return True, ""
    except RuntimeError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)


def fork_repo(path: str, token: str, login: str) -> tuple[bool, str]:
    """
    Fork the origin repo to the user's account and point `origin` at the fork.

    The original URL is kept as an `upstream` remote.  Overwriting it outright
    severed the link to the project being contributed to, so there was no way to
    pull in the changes made there after forking.
    """
    try:
        r = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=path, capture_output=True, text=True,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        original_url = r.stdout.strip()
        parsed = parse_github_owner_repo(original_url)
        if not parsed:
            return False, "Could not parse remote URL."
        owner, repo = parsed

        ok, err, body = _api.post(f"/repos/{owner}/{repo}/forks", token,
                                  timeout=30, ok_codes=(200, 202))
        if not ok:
            return False, err

        fork_url = (body or {}).get("clone_url", "")
        if not fork_url:
            return False, "Fork created but no clone URL returned."

        subprocess.run(
            ["git", "remote", "set-url", "origin", fork_url],
            cwd=path, capture_output=True, creationflags=_POPEN_FLAGS,
        )
        # Keep a way back to the project this was forked from.
        if original_url and original_url != fork_url:
            _run(path, ["git", "remote", "remove", "upstream"], timeout=15)
            _run(path, ["git", "remote", "add", "upstream", original_url], timeout=15)
        return True, fork_url
    except Exception as e:
        return False, str(e)


def upstream_url(path: str) -> str:
    """The URL of the project this repo was forked from, or "" if there isn't one."""
    try:
        r = subprocess.run(
            ["git", "remote", "get-url", "upstream"],
            cwd=path, capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def pull_from_upstream(path: str, branch: str = "") -> tuple[bool, str]:
    """
    Fast-forward `branch` to whatever the original project has now.

    Only ever fast-forwards: if the fork has its own commits the histories have
    diverged, and silently creating a merge commit here would surprise the user.
    """
    if not upstream_url(path):
        return False, "This project wasn't forked from anywhere."

    if not branch:
        r = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=path, capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        branch = (r.stdout or "").strip()
    if not branch or branch == "HEAD":
        return False, "You're not on a branch right now."

    ok, err = _run(path, ["git", "fetch", "upstream", branch], timeout=60)
    if not ok:
        return False, err

    ok2, err2 = _run(path, ["git", "merge", "--ff-only", f"upstream/{branch}"],
                     timeout=30)
    if not ok2:
        return False, ("Your copy has changes the original doesn't, so they can't be "
                       "combined automatically." if "not possible" in (err2 or "").lower()
                       or "diverg" in (err2 or "").lower() else err2)
    return True, ""


def invite_collaborator(path: str, username: str, token: str,
                        permission: str = "push") -> tuple[bool, str]:
    """
    Invite someone to this repo.  Returns (ok, message).

    GitHub answers 201 with an invitation, or 204 when they already have access.
    """
    username = (username or "").strip().lstrip("@")
    if not username:
        return False, "Enter a GitHub username."

    try:
        r = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=path, capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace", creationflags=_POPEN_FLAGS,
        )
        parsed = parse_github_owner_repo(r.stdout.strip())
    except Exception as e:
        return False, str(e)
    if not parsed:
        return False, "This project isn't connected to GitHub."
    owner, repo = parsed

    ok, err, body = _api.put(
        f"/repos/{owner}/{repo}/collaborators/{username}", token,
        json={"permission": permission}, ok_codes=(201, 204),
    )
    if not ok:
        return False, err
    if body:
        return True, f"Invited @{username} — they'll get an email from GitHub."
    return True, f"@{username} already has access to this project."
