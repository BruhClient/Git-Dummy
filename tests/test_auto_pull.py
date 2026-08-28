"""
The background auto-pull, and what it tells you when it decides not to run.

The bug: with a dirty working tree, `_try_auto_pull` skipped the checked-out branch
with a bare `continue`. Skipping is the right call — a fast-forward can clobber
unsaved work, and the manual Pull offers three ways to handle that which no
background job can pick on the user's behalf. But the skip left no trace. The result
went out as (ok=True, pulled="", failed=""), which is byte-for-byte what "the remote
had nothing new" looks like, so `_on_auto_pull_done` showed nothing at all.

What the user saw: open a project, watch it not sync, and get no explanation. It
reads as "auto-pull is broken on startup", because the working tree is almost always
dirty when you come back to a project — one stray edit is enough.

The tests below pin both halves: that the skip is reported at all, and that it is
reported once rather than every thirty seconds for as long as the edit sits there.
"""
from __future__ import annotations

import time

import pytest

from conftest import commit_file, run_git
from ui.commit_view import CommitViewPage


class _StubTracker:
    """`_try_auto_pull` and `_start_load` only ever read `_path`."""

    def __init__(self, path: str):
        self._path = path

    def has_remote(self) -> bool:
        return True


@pytest.fixture
def page(qapp, monkeypatch):
    p = CommitViewPage()
    # Every auto-pull result ends in a graph reload. That is a real QThread against a
    # real repo and none of it is what these tests are about.
    monkeypatch.setattr(p, "_start_load", lambda *a, **k: None)
    yield p
    p._stop_all_threads()
    for thread, _worker in list(p._inflight):
        thread.wait(5000)
    qapp.processEvents()


@pytest.fixture
def toasts(page, monkeypatch):
    """Everything the page said, in order."""
    seen = []
    monkeypatch.setattr(page._toast, "show_message",
                        lambda text, kind="info", duration_ms=0: seen.append((kind, text)))
    return seen


@pytest.fixture
def behind(repo_with_remote, teammate):
    """A local repo exactly one commit behind origin — the state auto-pull is for."""
    local, bare = repo_with_remote
    mate = teammate(bare)
    commit_file(mate, "theirs.txt", "from riley\n", "riley's commit")
    run_git(mate, "push", "-q")
    run_git(local, "fetch", "-q", "origin")
    return local


def _auto_pull(page, qapp, path: str, timeout_s: float = 30.0) -> tuple:
    """Run the real `_try_auto_pull` and return the arguments it reported back with."""
    page._tracker = _StubTracker(path)
    got: list = []
    page._auto_pull_done_sig.connect(lambda *a: got.append(a))
    page._try_auto_pull()
    deadline = time.monotonic() + timeout_s
    while not got and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert got, "auto-pull never reported back"
    return got[0]


def _head(path: str) -> str:
    return run_git(path, "rev-parse", "HEAD").stdout.strip()


# ── 1. The skip reaches the surface ───────────────────────────────────────────

def test_an_unsaved_edit_blocks_the_pull_and_says_which_branch(page, qapp, behind):
    with open(behind + "/mywork.txt", "w", encoding="utf-8") as f:
        f.write("half-finished\n")
    before = _head(behind)

    ok, err, pulled, failed, _stash, blocked = _auto_pull(page, qapp, behind)

    assert blocked == "main", "the skipped branch has to be named, or nothing can report it"
    assert pulled == ""
    assert _head(behind) == before, "the unsaved edit must not have been fast-forwarded over"


def test_the_regression_shape_no_longer_reads_as_nothing_to_do(page, qapp, behind):
    """
    The precise thing that made this invisible: a blocked pull and an up-to-date repo
    produced identical results. If these two ever collapse back into each other, the
    toast has no way to tell them apart and the silence comes straight back.
    """
    with open(behind + "/mywork.txt", "w", encoding="utf-8") as f:
        f.write("half-finished\n")
    stuck = _auto_pull(page, qapp, behind)

    run_git(behind, "checkout", "-q", "--", ".")
    import os
    os.remove(behind + "/mywork.txt")
    _auto_pull(page, qapp, behind)              # this one pulls
    nothing_to_do = _auto_pull(page, qapp, behind)

    assert stuck != nothing_to_do


