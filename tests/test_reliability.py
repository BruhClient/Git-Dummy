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

from conftest import commit_file, run_git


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


# ── The "never raises" contract, enforced against a folder that went away ──────
#
# `.claude/CLAUDE.md` and README both state that every `core/ops` function returns
# `(ok, error)` and never raises. Every one of them did: `subprocess.run(cwd=path)`
# throws NotADirectoryError — an OSError — the moment `path` stops being a directory,
# which happens whenever someone renames the project folder, moves it, or lets a sync
# client take it offline while the app is open. The exception escaped into a worker
# thread, and the 2-second poll behind the changes panel never ran again for the rest
# of the session. Nothing was logged, and nothing on screen said so.

import inspect

import core.ops as _ops


def _public_path_functions():
    """Every `core/ops` function whose first parameter is the repo path."""
    for name in sorted(dir(_ops)):
        fn = getattr(_ops, name)
        if not inspect.isfunction(fn):
            continue
        try:
            params = list(inspect.signature(fn).parameters.values())
        except (TypeError, ValueError):
            continue
        if params and params[0].name in ("path", "repo_path"):
            yield name, fn, params


_ARGS = {
    "sha": "HEAD", "commit_sha": "HEAD", "old_head_sha": "HEAD", "tip_sha": "HEAD",
    "branch": "main", "source_branch": "main", "target_branch": "main",
    "base": "main", "default_branch": "main", "new_branch": "tmp", "name": "tmp",
    "stash_id": "", "stash_ref": "", "fallback_sha": "", "pre_reset_sha": "",
    "token": "x", "username": "u", "login": "u", "user_name": "n",
    "user_email": "e@example.com", "message": "m", "content": "", "resolved": "",
    "file_path": "f", "permission": "push", "private": False,
    "url": "https://github.com/a/b", "remote_url": "https://github.com/a/b",
    "clone_url": "https://github.com/a/b", "rel_paths": [], "decisions": {},
    "lines": [], "hunks": [], "max_bytes": 1, "files": None, "only": None,
}


@pytest.mark.parametrize("missing_kind", ["never existed", "is a file, not a folder"])
def test_no_core_ops_function_raises_when_the_repo_folder_is_gone(tmp_path, missing_kind):
    """
    The contract, checked across the whole module rather than one function at a time.

    Written as a sweep on purpose: a hand-picked list would have missed nine of the
    functions this originally caught, because they open with a bare `subprocess.run`
    that no `except` clause covered. A new function added later is covered for free.
    """
    if missing_kind == "never existed":
        target = str(tmp_path / "vanished")
    else:
        target = str(tmp_path / "a-file")
        with open(target, "w") as f:
            f.write("x")

    offenders = []
    for name, fn, params in _public_path_functions():
        args = [target]
        for p in params[1:]:
            if (p.default is not inspect.Parameter.empty
                    or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD)):
                break
            args.append(_ARGS.get(p.name, "x"))
        try:
            fn(*args)
        except Exception as exc:              # noqa: BLE001 - the point is "anything"
            offenders.append(f"{name}: {type(exc).__name__}")

    assert not offenders, (
        "core/ops promises it never raises, but these did:\n  "
        + "\n  ".join(offenders)
    )


def test_a_vanished_folder_is_not_reported_as_a_timeout(tmp_path):
    """
    The two failures need different sentinels because they need different advice.
    Folding a missing folder into "timed_out" would show "Timed out." and send
    someone to check their internet for a problem that is on their disk.
    """
    from core.ops import _run, REPO_MISSING

    ok, err = _run(str(tmp_path / "vanished"), ["git", "status"])

    assert ok is False
    assert err == REPO_MISSING
    assert err != "timed_out"


def test_the_user_never_sees_the_raw_sentinel(qapp):
    """
    `REPO_MISSING` is a sentinel, not prose. Every site that puts `err` into a toast
    has to translate it, or the beginner this app is for reads "repo_missing".
    """
    from core.ops import REPO_MISSING
    from ui.commit_view import _git_err_msg

    msg = _git_err_msg(REPO_MISSING, "some fallback")

    assert REPO_MISSING not in msg
    assert "_" not in msg, "a sentinel leaked into user-facing copy"
    assert "folder" in msg.lower(), "the message should say what actually went wrong"
    assert _git_err_msg("timed_out", "some fallback") == "Timed out."

    # An error the table doesn't recognise still leads with the caller's fallback —
    # that is what names the operation the user just attempted. It no longer *ends*
    # there: git's own words follow, because dropping them is how an unclassified
    # failure becomes indistinguishable from every other unclassified failure.
    unknown = _git_err_msg("fatal: bad object", "some fallback")
    assert unknown.startswith("some fallback")
    assert "fatal: bad object" in unknown


