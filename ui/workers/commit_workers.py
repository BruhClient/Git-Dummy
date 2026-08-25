"""Background QThread worker classes for CommitViewPage."""
from __future__ import annotations

import os
import subprocess

from PyQt5.QtCore import QObject, pyqtSlot, pyqtSignal

from core.git_tracker import GitTracker
from core.ops.base_ops import _POPEN_FLAGS


class _CollabLoader(QObject):
    """Fetches collaborators on a worker thread, emits list to main thread."""
    finished = pyqtSignal(list)

    def __init__(self, path: str, token: str):
        super().__init__()
        self._path  = path
        self._token = token

    @pyqtSlot()
    def run(self):
        t = GitTracker(self._path)
        try:
            t.open()
            result = t.get_collaborators(self._token)
        except Exception:
            result = []
        finally:
            t.close()
        try:
            self.finished.emit(result)
        except RuntimeError:
            pass


class _Loader(QObject):
    # The trailing `object` carries a meta dict — {"error", "total", "shown", "limit"} —
    # rather than three more positional args on an already wide signal. `object`
    # sidesteps PyQt's dict type-marshalling across threads.
    finished = pyqtSignal(list, dict, set, set, set, set, object)  # commits, branch_tip_map, local_only, unpushed, stash_shas, remote_tip_shas, meta

    DEFAULT_LIMIT = 600

    def __init__(self, path: str, limit: int = DEFAULT_LIMIT):
        super().__init__()
        self._path = path
        self._limit = limit

    @pyqtSlot()
    def run(self):
        t = GitTracker(self._path)
        meta = {"error": "", "total": 0, "shown": 0, "limit": self._limit,
                "head_sha": "", "current_branch": ""}
        try:
            t.open()
            commits, branch_tip_map, local_only, remote_tip_shas, total = \
                t.graph_commits(max_count=self._limit)
            unpushed = t.get_unpushed_shas()
            from core.ops import (get_stash_commit_shas, has_uncommitted_changes,
                                  current_branch)
            stash_shas = get_stash_commit_shas(self._path)
            dirty = has_uncommitted_changes(self._path)
            is_mid_merge = os.path.exists(os.path.join(self._path, ".git", "MERGE_HEAD"))

            # Resolved here, unconditionally, and carried in `meta`. The handlers on
            # the other side used to call head_sha() and current_branch() themselves
            # while painting — three more git processes on the GUI thread per load.
            #
            # This is also the more correct value, not just the cheaper one: it is
            # HEAD as of the same moment as `commits`, so the marker can never point
            # at a commit that isn't in the list being drawn.
            head = t.head_sha()
            meta["head_sha"] = head
            meta["current_branch"] = current_branch(self._path)

            if dirty and not is_mid_merge and head:
                stash_shas = stash_shas | {head}
            meta["total"] = total
            meta["shown"] = len(commits)
        except Exception as e:
            # Still swallowed — a worker must never raise across the thread
            # boundary — but no longer discarded. An empty graph on its own made a
            # repo that failed to open look exactly like a repo with no commits.
            commits, branch_tip_map, local_only, unpushed, stash_shas, remote_tip_shas = [], {}, set(), set(), set(), set()
            meta["error"] = str(e) or e.__class__.__name__
        finally:
            t.close()
        try:
            self.finished.emit(commits, branch_tip_map, local_only, unpushed,
                               stash_shas, remote_tip_shas, meta)
        except RuntimeError:
            pass


class _CommitDetailWorker(QObject):
    # commit, detail, files, gen, stash_ref, stash_files
    finished = pyqtSignal(object, dict, list, int, str, list)

    def __init__(self, path: str, commit, gen: int):
        super().__init__()
        self._path   = path
        self._commit = commit
        self._gen    = gen

    @pyqtSlot()
    def run(self):
        t = GitTracker(self._path)
        stash_ref, stash_files = "", []
        try:
            t.open()
            detail = t.commit_detail(self._commit.sha)
            files  = t.commit_files(self._commit.sha)
            stash_ref, stash_files = self._stash_for(t)
        except Exception:
            detail, files = {}, []
        finally:
            t.close()
        self.finished.emit(self._commit, detail, files, self._gen,
                           stash_ref, stash_files)

    def _stash_for(self, t):
        """
        The unsaved-changes section's data, resolved here rather than while painting.

        The panel used to work this out itself inside `show_commit` — four git
        processes on the GUI thread, roughly 150 ms, every time someone clicked a
        commit. Clicking commits is the single most common thing anyone does in this
        app, so it was the worst-placed of all of them.
        """
        from core.ops import (get_stash_ref_for_commit, get_stash_diff_files,
                              has_uncommitted_changes, get_working_dir_diff_files)
        sha = self._commit.sha
        ref = get_stash_ref_for_commit(self._path, sha)
        if ref:
            return ref, get_stash_diff_files(self._path, ref)
        # Only HEAD can have live working-directory changes attributed to it.
        if sha == t.head_sha() and has_uncommitted_changes(self._path):
            return "", get_working_dir_diff_files(self._path)
        return "", []


