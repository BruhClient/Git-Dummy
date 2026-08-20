"""
The reliability work: failures that used to be invisible.

Each of these covers a case where the app previously carried on as if nothing had
happened — an unreadable repo drawn as an empty one, a truncated graph with nothing
saying so, a crash written to a stderr the packaged .exe doesn't have.
"""
from __future__ import annotations

import os
import sys
import threading

import pytest

from core.git_tracker import GitTracker
from ui.workers.commit_workers import _Loader
from ui.components.truncation_banner import _TruncationBanner

from conftest import commit_file


# ── Counting history (4.4) ────────────────────────────────────────────────────

def _many_commits(repo: str, n: int):
    for i in range(n):
        commit_file(repo, "counter.txt", f"{i}\n", f"change {i}")


def test_total_commit_count_is_the_real_total(tmp_repo):
    _many_commits(tmp_repo, 9)          # plus the fixture's initial commit
    tracker = GitTracker(tmp_repo)
    tracker.open()
    try:
        assert tracker.total_commit_count() == 10
    finally:
        tracker.close()


def test_graph_commits_reports_what_it_left_out(tmp_repo):
    """
    Without the total the UI can only say "here are some commits" — the user has no
    way to tell a capped graph from the whole history, and reasonably concludes their
    older work is gone.
    """
    _many_commits(tmp_repo, 11)         # 12 total
    tracker = GitTracker(tmp_repo)
    tracker.open()
    try:
        commits, _tips, _local, _remote, total = tracker.graph_commits(max_count=5)
        assert len(commits) == 5
        assert total == 12
    finally:
        tracker.close()


def test_uncapped_load_reports_shown_as_total(tmp_repo):
    _many_commits(tmp_repo, 4)          # 5 total
    tracker = GitTracker(tmp_repo)
    tracker.open()
    try:
        commits, _t, _l, _r, total = tracker.graph_commits(max_count=600)
        assert total == len(commits) == 5
    finally:
        tracker.close()


def test_total_commit_count_on_a_non_repo_is_zero(empty_dir):
    assert GitTracker(empty_dir).total_commit_count() == 0


# ── Worker error reporting (4.2) ──────────────────────────────────────────────

def _run_loader(path: str, limit: int = 600) -> tuple[list, dict]:
    """Drive the worker synchronously and capture what it emits."""
    captured = {}
    worker = _Loader(path, limit)
    worker.finished.connect(lambda *args: captured.update(commits=args[0], meta=args[-1]))
    worker.run()
    return captured["commits"], captured["meta"]


def test_a_healthy_repo_reports_no_error(tmp_repo):
    commits, meta = _run_loader(tmp_repo)
    assert meta["error"] == ""
    assert meta["shown"] == len(commits) == 1
    assert meta["total"] == 1


def test_the_limit_is_carried_through(tmp_repo):
    _many_commits(tmp_repo, 7)
    commits, meta = _run_loader(tmp_repo, limit=3)
    assert meta["limit"] == 3
    assert meta["shown"] == len(commits) == 3
    assert meta["total"] == 8


def test_an_unreadable_repo_reports_an_error_not_an_empty_graph(empty_dir):
    """
    The regression: a repo that failed to open and a repo with no commits both came
    back as []. The canvas drew the empty one as if that were the truth, and the
    "make your first commit" flow could be offered to a repo full of history.
    """
    commits, meta = _run_loader(empty_dir)
    assert commits == []
    assert meta["error"], "a failure must be distinguishable from an empty repo"


def test_the_worker_never_raises_across_the_thread_boundary(empty_dir):
    """Whatever goes wrong, run() has to return normally — a raise here kills the thread."""
    escaped = []

    def _go():
        try:
            _run_loader(empty_dir)
        except BaseException as e:      # noqa: BLE001 - catching everything is the point
            escaped.append(e)

    t = threading.Thread(target=_go)
    t.start()
    t.join(timeout=30)
    assert escaped == []