def _run_poll_worker(path: str, panel_sha: str = ""):
    """Run the poll worker synchronously; return (finished_args, aborted_count)."""
    from ui.workers.commit_workers import _UncommittedRefreshWorker

    worker = _UncommittedRefreshWorker(path, panel_sha)
    done: list = []
    aborted: list = []
    worker.finished.connect(lambda *a: done.append(a))
    worker.aborted.connect(lambda: aborted.append(1))
    worker.run()
    return done, aborted


def test_the_uncommitted_poll_survives_the_folder_disappearing(qapp, tmp_path):
    """
    The user-visible half. This worker drives the 2-second changes poll; when it died
    the panel simply stopped updating, with no error and no way back but a restart.

    "Doesn't raise" turned out not to be enough, which is why this test missed the
    bug below: the worker returned quietly instead, and quiet was just as fatal.
    """
    done, aborted = _run_poll_worker(str(tmp_path / "vanished"))
    assert not done, "must not claim a HEAD it could not read"
    assert aborted, "but must still say so, or the thread never retires"


def test_the_poll_worker_always_ends_in_exactly_one_signal(qapp, tmp_path, tmp_repo):
    """
    The thread is retired by a signal and nothing else: `thread.quit` hangs off
    `finished`, and `_uncommitted_thread` — the flag `_poll_uncommitted` checks
    before starting another tick — is cleared by `thread.finished`.

    So a run that returns without emitting anything leaves the QThread spinning and
    that flag raised for the rest of the session. The 2-second poll stops, with no
    exception, no toast and no log line, and only switching repo brings it back.
    Both silent exits below are ordinary: an unborn HEAD is any repo between
    `git init` and its first commit, and a missing folder is a rename or a sync.
    """
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    run_git(str(unborn), "init", "-q", "-b", "main")

    for path in (tmp_repo, str(unborn), str(tmp_path / "never-existed")):
        done, aborted = _run_poll_worker(path)
        assert len(done) + len(aborted) == 1, path


def test_an_unborn_head_does_not_silence_the_poll(qapp, tmp_path):
    """`git init` with no commits yet — `git rev-parse HEAD` exits 128."""
    repo = tmp_path / "fresh"
    repo.mkdir()
    run_git(str(repo), "init", "-q", "-b", "main")

    done, aborted = _run_poll_worker(str(repo))
    assert not done
    assert aborted


def test_the_page_wires_the_abort_signal_to_the_thread(qapp):
    """The signal only helps if `_poll_uncommitted` actually connects it."""
    import inspect

    from ui.commit_view import CommitViewPage

    src = inspect.getsource(CommitViewPage._poll_uncommitted)
    assert "worker.aborted.connect(thread.quit)" in src, (
        "a silent tick must still be able to retire its thread"
    )


def test_navigation_survives_the_folder_disappearing(qapp, tmp_path):
    from ui.workers.commit_workers import _NavigateWorker

    worker = _NavigateWorker(str(tmp_path / "vanished"), "HEAD", "HEAD")
    worker.run()          # must not raise


# ── Failures the user was shown the wrong explanation for ─────────────────────

def test_every_toast_kind_the_app_uses_has_a_style(qapp):
    """
    `_STYLES.get(kind, ...["info"])` means a missing entry degrades in silence.
    "warning" had none, so four call sites — "your token expires today" among them
    — rendered as neutral grey info chatter.
    """
    import ast
    import pathlib

    from ui.components.toast import _Toast

    skip = ("venv/", "build/", "dist/", "graphify-out/", ".claude/", "tests/")
    used: set = set()
    for p in pathlib.Path(".").rglob("*.py"):
        if any(p.as_posix().startswith(x) for x in skip):
            continue
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "show_message":
                for kw in node.keywords:
                    if kw.arg == "kind" and isinstance(kw.value, ast.Constant):
                        used.add(kw.value.value)

    assert used, "found no show_message call sites to check"
    assert not sorted(k for k in used if k not in _Toast._STYLES)
    assert _Toast._STYLES["warning"] != _Toast._STYLES["info"]