class _VisibilityWorker(QObject):
    finished = pyqtSignal(str, str, bool)   # url, visibility, can_push

    def __init__(self, path: str, token: str):
        super().__init__()
        self._path  = path
        self._token = token

    @pyqtSlot()
    def run(self):
        t = GitTracker(self._path)
        try:
            t.open()
            url = t.remote_url()
            vis, can_push = t.repo_visibility(self._token)
        except Exception:
            url, vis, can_push = "", "", False
        finally:
            t.close()
        self.finished.emit(url, vis, can_push)


class _FetchWorker(QObject):
    finished = pyqtSignal(bool, str, str)   # changed, best_guess_pusher, error

    def __init__(self, path: str):
        super().__init__()
        self._path = path

    @pyqtSlot()
    def run(self):
        t = GitTracker(self._path)
        try:
            t.open()
            changed, author, error = t.fetch_with_author()
        except Exception as e:
            # A fetch that failed is not a fetch that found nothing.
            changed, author, error = False, "", str(e) or e.__class__.__name__
        finally:
            t.close()
        self.finished.emit(changed, author, error)


class _BranchCountWorker(QObject):
    """Counts unique commits per branch not reachable from the default branch."""
    finished = pyqtSignal(dict)   # {branch_name: unique_count}

    def __init__(self, path: str, branches: list, default_branch: str):
        super().__init__()
        self._path     = path
        self._branches = branches
        self._default  = default_branch

    @pyqtSlot()
    def run(self):
        from core.ops import branch_unique_count
        counts = {b: branch_unique_count(self._path, b, self._default)
                  for b in self._branches}
        self.finished.emit(counts)


class _UncommittedRefreshWorker(QObject):
    """
    Lightweight background poll: dirty-state check + live diff + stash fingerprint.

    `panel_sha` is the commit the detail panel is currently showing, or "" when it is
    closed. When set, this also resolves that commit's stash and file list, because
    the handler on the other end needs them to refresh the panel — and it used to get
    them by calling git itself, on the GUI thread, on every single tick: three
    processes, ~111 ms, every two seconds, for as long as the panel stayed open.

    Which is the exact thing this worker already existed to prevent. The comment
    below has said "so the main thread never shells out on every 2s poll" the whole
    time — about HEAD, while three other calls went straight out the front door.
    """
    # dirty, files, stash_id, head_sha, stash_ref, stash_files, panel_sha
    #
    # `panel_sha` comes back out again so the handler can tell whether the answer is
    # still about the commit on screen. A tick takes long enough for the user to
    # click a different commit while it runs, and without this the panel would draw
    # one commit's changes under another one's heading.
    finished = pyqtSignal(bool, list, str, str, str, list, str)
    # Emitted instead of `finished` when this tick has nothing truthful to report.
    #
    # The two bail-outs below deliberately do not emit `finished` — see the comments
    # there. But the caller wires `thread.quit` to `finished` alone, so a silent
    # bail-out left the QThread's event loop spinning forever, `_uncommitted_thread`
    # never cleared, and `_poll_uncommitted`'s "already running" guard true for the
    # rest of the session: the 2s poll died, silently, with no toast and no log.
    # Both bail-outs are routinely reachable — an unborn HEAD (`git init`, no commits
    # yet) and a repo folder that moved or is mid-sync.
    aborted = pyqtSignal()

    def __init__(self, path: str, panel_sha: str = ""):
        super().__init__()
        self._path = path
        self._panel_sha = panel_sha

    @pyqtSlot()
    def run(self):
        from core.ops import (has_uncommitted_changes, get_working_dir_diff_files,
                              get_stash_list_id, get_stash_ref_for_commit,
                              get_stash_diff_files)
        dirty = has_uncommitted_changes(self._path)
        files = get_working_dir_diff_files(self._path) if dirty else []
        stash_id = get_stash_list_id(self._path)

        # Only when a panel is actually open. Fetching data nobody will display
        # would move the waste onto this thread rather than remove it.
        stash_ref, stash_files = "", []
        if self._panel_sha:
            stash_ref = get_stash_ref_for_commit(self._path, self._panel_sha)
            if stash_ref:
                stash_files = get_stash_diff_files(self._path, stash_ref)
        # Resolve HEAD here (background thread) so the main thread never shells
        # out to `git rev-parse HEAD` on every 2s poll. Mirrors GitTracker.head_sha().
        try:
            # A timeout matters here as much as anywhere else: without one a wedged
            # git holds this worker thread open and the poll never ticks again.
            r = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self._path, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15,
                creationflags=_POPEN_FLAGS,
            )
            if r.returncode != 0:
                # Non-zero here means an unborn HEAD — a repo with no commits yet.
                self._abort()
                return
            head_sha = r.stdout.strip()
        except Exception:
            # Emitting head_sha="" would be a claim about HEAD, and the handler
            # compares it against the open panel's SHA — a mismatch silently stops
            # the panel refreshing. Skipping this tick is honest; the poll runs
            # again in 2s. `aborted` still has to fire so the thread can retire.
            self._abort()
            return
        try:
            self.finished.emit(dirty, files, stash_id, head_sha,
                               stash_ref, stash_files, self._panel_sha)
        except RuntimeError:
            pass

    def _abort(self):
        """Report "nothing to say this tick" so the thread can still shut down."""
        try:
            self.aborted.emit()
        except RuntimeError:
            pass


