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
    p = CommitViewPage()
    yield p
    # The done-handlers exercised below end in `_start_load()`, which puts a real
    # loader on a QThread. `_stop_all_threads()` only asks it to quit — it cannot
    # interrupt a git read already running — so without the wait those threads
    # outlive the test, and once four have piled up the interpreter goes down at
    # shutdown with STATUS_STACK_BUFFER_OVERRUN and no traceback.
    p._stop_all_threads()
    for thread, _worker in list(p._inflight):
        thread.wait(5000)
    qapp.processEvents()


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


# ── The private-file gate, driven end to end ──────────────────────────────────
#
# The unit tests in test_repo_hygiene.py cover detection and protection. These
# cover the part the user actually touches: which button does what, and whether
# picking one really stops the file going to GitHub.

import os

import pytest

from conftest import run_git


@pytest.fixture
def answer(monkeypatch):
    """Auto-answer the modal so the gate can be driven without a human."""
    from ui.dialogs.confirm_dialog import ConfirmDialog

    def _use(result):
        monkeypatch.setattr(ConfirmDialog, "exec_", lambda self: result)
        return ConfirmDialog

    return _use


def _wire(page, path):
    page._tracker = _StubTracker(path)
    return page


def test_cancelling_the_warning_stops_the_save(page, answer, tmp_repo):
    from ui.dialogs.confirm_dialog import ConfirmDialog
    answer(ConfirmDialog.Rejected)
    _wire(page, tmp_repo)
    with open(os.path.join(tmp_repo, ".env"), "w") as f:
        f.write("API_KEY=sekrit\n")

    started = []
    page._stash_done_sig.connect(lambda *a: started.append(a))
    page._on_save_stash("sha", "", "msg", "main", None)

    assert page._panel_op_active is False, "cancelling must not leave the panel locked"
    assert started == [], "the save must not have been launched"


def test_keeping_it_private_untracks_and_ignores(page, answer, tmp_repo):
    """
    The headline path. `.env` is already committed, so .gitignore alone would do
    nothing — the button has to untrack it as well or the next save ships it again.
    """
    from ui.dialogs.confirm_dialog import ConfirmDialog
    answer(ConfirmDialog.Alt)
    _wire(page, tmp_repo)
    with open(os.path.join(tmp_repo, ".env"), "w") as f:
        f.write("API_KEY=sekrit\n")
    run_git(tmp_repo, "add", ".")
    run_git(tmp_repo, "commit", "-qm", "committed the secret")

    page._confirm_risky(tmp_repo, [(".env", "tracked")], "save", "t")

    run_git(tmp_repo, "commit", "-qam", "stop tracking")
    assert run_git(tmp_repo, "ls-files", ".env").stdout.strip() == ""
    assert os.path.isfile(os.path.join(tmp_repo, ".env")), "their copy must survive"
    with open(os.path.join(tmp_repo, ".gitignore")) as f:
        assert ".env" in f.read()


def test_saving_anyway_is_remembered_per_file(page, answer, tmp_repo):
    """
    Acknowledging .env must not silence a later id_rsa — that would turn one
    impatient click into a blanket opt-out for the rest of the session.
    """
    from ui.dialogs.confirm_dialog import ConfirmDialog
    answer(ConfirmDialog.Accepted)
    _wire(page, tmp_repo)

    assert page._confirm_risky(tmp_repo, [(".env", "untracked")], "save", "t") == []
    assert ".env" in page._risky_ack
    assert "id_rsa" not in page._risky_ack


def test_the_upload_gate_blocks_a_cancelled_push(page, answer, repo_with_remote):
    from ui.dialogs.confirm_dialog import ConfirmDialog
    path, _bare = repo_with_remote
    answer(ConfirmDialog.Rejected)
    _wire(page, path)
    with open(os.path.join(path, "id_rsa"), "w") as f:
        f.write("PRIVATE KEY\n")
    run_git(path, "add", "."); run_git(path, "commit", "-qm", "oops")

    assert page._confirm_risky_push(path, "main") is False


def test_the_upload_gate_lets_a_clean_branch_through(page, repo_with_remote):
    """It has to be silent when there's nothing to warn about."""
    path, _bare = repo_with_remote
    assert page._confirm_risky_push(path, "main") is True


def test_an_already_public_secret_is_not_re_flagged_on_push(page, repo_with_remote):
    """
    Pushing again doesn't make an already-published file any more public, and a
    warning the user can't act on is just noise they learn to click through.
    """
    path, _bare = repo_with_remote
    with open(os.path.join(path, "leaked.pem"), "w") as f:
        f.write("KEY\n")
    run_git(path, "add", "."); run_git(path, "commit", "-qm", "leak")
    run_git(path, "push", "-q", "origin", "main")

    assert page._confirm_risky_push(path, "main") is True


def test_the_gate_never_blocks_a_push_because_it_broke(page, answer, repo_with_remote):
    """
    A failure in the guard must not become a failure to push.

    The repo genuinely contains a secret and the dialog is wired to Cancel, so the
    only way this can return True is the except branch. Without the risky file it
    would pass whether the guard failed open or not.
    """
    from ui.dialogs.confirm_dialog import ConfirmDialog
    path, _bare = repo_with_remote
    answer(ConfirmDialog.Rejected)
    with open(os.path.join(path, "id_rsa"), "w") as f:
        f.write("PRIVATE KEY\n")
    run_git(path, "add", "."); run_git(path, "commit", "-qm", "oops")

    from core.ops import unpublished_risky_files
    assert unpublished_risky_files(path, "main"), "the fixture must actually be risky"

    import core.ops
    def _boom(*_a, **_kw):
        raise RuntimeError("check itself broke")
    monkey = pytest.MonkeyPatch()
    monkey.setattr(core.ops, "unpublished_risky_files", _boom)
    try:
        assert page._confirm_risky_push(path, "main") is True
    finally:
        monkey.undo()