def test_an_unrecognised_git_error_is_shown_not_relabelled(qapp):
    """
    Both handlers ended in a catch-all that called every unclassified failure a
    connection problem. That is how a dropped auth header reached the user as
    "check your connection" — a confident wrong answer, and the reason the real
    cause took a debugging session to find rather than a glance at the toast.
    """
    from ui.commit_view import CommitViewPage

    # Asserted against the toast rather than the handler's source: the rules moved to
    # core/error_messages.py, and a grep for "Git said: " in this function would now
    # pass or fail on where the code lives instead of on what the user is told.
    page = CommitViewPage()
    page._start_load = lambda *a, **k: None

    unrecognised = "fatal: bad object HEAD@{9}"
    for call in (lambda: page._on_push_done(False, unrecognised, "main", []),
                 lambda: page._on_pull_done(False, unrecognised, "", [])):
        call()
        shown = page._toast._msg.text()
        assert unrecognised in shown, (
            "an unclassified git error was relabelled instead of shown: " + repr(shown))


def test_sync_stops_when_it_cannot_reach_github():
    """
    `_on_sync_branch` discarded its fetch result and merged whatever
    origin/<branch> happened to be cached, so an offline sync surfaced as a push
    error instead of saying it never reached GitHub.
    """
    import inspect

    from ui.commit_view import CommitViewPage

    src = inspect.getsource(CommitViewPage._on_sync_branch)
    assert "if not fetch_ok:" in src, "the fetch result is unchecked again"
    assert src.index("if not fetch_ok:") < src.index("merge_branch(path"), (
        "the fetch has to be checked before the merge runs"
    )


def test_git_calls_that_can_hang_a_worker_carry_a_timeout():
    """
    A git call with no timeout on a worker thread wedges that worker for good, and
    every later tick then short-circuits on `isRunning()`. These three had none.
    """
    import ast
    import pathlib

    checked = {
        "core/git_tracker.py": ("rev-parse", "rev-list"),
        "main.py": ("--version",),
        "ui/workers/commit_workers.py": ("rev-parse",),
    }
    for path, needles in checked.items():
        tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name != "run" or not isinstance(node.args[0], ast.List):
                continue
            argv = [a.value for a in node.args[0].elts
                    if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            if not any(n in argv for n in needles):
                continue
            assert any(k.arg == "timeout" for k in node.keywords), (
                path + ":" + str(node.lineno) + " runs " + " ".join(argv) + " with no timeout"
            )


def test_no_except_clause_names_an_import_from_inside_its_own_try():
    """
    `except requests.exceptions.RequestException` where `requests` is imported in
    the same `try` raises NameError *while handling* the error — so the worker
    never emits and its thread hangs. The same failure mode as the poll above,
    reached a different way.
    """
    import ast
    import pathlib

    skip = ("venv/", "build/", "dist/", "graphify-out/", ".claude/", "tests/")
    offenders = []
    for p in pathlib.Path(".").rglob("*.py"):
        s = p.as_posix()
        if any(s.startswith(x) for x in skip):
            continue
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Try):
                continue
            local: set = set()
            for stmt in node.body:
                for x in ast.walk(stmt):
                    if isinstance(x, ast.Import):
                        local.update((a.asname or a.name).split(".")[0] for a in x.names)
                    elif isinstance(x, ast.ImportFrom):
                        local.update(a.asname or a.name for a in x.names)
            for handler in node.handlers:
                if handler.type is None:
                    continue
                for x in ast.walk(handler.type):
                    if isinstance(x, ast.Name) and x.id in local:
                        offenders.append(s + ":" + str(handler.lineno) + " -> " + x.id)
    assert not offenders, offenders


# ── A deleted file has to show what it deleted ────────────────────────────────

def test_a_deleted_file_reports_the_lines_it_lost(tmp_repo):
    """
    A deletion's patch header is `--- a/<path>` / `+++ /dev/null`; there is no `b/`
    side. Keying the parser only off `+++ b/` left the path empty and dropped every
    removed line, so the panel drew a row marked "deleted" with nothing under it.
    """
    from core.ops.diff_ops import get_working_dir_diff_files

    commit_file(tmp_repo, "doomed.txt", "one\ntwo\nthree\n", "add doomed")
    os.remove(os.path.join(tmp_repo, "doomed.txt"))

    entry = next(f for f in get_working_dir_diff_files(tmp_repo)
                 if f["path"] == "doomed.txt")
    assert entry["status"] == "deleted"
    assert [t for k, t in entry["lines"] if k == "removed"] == ["one", "two", "three"]


