"""
Page state that has to survive a teardown — and state that must not.

Two failures sit behind these tests, and both are invisible when they happen. There
is no exception, no toast, and nothing in the crash log; the app simply stops doing
what the user clicks, or does it to the wrong project. Neither is something a user
can report accurately, which is why they need a regression net rather than a manual
check.
"""
from __future__ import annotations

import threading

import pytest

from ui.commit_view import CommitViewPage


@pytest.fixture
def page(qapp):
    """A real page. Both bugs were confirmed this way — no mocking involved."""
    return CommitViewPage()


class _StubTracker:
    """Just enough tracker for the action handlers, which only read `_path`."""

    def __init__(self, path: str = "."):
        self._path = path


# ── Finding B: flags stuck across a teardown ──────────────────────────────────

def test_reset_clears_the_operation_flags(page):
    """
    The regression: `reset()` cleared nineteen pieces of state but not these two.
    `_stop_all_threads()` disconnects every worker's `finished` signal first, so the
    done-handler that would have cleared them never runs.
    """
    page._panel_op_active = True
    page._navigating = True

    page.reset()

    assert page._panel_op_active is False
    assert page._navigating is False


def test_teardown_clears_the_operation_flags(page):
    """`load_repo()` and sign-out reach the same seam, so fix and test it once."""
    page._panel_op_active = True
    page._navigating = True

    page._stop_all_threads()

    assert page._panel_op_active is False
    assert page._navigating is False


def test_both_teardown_paths_go_through_stop_all_threads(page, monkeypatch):
    """
    Guards the assumption the fix rests on. If `reset()` ever stopped calling
    `_stop_all_threads()`, the flags above would silently start sticking again and
    every other test here would still pass.
    """
    calls = []
    monkeypatch.setattr(page, "_stop_all_threads", lambda: calls.append(True))

    page.reset()
    assert calls, "reset() must delegate to _stop_all_threads()"


def test_panel_actions_work_again_after_a_teardown(page):
    """
    The user-visible half of the bug. With the flag stuck, every panel action —
    merge, push, checkout, revert, delete branch, save changes — early-returns and
    does nothing at all: no toast, no log line, no clue the click was dropped.
    """
    page._panel_op_active = True          # an operation was in flight
    page.reset()                          # user switched project mid-operation
    page._tracker = _StubTracker()

    ran = threading.Event()
    page._run_branch_op(lambda path: (ran.set(), (True, ""))[1],
                        success_msg="done", fail_prefix="failed")

    assert ran.wait(timeout=10), "the operation was silently dropped"


def test_a_stuck_flag_really_would_have_dropped_the_action(page):
    """
    The other half of the pair: proves the assertion above is actually testing
    something. Without this, a `_run_branch_op` that ignored the flag entirely
    would pass the previous test.
    """
    page._tracker = _StubTracker()
    page._panel_op_active = True          # not cleared

    ran = threading.Event()
    page._run_branch_op(lambda path: (ran.set(), (True, ""))[1],
                        success_msg="done", fail_prefix="failed")

    assert not ran.wait(timeout=1.5), "the flag is what gates the action"


def test_a_pending_pr_merge_does_not_survive_into_the_next_project(page):
    page._pending_merge_pr = {"number": 7, "title": "add login"}

    page.reset()

    assert page._pending_merge_pr == {}


def test_the_big_file_warning_re_arms_for_each_project(page):
    """
    `_oversize_ack` is a per-project decision. Kept per-session, one "save anyway"
    silences the 100 MB warning in every other project for the rest of the run.
    """
    page._oversize_ack = True

    page.reset()

    assert page._oversize_ack is False


# ── Finding C: raw daemon threads landing in the wrong project ────────────────

def test_a_result_from_a_project_we_left_is_dropped(page):
    """
    The regression: a merge or push started in one project finished after the user
    switched to another and drove *that* page's done-handler — a success toast
    naming a branch not on screen, and a reload of the wrong graph.
    """
    seen = []
    page._merge_done_sig.connect(lambda *a: seen.append(a))

    emit = page._guarded(page._merge_done_sig)   # operation starts in project A
    page._stop_all_threads()                     # user switches to project B
    emit(True, "", [], "feature", "main", {})    # A's merge finally finishes

    assert seen == [], "a stale result must not reach the current project"


def test_a_result_from_the_current_project_still_arrives(page):
    """The guard has to be a filter, not an off switch."""
    seen = []
    page._merge_done_sig.connect(lambda *a: seen.append(a))

    page._stop_all_threads()
    emit = page._guarded(page._merge_done_sig)   # started *after* the switch
    emit(True, "", [], "feature", "main", {})

    assert len(seen) == 1


def test_every_teardown_retires_the_previous_generation(page):
    """Switching between several projects in a row must not let an old one back in."""
    seen = []
    page._push_done_sig.connect(lambda *a: seen.append(a))

    first = page._guarded(page._push_done_sig)
    page._stop_all_threads()
    second = page._guarded(page._push_done_sig)
    page._stop_all_threads()
    third = page._guarded(page._push_done_sig)

    first(True, "", "stale-a", [], {})
    second(True, "", "stale-b", [], {})
    third(True, "", "main", [], {})

    assert len(seen) == 1, "only the live generation may emit"
    assert seen[0][2] == "main"


def test_the_guard_survives_being_called_from_another_thread(page):
    """
    Where it actually runs. The bound callable is invoked on a bare daemon thread,
    and reading the epoch from there must not raise or block.
    """
    seen = []
    page._conflict_done_sig.connect(lambda *a: seen.append(a))
    emit = page._guarded(page._conflict_done_sig)
    page._stop_all_threads()

    errors = []

    def _worker():
        try:
            emit(True, "", "resolved")
        except BaseException as e:      # noqa: BLE001 - catching everything is the point
            errors.append(e)

    t = threading.Thread(target=_worker)
    t.start()
    t.join(timeout=10)

    assert errors == []
    assert seen == []


def test_reset_retires_the_generation_too(page):
    """`reset()` is the sign-out path; it must retire work the same way."""
    seen = []
    page._pull_done_sig.connect(lambda *a: seen.append(a))

    emit = page._guarded(page._pull_done_sig)
    page.reset()
    emit(True, "", "Pulled latest 'main'.", [], False)

    assert seen == []
