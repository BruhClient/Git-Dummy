"""
No git on the GUI thread.

`.claude/CLAUDE.md` states the rule plainly: all git work runs on a background
thread. Two of the busiest paths broke it in the same way — a worker already existed
and fetched *some* of what was needed, then the handler on the GUI thread shelled out
for the rest, while painting:

- the 2-second poll ran three git processes (~111 ms) on every tick for as long as
  the detail panel was open, and
- opening a commit ran two more (~100 ms) on the single most common click in the app.

Both sit above the ~100 ms at which a person notices a freeze, and the first repeated
twice a second, indefinitely.

These count subprocess spawns rather than measure elapsed time. A timing assertion
would be flaky on a loaded machine; "did the GUI thread start a process at all" is
exact, and process spawn (~40 ms on Windows) is where the cost actually is.
"""
from __future__ import annotations

import os
import subprocess
import threading

import pytest

import core.ops.base_ops as base_ops
import core.ops.diff_ops as diff_ops
import core.ops.stash_ops as stash_ops

from conftest import run_git


class SpawnCounter:
    """
    Counts `subprocess.run` calls made *on the main thread*.

    The thread check is the whole point, and leaving it out makes the test lie in
    both directions. These handlers legitimately start background workers — a poll
    that sees the stash change kicks off a graph reload — and those workers run git
    on purpose. Counting every spawn process-wide reports that correct behaviour as a
    failure, and the obvious "fix" would be to loosen the assertion until it passed,
    which would equally stop it catching the thing it exists to catch.
    """

    _MODULES = (base_ops, diff_ops, stash_ops)

    def __init__(self):
        self.count = 0
        self._real = subprocess.run
        self._main = threading.main_thread()

    def __enter__(self):
        def counting(*args, **kwargs):
            if threading.current_thread() is self._main:
                self.count += 1
            return self._real(*args, **kwargs)

        for module in self._MODULES:
            module.subprocess.run = counting
        subprocess.run = counting
        return self

    def __exit__(self, *exc):
        for module in self._MODULES:
            module.subprocess.run = self._real
        subprocess.run = self._real
        return False


@pytest.fixture
def repo_with_stash(tmp_repo):
    """A repo whose HEAD has stashed changes, so the panel has something to show."""
    with open(os.path.join(tmp_repo, "README.md"), "a", encoding="utf-8") as fh:
        fh.write("edited\n")
    run_git(tmp_repo, "stash", "push", "-m", "wip")
    return tmp_repo


@pytest.fixture
def wired(qapp, repo_with_stash):
    """A page and tracker set up as if the detail panel were open on HEAD."""
    from core.git_tracker import GitTracker
    from ui.commit_view import CommitViewPage

    tracker = GitTracker(repo_with_stash)
    tracker.open()
    head = tracker.head_sha()

    page = CommitViewPage()
    page._tracker = tracker
    page._panel._visible = True
    page._panel._current_sha = head
    page._panel._repo_path = repo_with_stash
    page._panel._head_sha = head
    page._panel.set_stash_shas({head})
    page._last_stash_shas = {head}
    page._last_stash_id = "forces the stash branch to be taken"
    return page, tracker, head, repo_with_stash


# ── the 2-second poll ─────────────────────────────────────────────────────────

def test_the_two_second_poll_does_no_git_on_the_gui_thread(wired):
    """
    The regression. `refresh_stash_section` called git three times per tick, on the
    GUI thread, for as long as the panel stayed open.
    """
    from ui.workers.commit_workers import _UncommittedRefreshWorker

    page, _tracker, head, path = wired

    payload = {}
    worker = _UncommittedRefreshWorker(path, head)
    worker.finished.connect(lambda *a: payload.setdefault("a", a))
    worker.run()                                # background half — not counted

    assert len(payload["a"]) == 7, (
        "the worker must echo back the sha it answered for, or the handler cannot "
        "tell a stale answer from a current one"
    )

    with SpawnCounter() as spawns:
        page._on_uncommitted_done(*payload["a"])

    assert spawns.count == 0, (
        f"the poll handler ran {spawns.count} git process(es) on the GUI thread"
    )


