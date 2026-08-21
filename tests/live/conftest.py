"""
Harness for the tests that talk to the real GitHub API.

Everything in `tests/` above this directory runs offline; `tests/conftest.py` says so
outright. These tests are the deliberate exception, and the whole point of them is
that the offline suite cannot do their job: every mocked GitHub payload in the suite
was written by hand, so it proves the app handles the response *we imagined*, not the
one GitHub sends. A green mock is not evidence.

Three rules this file enforces, in order of how much damage breaking them would do:

1. **Never run by accident.** The token comes from `GITDUMMY_LIVE_TOKEN` and there is
   deliberately no fallback to `~/.evogit_accounts.json`. A fallback would mean
   `pytest tests/` silently hits the network on the maintainer's machine and nowhere
   else — the exact works-on-my-box divergence `isolated_env` exists to prevent.
2. **Never touch the developer's own checkout.** Every test clones fresh into
   `tmp_path`. The repo at `C:/Users/travi/Desktop/Dev/test` may hold uncommitted work.
3. **Never leave litter on GitHub.** Everything created is prefixed `live-verify/`,
   torn down in a `finally`, and swept on the way *in* as well, so a hard kill in the
   middle of a run can't poison every later one.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

import pytest

from core.ops import github_api as gh
from live.helpers import FIXTURE_DIR, PREFIX


# ── credentials ───────────────────────────────────────────────────────────────

def _token_or_skip(var: str, why: str) -> str:
    tok = (os.environ.get(var) or "").strip()
    if not tok:
        pytest.skip(f"{var} not set — {why}")
    return tok


@pytest.fixture(scope="session")
def live_token() -> str:
    return _token_or_skip(
        "GITDUMMY_LIVE_TOKEN",
        "set it to a PAT with repo + read:user to run the live tests",
    )


@pytest.fixture(scope="session")
def live_token_2() -> str:
    """
    A second account's PAT.

    GitHub refuses to let one account approve its own pull request, fork its own
    repo, or invite itself, so these three paths cannot be exercised at all with a
    single token. Tests needing it *skip* rather than pass — an untested path must
    never be able to masquerade as a verified one.
    """
    return _token_or_skip(
        "GITDUMMY_LIVE_TOKEN_2",
        "the approve / invite / fork paths need a second GitHub account",
    )


@pytest.fixture(scope="session")
def live_repo() -> tuple[str, str]:
    """(owner, repo) to run against. Override with GITDUMMY_LIVE_REPO=owner/name."""
    spec = (os.environ.get("GITDUMMY_LIVE_REPO") or "BruhClient/test").strip()
    if "/" not in spec:
        pytest.skip(f"GITDUMMY_LIVE_REPO={spec!r} is not in owner/name form")
    owner, name = spec.split("/", 1)
    return owner, name


@pytest.fixture(scope="session")
def api_base(live_repo) -> str:
    owner, repo = live_repo
    return f"/repos/{owner}/{repo}"


@pytest.fixture(scope="session")
def clone_url(live_repo) -> str:
    owner, repo = live_repo
    return f"https://github.com/{owner}/{repo}.git"


# ── a throwaway clone ─────────────────────────────────────────────────────────

@pytest.fixture
def live_clone(tmp_path, clone_url) -> str:
    """
    A fresh clone of the test repo, in a temp dir that dies with the test.

    Cloned unauthenticated because the repo is public; pushes authenticate through
    the app's own `push_branch`, which sends an extraHeader rather than putting the
    token in the remote URL. That keeps the token out of `.git/config`, which is the
    leak an earlier tier closed — a test that re-introduced it here would be testing
    a code path the app does not use.
    """
    import subprocess
    from conftest import run_git      # tests/conftest.py, the offline helper

    dest = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", clone_url, str(dest)],
                   capture_output=True, text=True, timeout=180, check=True)
    path = str(dest)
    run_git(path, "config", "user.name", "Git Dummy Live Test")
    run_git(path, "config", "user.email", "live-test@example.invalid")
    run_git(path, "config", "commit.gpgsign", "false")
    return path


@pytest.fixture
def branch_name():
    """Unique, sweepable, and says what it was for."""
    def _make(purpose: str) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        return f"{PREFIX}{stamp}-{purpose}-{os.getpid()}"
    return _make


# ── cleanup ───────────────────────────────────────────────────────────────────

class _Artifacts:
    """Remembers what a test created so teardown can undo it."""

    def __init__(self, token: str, base: str):
        self._token = token
        self._base = base
        self.branches: list[str] = []
        self.prs: list[int] = []

    def branch(self, name: str) -> str:
        self.branches.append(name)
        return name

    def pr(self, number: int) -> int:
        self.prs.append(number)
        return number

    # -- teardown steps, each independently safe to call twice --

    def close_pr(self, number: int) -> None:
        gh.patch(f"{self._base}/pulls/{number}", self._token,
                 json={"state": "closed"}, timeout=30)

    def delete_branch(self, name: str) -> None:
        # 422 when the ref is already gone; we don't care either way.
        gh.request("DELETE", f"{self._base}/git/refs/heads/{name}", self._token,
                   timeout=30, ok_codes=(204,))

    def sweep(self) -> None:
        """PRs first: deleting a branch out from under an open PR leaves the PR in a
        confusing half-state on the web UI."""
        for number in list(self.prs):
            self.close_pr(number)
        for name in list(self.branches):
            self.delete_branch(name)
        self.prs.clear()
        self.branches.clear()


def _sweep_orphans(token: str, base: str) -> int:
    """
    Remove `live-verify/` leftovers from a previous run that died before teardown.

    Without this, one Ctrl-C leaves branches and open PRs on the repo forever, and
    every later run adds more. Returns how many things it removed so the caller can
    say so out loud rather than cleaning up silently.
    """
    removed = 0
    ok, _err, prs = gh.get(f"{base}/pulls", token,
                           params={"state": "open", "per_page": 100}, timeout=30)
    if ok and isinstance(prs, list):
        for pr in prs:
            head = ((pr or {}).get("head") or {}).get("ref", "")
            if head.startswith(PREFIX):
                gh.patch(f"{base}/pulls/{pr['number']}", token,
                         json={"state": "closed"}, timeout=30)
                removed += 1

    ok, _err, refs = gh.get(f"{base}/git/matching-refs/heads/{PREFIX}", token,
                            timeout=30)
    if ok and isinstance(refs, list):
        for ref in refs:
            name = (ref or {}).get("ref", "").replace("refs/heads/", "", 1)
            if name.startswith(PREFIX):
                gh.request("DELETE", f"{base}/git/refs/heads/{name}", token,
                           timeout=30, ok_codes=(204,))
                removed += 1
    return removed


@pytest.fixture
def artifacts(live_token, api_base):
    """
    Per-test bookkeeping, torn down even when the test fails.

    Function-scoped on purpose: a session-scoped tracker would hold every branch open
    until the whole run finished, so one hanging test would strand all of them.
    """
    a = _Artifacts(live_token, api_base)
    try:
        yield a
    finally:
        a.sweep()


@pytest.fixture(scope="session", autouse=True)
def _orphan_sweep():
    """
    Clear leftovers before the first live test, and once more at the end.

    Autouse but self-disabling: with no token in the environment — the default — this
    returns immediately and touches nothing.
    """
    token = (os.environ.get("GITDUMMY_LIVE_TOKEN") or "").strip()
    spec = (os.environ.get("GITDUMMY_LIVE_REPO") or "BruhClient/test").strip()
    if not token or "/" not in spec:
        yield
        return
    base = f"/repos/{spec}"
    n = _sweep_orphans(token, base)
    if n:
        print(f"[live] swept {n} orphaned {PREFIX}* artifact(s) from a previous run")
    yield
    _sweep_orphans(token, base)


# ── recording real payloads ───────────────────────────────────────────────────
#
# The lasting product of a live run. Once a real response is on disk, the offline
# suite can replay it, so the mocks stop being assumptions and start being evidence.

@pytest.fixture(scope="session")
def record():
    """
    `record("name", payload)` — saves a scrubbed payload when GITDUMMY_RECORD=1.

    Off by default so an ordinary live run leaves the working tree alone; recording
    is a deliberate act that produces a reviewable diff.
    """
    enabled = os.environ.get("GITDUMMY_RECORD") == "1"

    def _save(name: str, payload) -> None:
        if not enabled:
            return
        assert re.fullmatch(r"[a-z0-9_]+", name), f"bad fixture name {name!r}"
        os.makedirs(FIXTURE_DIR, exist_ok=True)
        blob = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        # Belt and braces: a token must never reach the repo, even if a scrubber is
        # later widened to keep a field that happens to embed one.
        assert "ghp_" not in blob and "github_pat_" not in blob, \
            f"refusing to write {name}: looks like it contains a token"
        with open(os.path.join(FIXTURE_DIR, f"{name}.json"), "w",
                  encoding="utf-8") as fh:
            fh.write(blob)

    return _save
