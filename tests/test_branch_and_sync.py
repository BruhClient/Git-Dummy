"""
Working on a teammate's branch, and staying in sync with a project you forked.

Both of these are collaboration paths where the failure mode is a confusing error
message rather than a crash — a beginner told "pathspec did not match" has no way
forward, and a fork that silently makes merge commits produces history nobody meant.
"""
from __future__ import annotations

import os
import subprocess

from core.ops import (
    checkout_tracking_branch, current_branch, pull_ff, delete_branch_full,
)
from core.ops.github_ops import pull_from_upstream, upstream_url

from conftest import run_git, commit_file, _configure


# ── checkout_tracking_branch ──────────────────────────────────────────────────

def test_creates_a_local_branch_tracking_a_remote_only_one(repo_with_remote, teammate):
    """
    The teammate-branch case: someone else pushed a branch, you've fetched it, and
    it exists only as origin/feature. A plain `git checkout feature` is what a
    beginner would be told to run and it's exactly what fails here.
    """
    local, bare = repo_with_remote
    mate = teammate(bare)
    run_git(mate, "checkout", "-q", "-b", "feature")
    commit_file(mate, "f.txt", "f\n", "their feature")
    run_git(mate, "push", "-q", "-u", "origin", "feature")

    run_git(local, "fetch", "-q", "origin")
    ok, err = checkout_tracking_branch(local, "feature")
    assert ok is True, err

    assert current_branch(local) == "feature"
    assert os.path.isfile(os.path.join(local, "f.txt"))

    upstream = run_git(
        local, "rev-parse", "--abbrev-ref", "feature@{upstream}").stdout.strip()
    assert upstream == "origin/feature", "the new branch must track the remote one"


def test_checks_out_an_existing_local_branch(repo_with_remote):
    local, _bare = repo_with_remote
    run_git(local, "branch", "mine")

    ok, err = checkout_tracking_branch(local, "mine")
    assert ok is True, err
    assert current_branch(local) == "mine"


def test_unknown_branch_gives_a_plain_language_error(repo_with_remote):
    local, _bare = repo_with_remote
    ok, err = checkout_tracking_branch(local, "nope")
    assert ok is False
    assert "nope" in err
    assert "Couldn't find a branch" in err
    # Whatever it says, it must not be raw git output.
    assert "pathspec" not in err.lower()


def test_empty_branch_name_is_rejected(repo_with_remote):
    local, _bare = repo_with_remote
    ok, err = checkout_tracking_branch(local, "")
    assert ok is False
    assert err


# ── pull_ff ───────────────────────────────────────────────────────────────────

def test_pull_ff_fast_forwards_to_the_remote(repo_with_remote, teammate):
    local, bare = repo_with_remote
    mate = teammate(bare)
    new_sha = commit_file(mate, "theirs.txt", "theirs\n", "their commit")
    run_git(mate, "push", "-q", "origin", "main")

    ok, err, _conflict = pull_ff(local, "main")
    assert ok is True, err
    assert run_git(local, "rev-parse", "HEAD").stdout.strip() == new_sha
    assert os.path.isfile(os.path.join(local, "theirs.txt"))


# ── pull_from_upstream ────────────────────────────────────────────────────────

def _add_upstream(local: str, tmp_path) -> str:
    """Give `local` an `upstream` remote — a bare repo standing in for the original."""
    up = tmp_path / "upstream.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", "-b", "main", str(up)],
        cwd=str(tmp_path), check=True, capture_output=True,
    )
    run_git(local, "remote", "add", "upstream", str(up))
    run_git(local, "push", "-q", "upstream", "main")

    work = tmp_path / "upstream-work"
    subprocess.run(
        ["git", "clone", "-q", str(up), str(work)],
        cwd=str(tmp_path), check=True, capture_output=True,
    )
    _configure(str(work), name="Original", email="original@example.com")
    return str(work)


def test_no_upstream_says_so_plainly(repo_with_remote):
    local, _bare = repo_with_remote
    assert upstream_url(local) == ""
    ok, err = pull_from_upstream(local, "main")
    assert ok is False
    assert "wasn't forked" in err


def test_pull_from_upstream_fast_forwards(repo_with_remote, tmp_path):
    local, _bare = repo_with_remote
    work = _add_upstream(local, tmp_path)

    new_sha = commit_file(work, "upstream.txt", "new\n", "original project moved on")
    run_git(work, "push", "-q", "origin", "main")

    ok, err = pull_from_upstream(local, "main")
    assert ok is True, err
    assert run_git(local, "rev-parse", "HEAD").stdout.strip() == new_sha


def test_pull_from_upstream_refuses_when_diverged(repo_with_remote, tmp_path):
    """
    The fork has its own commits and the original has different ones. A plain merge
    would quietly create a merge commit; the app refuses and explains instead.
    """
    local, _bare = repo_with_remote
    work = _add_upstream(local, tmp_path)

    commit_file(work, "upstream.txt", "theirs\n", "original moved on")
    run_git(work, "push", "-q", "origin", "main")
    mine = commit_file(local, "mine.txt", "mine\n", "my own work")

    ok, err = pull_from_upstream(local, "main")
    assert ok is False
    assert "can't be combined automatically" in err

    # Nothing merged, nothing lost.
    assert run_git(local, "rev-parse", "HEAD").stdout.strip() == mine
    # `rev-list --parents -n 1` prints "<sha> <parent>..." — three tokens would
    # mean two parents, i.e. exactly the merge commit this must not create.
    parents = run_git(local, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
    assert len(parents) == 2, f"expected no merge commit, got {parents}"


def test_pull_from_upstream_detached_head_is_rejected(repo_with_remote, tmp_path):
    local, _bare = repo_with_remote
    _add_upstream(local, tmp_path)
    run_git(local, "checkout", "-q", "--detach", "HEAD")

    ok, err = pull_from_upstream(local)
    assert ok is False
    assert "not on a branch" in err.lower()


# ── delete_branch_full ────────────────────────────────────────────────────────

def test_delete_branch_removes_it_locally_and_on_the_remote(repo_with_remote):
    local, bare = repo_with_remote
    run_git(local, "checkout", "-q", "-b", "scratch")
    commit_file(local, "s.txt", "s\n", "scratch work")
    run_git(local, "push", "-q", "-u", "origin", "scratch")
    run_git(local, "checkout", "-q", "main")

    ok, err = delete_branch_full(local, "scratch")
    assert ok is True, err

    branches = run_git(local, "branch", "--format=%(refname:short)").stdout.split()
    assert "scratch" not in branches
    remote_branches = run_git(bare, "branch", "--format=%(refname:short)").stdout.split()
    assert "scratch" not in remote_branches