def test_a_stale_poll_answer_is_not_drawn_under_the_wrong_commit(wired):
    """
    The correctness half, and the reason the worker echoes its sha back.

    A tick takes long enough for someone to click a different commit while it runs.
    Reusing the answer anyway would put one commit's changed files under another's
    heading — a wrong answer shown confidently, which is worse than the slow-but-right
    version this replaced.
    """
    from ui.workers.commit_workers import _UncommittedRefreshWorker

    page, _tracker, head, path = wired

    payload = {}
    worker = _UncommittedRefreshWorker(path, head)
    worker.finished.connect(lambda *a: payload.setdefault("a", a))
    worker.run()

    stale = list(payload["a"])
    stale[6] = "0" * 40          # the worker was answering about a different commit

    with SpawnCounter() as spawns:
        page._on_uncommitted_done(*stale)

    assert spawns.count > 0, (
        "a stale worker answer was reused instead of re-read; the panel would show "
        "the wrong commit's files"
    )


# ── opening a commit ──────────────────────────────────────────────────────────

def test_opening_a_commit_does_no_git_on_the_gui_thread(wired):
    """Clicking a commit used to cost two git processes inside `show_commit`."""
    from ui.workers.commit_workers import _CommitDetailWorker

    page, tracker, head, path = wired
    commits, _tips, _lo, _rt, _total = tracker.graph_commits(max_count=10)
    target = next(c for c in commits if c.sha == head)

    payload = {}
    worker = _CommitDetailWorker(path, target, 1)
    worker.finished.connect(lambda *a: payload.setdefault("a", a))
    worker.run()

    assert len(payload["a"]) == 6, "the detail worker must carry the stash data too"
    _c, detail, files, _gen, stash_ref, stash_files = payload["a"]

    with SpawnCounter() as spawns:
        page._panel.show_commit(target, detail, "", "You", files,
                                stash_ref=stash_ref, stash_files=stash_files)

    assert spawns.count == 0, (
        f"opening a commit ran {spawns.count} git process(es) while painting"
    )


# ── the fallbacks have to keep working ────────────────────────────────────────

def test_the_panel_still_reads_for_itself_when_nothing_is_handed_over(wired):
    """
    One caller refreshes right after a save completes, has no worker result, and
    genuinely needs a live read. Without this the optimisation would look correct
    while quietly leaving that path showing stale files.
    """
    page, _tracker, _head, _path = wired

    with SpawnCounter() as spawns:
        page._panel.refresh_stash_section()      # no arguments — must go and look

    assert spawns.count > 0, "the no-argument path stopped reading git at all"


def test_the_graph_load_carries_head_so_the_handler_need_not_ask(qapp, tmp_repo):
    """
    `_on_loaded` and `_update_position_panel` called `head_sha()` and
    `current_branch()` while painting. The loader already ran on a worker and can
    answer both.

    It is also the *more correct* value, not merely the cheaper one: HEAD resolved
    alongside `commits` cannot point at a commit missing from the list being drawn,
    which a later independent re-read can.
    """
    from ui.workers.commit_workers import _Loader

    payload = {}
    loader = _Loader(tmp_repo, 200)
    loader.finished.connect(lambda *a: payload.setdefault("a", a))
    loader.run()

    meta = payload["a"][-1]
    assert "head_sha" in meta and "current_branch" in meta
    assert meta["head_sha"], "the loader reported no HEAD"
    assert meta["current_branch"] == "main"


def test_position_panel_uses_what_it_is_given(wired):
    """
    `_update_position_panel` treats None, not "", as "nothing supplied" — "" is a real
    answer for `current_branch` on a detached HEAD, and treating it as missing would
    send the handler looking up a value it had already been handed.
    """
    page, tracker, head, _path = wired
    commits, _tips, _lo, _rt, _total = tracker.graph_commits(max_count=10)
    page._current_tab = "schema"

    with SpawnCounter() as spawns:
        page._update_position_panel(commits, head, "main")

    assert spawns.count == 0, (
        f"the position panel ran {spawns.count} git process(es) despite being given "
        f"both values"
    )