def test_the_ordinary_modified_file_still_parses(tmp_repo):
    """The deletion fix must not disturb the common case."""
    from core.ops.diff_ops import get_working_dir_diff_files

    commit_file(tmp_repo, "kept.txt", "alpha\n", "add kept")
    with open(os.path.join(tmp_repo, "kept.txt"), "w", encoding="utf-8", newline="") as f:
        f.write("alpha\nbeta\n")

    entry = next(f for f in get_working_dir_diff_files(tmp_repo)
                 if f["path"] == "kept.txt")
    assert entry["status"] == "modified"
    assert ("added", "beta") in entry["lines"]


def test_a_deletion_beside_an_addition_keeps_them_apart(tmp_repo):
    """Two files in one patch — the old-path fallback must reset between them."""
    from core.ops.diff_ops import get_working_dir_diff_files

    commit_file(tmp_repo, "gone.txt", "bye\n", "add gone")
    os.remove(os.path.join(tmp_repo, "gone.txt"))
    with open(os.path.join(tmp_repo, "fresh.txt"), "w", encoding="utf-8", newline="") as f:
        f.write("hi\n")
    run_git(tmp_repo, "add", "-A")

    by_path = {f["path"]: f for f in get_working_dir_diff_files(tmp_repo)}
    assert [t for k, t in by_path["gone.txt"]["lines"] if k == "removed"] == ["bye"]
    assert [t for k, t in by_path["fresh.txt"]["lines"] if k == "added"] == ["hi"]


# ── Decoding git's output (audit) ─────────────────────────────────────────────
#
# `subprocess.run(text=True)` with no `encoding=` decodes in the OS codepage.
# On a Western Windows box that is cp1252, which has five *undefined* bytes —
# and 0x81 is one of them. "Ё" (U+0401, ordinary Russian) is UTF-8 D0 81, so a
# branch named with it made git's output undecodable.
#
# The failure was silent: subprocess decodes on a reader thread, so the error
# was printed there and the caller got `stdout = None` back instead of an
# exception. These tests use a real branch name rather than a mocked stream,
# because a mock would have passed against the bug.

YO = "\u0401"


def test_a_branch_git_names_in_cyrillic_still_appears_in_the_graph(repo_with_remote):
    """One undecodable name used to empty the whole local-branch read."""
    path, _bare = repo_with_remote
    commit_file(path, "b.txt", "b\n", "not pushed yet")
    run_git(path, "branch", f"fix-{YO}")

    tracker = GitTracker(path)
    tracker.open()
    commits, tip_map, _local_only, _remote, _total = tracker.graph_commits()

    labels = {n for names in tip_map.values() for n in names}
    assert f"fix-{YO}" in labels, f"the branch is missing from {sorted(labels)}"
    assert "main" in labels, "the other branches went with it"


def test_an_unpushed_commit_survives_an_oddly_named_branch(repo_with_remote):
    """
    The worst of it: local refs vanishing took the unpushed commits with them,
    so the graph told the user their work was already safely uploaded.
    """
    path, _bare = repo_with_remote
    commit_file(path, "b.txt", "b\n", "not pushed yet")
    run_git(path, "branch", f"fix-{YO}")

    tracker = GitTracker(path)
    tracker.open()
    commits, _tips, local_only, _remote, _total = tracker.graph_commits()

    assert "not pushed yet" in [c.message for c in commits]
    assert local_only, "nothing was reported as local-only"


def test_auto_stash_survives_an_oddly_named_branch(tmp_repo):
    """
    This one raised rather than returning ([], ""), so it escaped
    _NavigateWorker.run(): `finished` never fired and _panel_op_active stayed
    True, leaving the detail panel refusing every action for the session.
    """
    from core.ops import create_auto_stash

    run_git(tmp_repo, "checkout", "-q", "-b", f"fix-{YO}")
    with open(os.path.join(tmp_repo, "README.md"), "a", encoding="utf-8") as f:
        f.write("dirty\n")

    files, stash_id = create_auto_stash(tmp_repo)
    assert stash_id, "the stash was not created"
    assert "README.md" in files