# ── Truncation banner (4.4) ───────────────────────────────────────────────────

@pytest.fixture
def banner(qapp):
    return _TruncationBanner()


def test_banner_stays_hidden_when_nothing_is_held_back(banner):
    assert banner.update_counts(shown=12, total=12) is False
    assert banner.isHidden()


def test_banner_hidden_for_an_empty_graph(banner):
    assert banner.update_counts(shown=0, total=0) is False
    assert banner.update_counts(shown=0, total=50) is False


def test_banner_says_how_much_is_hidden(banner):
    assert banner.update_counts(shown=600, total=1500) is True
    text = banner._msg.text()
    assert "600" in text
    assert "900" in text, "the number hidden matters more than the number shown"
    assert not banner.isHidden()


def test_banner_uses_singular_for_one_hidden_commit(banner):
    banner.update_counts(shown=11, total=12)
    assert "1 older change is hidden" in banner._msg.text()


def test_banner_groups_thousands(banner):
    banner.update_counts(shown=600, total=12500)
    assert "11,900" in banner._msg.text()


def test_show_more_button_reports_progress(banner):
    fired = []
    banner.show_more_requested.connect(lambda: fired.append(True))
    banner.update_counts(shown=600, total=1500)

    banner._btn.click()
    assert fired == [True]

    banner.set_loading()
    assert banner._btn.isEnabled() is False

    # A fresh result re-arms it.
    banner.update_counts(shown=1200, total=1500)
    assert banner._btn.isEnabled() is True
    assert banner._btn.text() == "Show more"


# ── Crash log (4.1) ───────────────────────────────────────────────────────────

@pytest.fixture
def crash_log(tmp_path, monkeypatch):
    import main
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(main, "_LOG_DIR", str(log_dir))
    monkeypatch.setattr(main, "_LOG_FILE", str(log_dir / "error.log"))
    monkeypatch.setattr(main, "_seen_crashes", set())
    return main


def test_writes_the_traceback_to_disk(crash_log):
    path = crash_log._write_crash_log("something broke")
    assert path
    with open(path, encoding="utf-8") as f:
        assert "something broke" in f.read()


def test_appends_rather_than_replacing(crash_log):
    crash_log._write_crash_log("first")
    path = crash_log._write_crash_log("second")
    with open(path, encoding="utf-8") as f:
        body = f.read()
    assert "first" in body and "second" in body


def test_rotates_once_the_log_gets_big(crash_log):
    crash_log._write_crash_log("x" * (crash_log._LOG_MAX_BYTES + 10))
    crash_log._write_crash_log("after rotation")

    assert os.path.isfile(crash_log._LOG_FILE + ".1")
    with open(crash_log._LOG_FILE, encoding="utf-8") as f:
        current = f.read()
    assert "after rotation" in current
    assert len(current) < crash_log._LOG_MAX_BYTES


def test_logging_never_raises_on_an_unwritable_path(crash_log, monkeypatch):
    """Reporting a crash must not itself crash."""
    def _explode(*_a, **_kw):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(crash_log.os, "makedirs", _explode)
    assert crash_log._write_crash_log("anything") == ""


def _signature_of(crash_log, fn) -> str:
    try:
        fn()
    except Exception:
        exc_type, _exc, tb = sys.exc_info()
        return crash_log._crash_signature(exc_type, tb)
    raise AssertionError("expected a raise")


def test_the_same_fault_has_the_same_signature(crash_log):
    def boom():
        raise ValueError("sha abc123 not found")

    def boom_elsewhere():
        raise ValueError("sha def456 not found")

    first = _signature_of(crash_log, boom)
    second = _signature_of(crash_log, boom)
    assert first == second, "a repeating fault must dedupe despite a changing message"

    assert _signature_of(crash_log, boom_elsewhere) != first, \
        "a different call site is a different fault"


def test_signature_names_the_exception_type(crash_log):
    def boom():
        raise KeyError("nope")

    assert _signature_of(crash_log, boom).startswith("KeyError@")