def test_a_clean_tree_still_pulls(page, qapp, behind):
    """The control. Without it, a `_try_auto_pull` that had simply stopped pulling
    anything at all would satisfy every other test in this file."""
    before = _head(behind)

    ok, err, pulled, failed, _stash, blocked = _auto_pull(page, qapp, behind)

    assert (ok, pulled, blocked) == (True, "main", "")
    assert _head(behind) != before


# ── 2. What the user is told ──────────────────────────────────────────────────

def test_the_user_is_told_why_nothing_synced(page, toasts):
    page._on_auto_pull_done(True, "", "", "", "", "main")

    assert len(toasts) == 1
    kind, text = toasts[0]
    assert kind == "warning", "nothing failed here — the app chose to wait"
    assert "main" in text, "name the branch; a project can have several"
    assert "unsaved changes" in text, "say what is in the way"
    assert "Pull latest" in text, "and name the button that resolves it"


def test_the_warning_does_not_explain_itself_in_git(page, toasts):
    page._on_auto_pull_done(True, "", "", "", "", "main")
    text = toasts[0][1].lower()

    for word in ("fast-forward", "working tree", "head", "stash",
                 "index", "fetch", "rebase", "dirty", "upstream"):
        assert word not in text, f"{word!r} means nothing to someone who doesn't know git"


# ── 3. Once, not every thirty seconds ─────────────────────────────────────────

def test_the_same_block_is_not_reported_on_every_poll(page, toasts):
    """
    This runs behind a 30-second timer and the block persists for as long as the edit
    does. Reported per tick, a single unsaved file would produce a toast every half
    minute for the rest of the session.
    """
    for _ in range(5):
        page._on_auto_pull_done(True, "", "", "", "", "main")

    assert len(toasts) == 1


def test_the_warning_returns_after_the_block_clears(page, toasts):
    page._on_auto_pull_done(True, "", "", "", "", "main")   # blocked
    page._on_auto_pull_done(True, "", "main", "", "", "")   # user saved; it synced
    page._on_auto_pull_done(True, "", "", "", "", "main")   # blocked again, later

    assert [k for k, _ in toasts] == ["warning", "success", "warning"]


def test_a_second_blocked_branch_is_reported(page, toasts):
    page._on_auto_pull_done(True, "", "", "", "", "main")
    page._on_auto_pull_done(True, "", "", "", "", "main, feature-x")

    assert len(toasts) == 2


def test_opening_a_project_clears_the_previous_one_s_block(page, monkeypatch,
                                                          repo_with_remote):
    """
    `_autopull_blocked_on` is per-repo state. Carried across a project switch, the
    new project's first block is swallowed as a duplicate of the old project's — the
    same silence, one project along. Driven through the real `load_repo` because the
    reset is one line in a method that resets thirty other things, and is exactly the
    kind of line a later edit drops without noticing.
    """
    local, _bare = repo_with_remote
    monkeypatch.setattr(page, "_load_collaborators", lambda *a, **k: None)
    monkeypatch.setattr(page, "_start_visibility_check", lambda *a, **k: None)
    page._autopull_blocked_on = "main"      # told the user, in the project we are leaving

    page.load_repo(local)

    assert page._autopull_blocked_on == ""


def test_re_arming_really_does_bring_the_warning_back(page, toasts):
    """Proves the assertion above is worth making: cleared state means a repeat of
    the same block is reported again rather than deduplicated away."""
    page._on_auto_pull_done(True, "", "", "", "", "main")
    page._autopull_blocked_on = ""
    page._on_auto_pull_done(True, "", "", "", "", "main")

    assert len(toasts) == 2


def test_a_clean_sync_says_nothing_about_being_blocked(page, toasts):
    page._on_auto_pull_done(True, "", "", "", "", "")

    assert toasts == []
