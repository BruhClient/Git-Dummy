"""
Shared fixtures.

Everything git-related runs against real throwaway repositories rather than mocks.
That is deliberate: the bugs this suite exists to catch were all things a mock would
have papered over — CRLF line endings, which stream git writes a rejection to, whether
a ref actually resolves. A mocked `subprocess` would have passed against every one of
those bugs.

No test touches the network, and HOME is redirected so a run can't read or write the
developer's real accounts file, git config, or caches.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def run_git(cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    if check and r.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed in {cwd} (exit {r.returncode})\n"
            f"stdout: {r.stdout}\nstderr: {r.stderr}"
        )
    return r


def commit_file(repo: str, name: str, content: str, message: str = "") -> str:
    """Write, stage and commit a file. Returns the new commit SHA."""
    abs_path = os.path.join(repo, name.replace("/", os.sep))
    os.makedirs(os.path.dirname(abs_path) or repo, exist_ok=True)
    with open(abs_path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", message or f"add {name}")
    return run_git(repo, "rev-parse", "HEAD").stdout.strip()


def _configure(repo: str, name: str = "Dev", email: str = "dev@example.com"):
    run_git(repo, "config", "user.name", name)
    run_git(repo, "config", "user.email", email)
    run_git(repo, "config", "commit.gpgsign", "false")


@pytest.fixture(autouse=True)
def isolated_env(tmp_path_factory, monkeypatch):
    """
    Keep every test out of the developer's real environment.

    GIT_CONFIG_GLOBAL/SYSTEM matter as much as HOME here: without them git still
    reads ~/.gitconfig, so a developer with core.autocrlf=true would get different
    results from CI for the line-ending tests.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(home / "gitconfig-system"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # A test in *this* directory that reaches the network is a bug in the test.
    # `tests/live/` is the one deliberate exception: those are marked `live`,
    # excluded by pytest.ini's default `-m "not live"`, and skip without a token.
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_ASKPASS", "")
    return str(home)


@pytest.fixture
def tmp_repo(tmp_path) -> str:
    """An initialised repo on branch `main` with a single commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    path = str(repo)
    run_git(path, "init", "-q", "-b", "main")
    _configure(path)
    commit_file(path, "README.md", "hello\n", "initial commit")
    return path


@pytest.fixture
def empty_dir(tmp_path) -> str:
    """A folder that is not a git repo."""
    d = tmp_path / "plain"
    d.mkdir()
    return str(d)


@pytest.fixture
def repo_with_remote(tmp_path) -> tuple[str, str]:
    """
    (local_path, bare_remote_path) — a repo whose `origin` is a bare repo on disk,
    with `main` already pushed and tracking.
    """
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", "-b", "main", str(bare)],
        cwd=str(tmp_path), check=True, capture_output=True,
    )
    local = tmp_path / "local"
    local.mkdir()
    path = str(local)
    run_git(path, "init", "-q", "-b", "main")
    _configure(path)
    commit_file(path, "README.md", "hello\n", "initial commit")
    run_git(path, "remote", "add", "origin", str(bare))
    run_git(path, "push", "-q", "-u", "origin", "main")
    return path, str(bare)


@pytest.fixture
def teammate(tmp_path):
    """
    Factory: `teammate(bare_path)` clones the bare remote as a second developer.
    Use it to create commits that exist only on the remote.
    """
    counter = {"n": 0}

    def _make(bare_path: str) -> str:
        counter["n"] += 1
        dest = tmp_path / f"teammate{counter['n']}"
        subprocess.run(
            ["git", "clone", "-q", bare_path, str(dest)],
            cwd=str(tmp_path), check=True, capture_output=True,
        )
        _configure(str(dest), name="Riley", email="riley@example.com")
        return str(dest)

    return _make