class _NavigateWorker(QObject):
    """Runs stash-save / checkout / stash-restore on a background thread."""
    finished = pyqtSignal(bool, str)   # ok, error_message

    def __init__(self, path: str, sha: str, current_head: str, discard: bool = False):
        super().__init__()
        self._path         = path
        self._sha          = sha
        self._current_head = current_head
        self._discard      = discard

    @pyqtSlot()
    def run(self):
        from core.ops import (
            has_uncommitted_changes, get_stash_ref_for_commit,
            drop_stash, create_auto_stash, pop_auto_stash,
            checkout_commit, apply_stash, reset_hard,
            discard_all_changes,
        )
        path = self._path
        sha  = self._sha

        created_stash_id = None
        if self._discard:
            ok, err = discard_all_changes(path)
            if not ok:
                self.finished.emit(False, f"discard-failed: {err}")
                return
        elif has_uncommitted_changes(path):
            if self._current_head:
                old_ref = get_stash_ref_for_commit(path, self._current_head)
                if old_ref:
                    drop_stash(path, old_ref)
            stashed_files, created_stash_id = create_auto_stash(path)
            if not created_stash_id and has_uncommitted_changes(path):
                self.finished.emit(False, "auto-save-failed")
                return

        ok, err = checkout_commit(path, sha)
        if not ok:
            if created_stash_id:
                pop_auto_stash(path, created_stash_id)
            self.finished.emit(False, err)
            return

        target_ref = get_stash_ref_for_commit(path, sha)
        if target_ref:
            if not apply_stash(path, target_ref):
                reset_hard(path)
                # apply_stash left the working tree mid-conflict; reset_hard
                # discarded that attempt, so the stash itself is no longer
                # recoverable in any useful state — drop it so it doesn't sit
                # in `git stash list` forever (matches the "couldn't be
                # restored" message shown to the user).
                drop_stash(path, target_ref)
                self.finished.emit(True, "stash-conflict")
                return

        self.finished.emit(True, "")


class _FirstCommitWorker(QObject):
    finished = pyqtSignal(bool)

    def __init__(self, path: str):
        super().__init__()
        self._path = path

    @pyqtSlot()
    def run(self):
        from core.ops import make_first_commit
        ok, _err = make_first_commit(self._path)
        self.finished.emit(ok)


class _CreateRepoWorker(QObject):
    finished = pyqtSignal(bool, str, str)   # success, error, clone_url

    def __init__(self, repo_path: str, repo_name: str, token: str, username: str,
                 private: bool = True, user_name: str = "", user_email: str = ""):
        super().__init__()
        self._path       = repo_path
        self._name       = repo_name
        self._token      = token
        self._username   = username
        self._private    = private
        self._user_name  = user_name
        self._user_email = user_email

    @pyqtSlot()
    def run(self):
        from core.ops import create_github_repo, push_to_github
        ok, err, clone_url = create_github_repo(self._name, self._private, self._token)
        if not ok:
            self.finished.emit(False, err, "")
            return
        ok, err = push_to_github(self._path, clone_url, self._username, self._token,
                                 self._user_name, self._user_email)
        self.finished.emit(ok, err, clone_url)
