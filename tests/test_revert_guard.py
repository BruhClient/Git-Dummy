"""
The force-push guard in front of Delete Snapshot (internally, hard revert).

This is the single most destructive button in the app: it resets a branch and
force-pushes. The guard has to block exactly one thing — destroying commits that
exist only on the remote — while still allowing the ordinary case it exists to serve.
An over-eager version that blocks every revert is just as broken as no guard at all.
"""
from __future__ import annotations

import os

from core.ops import hard_revert_to, soft_revert_to, discard_all_changes
from core.ops.revert_ops import _would_discard_remote_commits

from conftest import run_git, commit_file


def _head(repo: str) -> str:
    return run_git(repo, "rev-parse", "HEAD").stdout.strip()


def _three_pushed_commits(repo: str) -> tuple[str, str, str]:
    a = _head(repo)
    b = commit_file(repo, "b.txt", "b\n", "second")
    c = commit_file(repo, "c.txt", "c\n", "third")
    run_git(repo, "push", "-q", "origin", "main")
    return a, b, c


# ── The guard itself ──────────────────────────────────────────────────────────

def test_allows_reverting_your_own_pushed_commits(repo_with_remote):
    """
    The ordinary case. Everything on the remote is already in the local tip, so the
    only history the force-push removes is the user's own — which is the whole point
    of the button. Comparing against the revert *target* instead of the local tip
    would block this, i.e. block every normal revert.
    """
    local, _bare = repo_with_remote
    _a, _b, c = _three_pushed_commits(local)

    blocked, reason = _would_discard_remote_commits(local, "main", c)
    assert blocked is False
    assert reason == ""


def test_blocks_when_the_remote_has_commits_you_dont_have(repo_with_remote, teammate):
    local, bare = repo_with_remote
    _a, _b, c = _three_pushed_commits(local)

    mate = teammate(bare)
    commit_file(mate, "theirs.txt", "theirs\n", "riley's work")
    run_git(mate, "push", "-q", "origin", "main")

    blocked, reason = _would_discard_remote_commits(local, "main", c)
    assert blocked is True
    assert "Riley" in reason, reason
    assert "1 change" in reason
    assert "Nothing was changed" in reason


def test_names_multiple_missing_commits(repo_with_remote, teammate):
    local, bare = repo_with_remote
    _a, _b, c = _three_pushed_commits(local)

    mate = teammate(bare)
    commit_file(mate, "x.txt", "x\n", "one")
    commit_file(mate, "y.txt", "y\n", "two")
    run_git(mate, "push", "-q", "origin", "main")

    blocked, reason = _would_discard_remote_commits(local, "main", c)
    assert blocked is True
    assert "2 changes" in reason


def test_fails_closed_when_the_remote_is_unreachable(repo_with_remote, tmp_path):
    """
    If we can't see the remote we can't know what we'd destroy, so refuse. Failing
    open here would force-push blind over exactly the work the guard exists to protect.
    """
    local, _bare = repo_with_remote
    _a, _b, c = _three_pushed_commits(local)
    run_git(local, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

    blocked, reason = _would_discard_remote_commits(local, "main", c)
    assert blocked is True
    assert "Couldn't check" in reason


# ── hard_revert_to ────────────────────────────────────────────────────────────

def test_hard_revert_moves_the_branch_and_the_remote(repo_with_remote):
    local, bare = repo_with_remote
    a, _b, _c = _three_pushed_commits(local)

    ok, err = hard_revert_to(local, "main", a)
    assert ok is True, err
    assert _head(local) == a
    assert not os.path.exists(os.path.join(local, "b.txt"))

    remote_tip = run_git(bare, "rev-parse", "main").stdout.strip()
    assert remote_tip == a, "the force-push should have moved origin too"


def test_hard_revert_refuses_to_destroy_a_teammates_work(repo_with_remote, teammate):
    local, bare = repo_with_remote
    a, _b, c = _three_pushed_commits(local)

    mate = teammate(bare)
    commit_file(mate, "theirs.txt", "theirs\n", "riley's work")
    run_git(mate, "push", "-q", "origin", "main")
    remote_before = run_git(bare, "rev-parse", "main").stdout.strip()

    ok, err = hard_revert_to(local, "main", a)
    assert ok is False
    assert "Riley" in err

    # And it must have changed nothing at all on either side.
    assert _head(local) == c
    assert run_git(bare, "rev-parse", "main").stdout.strip() == remote_before


def test_hard_revert_without_a_remote_still_works(tmp_repo):
    """A local-only project has no one else's work to protect."""
    a = _head(tmp_repo)
    commit_file(tmp_repo, "b.txt", "b\n", "second")

    ok, err = hard_revert_to(tmp_repo, "main", a, force_push=False)
    assert ok is True, err
    assert _head(tmp_repo) == a


# ── soft_revert_to ────────────────────────────────────────────────────────────

def test_soft_revert_keeps_history_and_adds_an_undo_commit(repo_with_remote):
    """
    Restore Previous Snapshot is the safe sibling: it makes a new commit undoing the change rather
    than rewriting history, so nothing needs force-pushing and nothing is lost.
    """
    local, _bare = repo_with_remote
    _a, _b, c = _three_pushed_commits(local)
    count_before = int(run_git(local, "rev-list", "--count", "HEAD").stdout.strip())

    ok, err = soft_revert_to(local, "main", c)
    assert ok is True, err

    count_after = int(run_git(local, "rev-list", "--count", "HEAD").stdout.strip())
    assert count_after == count_before + 1, "should add a commit, not remove one"
    assert not os.path.exists(os.path.join(local, "c.txt"))


# ── discard_all_changes ───────────────────────────────────────────────────────

def test_discard_all_changes_clears_edits_and_new_files(tmp_repo):
    with open(os.path.join(tmp_repo, "README.md"), "w", encoding="utf-8") as f:
        f.write("edited\n")
    with open(os.path.join(tmp_repo, "untracked.txt"), "w", encoding="utf-8") as f:
        f.write("new\n")

    ok, err = discard_all_changes(tmp_repo)
    assert ok is True, err
    assert run_git(tmp_repo, "status", "--porcelain").stdout.strip() == ""
    with open(os.path.join(tmp_repo, "README.md"), encoding="utf-8") as f:
        assert f.read() == "hello\n"
