from __future__ import annotations

from typing import Optional

import os
import re
import subprocess
import threading

import qtawesome as qta

from PyQt5.QtCore import Qt, QThread, QObject, QTimer, QFileSystemWatcher, pyqtSlot, pyqtSignal
from PyQt5.QtGui import QPainter, QColor, QBrush, QPen, QPixmap, QPainterPath, QFont
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QStackedWidget,
    QMessageBox,
)
from styles.theme import COLORS
from core.git_tracker import GitTracker, CommitInfo
from core.ops.base_ops import _POPEN_FLAGS
from core.ops import (current_branch, branch_for_commit,
                      has_uncommitted_changes, create_auto_stash,
                      pop_auto_stash, apply_stash, drop_stash,
                      checkout_commit, checkout_branch,
                      get_stash_files, get_stash_ref_for_commit,
                      get_branch_unique_commits)
from core.error_messages import friendly_error
from core import settings_store
from core.storage import collab_cache
from ui.canvas import SpatialCanvas, MiniMap, ORIENT_LR
from ui.panels import DetailPanel, ChangesPanel, PANEL_W as DETAIL_PANEL_W, CHANGES_W
from ui.panels.position_panel import PositionPanel
from ui.panels.settings_panel import SettingsPanel
from ui.panels.pr_panel import PullRequestsPanel

# ── Extracted submodules ──────────────────────────────────────────────────────
from ui.workers.commit_workers import (
    _CollabLoader, _Loader, _CommitDetailWorker, _VisibilityWorker,
    _FetchWorker, _UncommittedRefreshWorker, _NavigateWorker,
    _FirstCommitWorker, _CreateRepoWorker,
)
from ui.dialogs.github_connect import _GitHubConnectDialog
from ui.components.loading_overlay import _LoadingOverlay
from ui.components.no_remote_view import _NoRemoteView, _NoRemoteBanner
from ui.components.truncation_banner import _TruncationBanner
from ui.components.header_bar import _Header
from ui.components.zoom_bar import ZoomBar
from ui.components.legend import _Legend
from ui.components.collaborator_panel import (
    _person_color, CollaboratorPanel,
)
from ui.components.toast import _Toast
from ui.dialogs.conflict_dialog import (
    _numbered, _ConflictDialog, _PullDirtyDialog, _NavigateDirtyDialog, _MergeConflictDialog,
)
from ui.commit_view_widgets import _FilterPanel, _OrientBar, _TabBar, _CreateRemoteDialog
from ui.commit_view_pr import _PRMixin


def _compute_branch_depths(commits: list, local_tip_branch: dict,
                           default_branch: str = "main") -> dict[str, int]:
    """Return branch_name → nesting depth (0 = default branch, 1 = off default, 2 = off level-1, …)."""
    sha_to_branch = {c.sha: (local_tip_branch.get(c.sha) or c.branch) for c in commits}

    # For each branch record which branch it first diverged from.
    branch_parent: dict[str, str] = {}
    for commit in commits:
        if not commit.parents:
            continue
        cb = local_tip_branch.get(commit.sha) or commit.branch
        pb = sha_to_branch.get(commit.parents[0], "")
        if cb and pb and pb != cb and cb not in branch_parent:
            branch_parent[cb] = pb

    # Seed the default branch at depth 0.
    depths: dict[str, int] = (
        {default_branch: 0} if any(c.branch == default_branch for c in commits) else {}
    )

    # Iteratively assign depths from parents.
    changed = True
    while changed:
        changed = False
        for branch, parent in branch_parent.items():
            if branch not in depths and parent in depths:
                depths[branch] = depths[parent] + 1
                changed = True

    # Any branch still unknown → default to depth 1 (direct off main).
    for c in commits:
        if c.branch and c.branch not in depths:
            depths[c.branch] = 1

    return depths


def _git_err_msg(err: str, fallback: str) -> str:
    """
    Turn whatever `core/ops` returned into something a beginner can act on.

    Every path that puts `err` in front of a user goes through here. The rules live in
    `core/error_messages.py` — Qt-free, so they are unit-tested directly and shared
    with the dialogs instead of being re-derived as an `if "denied" in err` chain per
    handler, which is how the push and pull paths each ended up knowing about tokens
    while checkout, merge and revert knew about nothing.

    `fallback` should name the operation that failed ("Couldn't switch branch."), not
    guess at a cause: when nothing matches, git's own words are appended after it.
    """
    return friendly_error(err, fallback)


class CommitViewPage(_PRMixin, QWidget):
    _op_done        = pyqtSignal(bool, str, str, str, bool)  # ok, err, success_msg, fail_prefix, close_panel
    _push_done_sig      = pyqtSignal(bool, str, str, list, object)  # ok, err, branch, conflict_files, content
    _conflict_done_sig      = pyqtSignal(bool, str, str)         # ok, err, branch
    _merge_done_sig         = pyqtSignal(bool, str, list, str, str, object)  # ok, err, files, source, target, content
    _merge_resolve_done_sig = pyqtSignal(bool, str, str)             # ok, err, success_msg
    _pull_done_sig      = pyqtSignal(bool, str, str, list, bool)  # ok, err, success_msg, conflict_files, stash_conflict
    _auto_pull_done_sig = pyqtSignal(bool, str, str, str, str, str)  # ok, err, pulled, failed, stash_conflicts, blocked
    _create_done_sig= pyqtSignal(bool, str, str)             # ok, err, branch_name
    _checkout_branch_done_sig = pyqtSignal(bool, str, str)   # ok, err, branch
    _stash_done_sig = pyqtSignal(bool, str, list, object)   # ok, msg, conflict_files, conflict_content
    _init_done_sig  = pyqtSignal(str)                        # repo_path, after a silent auto-init
    # PR wizard signals (thread → main)
    _wizard_push_done_sig   = pyqtSignal(bool, str)          # ok, err
    _wizard_pr_done_sig     = pyqtSignal(bool, str)          # ok, err
    # PR merge conflict check (thread → main)
    _pr_conflict_check_sig      = pyqtSignal(bool, list, object, object)  # has_conflicts, files, content, pr
    _fork_done_sig              = pyqtSignal(bool, str)                  # ok, result
    _pr_conflict_check_err_sig  = pyqtSignal(str)                         # err
    # Emitted when repo access is denied (private / inaccessible) — carries repo path
    access_denied           = pyqtSignal(str)
    repo_forked             = pyqtSignal()        # emitted after fork so projects page can refresh
    simulation_requested    = pyqtSignal(str)     # chapter key for the guided tour

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tracker: Optional[GitTracker] = None
        self._thread:  Optional[QThread]    = None
        self._setup_ui()

    def _setup_ui(self):
        self.setStyleSheet(f"background: {COLORS['bg_primary']};")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._header = _Header()
        layout.addWidget(self._header)

        self._no_remote_banner = _NoRemoteBanner()
        self._no_remote_banner.hide()   # replaced by header status badge
        layout.addWidget(self._no_remote_banner)

        self._truncation_banner = _TruncationBanner()
        self._truncation_banner.hide()
        self._truncation_banner.show_more_requested.connect(self._on_show_more)
        layout.addWidget(self._truncation_banner)

        self._tab_bar = _TabBar()
        self._tab_bar.tab_changed.connect(self._switch_tab)
        self._header.set_center(self._tab_bar)

        self._content_stack = QStackedWidget()
        layout.addWidget(self._content_stack)

        self._canvas = SpatialCanvas()
        self._content_stack.addWidget(self._canvas)   # index 0 — Schema

        self._settings_panel = SettingsPanel()
        self._content_stack.addWidget(self._settings_panel)  # index 1 — Settings

        self._panel    = DetailPanel(self)
        self._panel.raise_()
        self._settings_panel._branch_protection_sig.connect(self._on_branch_protection_state)
        self._settings_panel.protected_branches_ready.connect(self._on_protected_branches)
        self._settings_panel.check_updates_requested.connect(self._on_check_updates_requested)

        self._changes_panel = ChangesPanel(self)
        self._changes_panel.raise_()



        self._position_panel = PositionPanel(self)
        self._position_panel.raise_()

        self._zoom_bar = ZoomBar(self._canvas, self)
        self._zoom_bar.raise_()

        self._minimap = MiniMap(self._canvas, self)
        self._minimap.raise_()

        self._orient_bar = _OrientBar(self)
        self._orient_bar.raise_()
        self._orient_bar.orientation_changed.connect(self._set_orientation)

        self._filter_panel = _FilterPanel(self)
        self._filter_panel.raise_()

        self._filter_panel.filter_changed.connect(self._apply_canvas_filter)

        self._filter_btn = QPushButton("⊟ Filter", self)
        self._filter_btn.setFixedHeight(34)
        self._filter_btn.setCursor(Qt.PointingHandCursor)
        self._filter_btn.setStyleSheet(f"""
            QPushButton {{
                background: {COLORS['bg_card']}; border: 1px solid {COLORS['border']};
                border-radius: 8px; color: {COLORS['text_muted']};
                font-size: 13px; padding: 0 12px;
            }}
            QPushButton:hover {{ color: {COLORS['text_primary']}; background: {COLORS['bg_hover']}; }}
            QPushButton:checked {{ color: {COLORS['accent']}; border-color: {COLORS['accent']}; }}
        """)
        self._filter_btn.setCheckable(True)
        self._filter_btn.clicked.connect(self.toggle_filter_panel)
        self._filter_btn.raise_()

        # PR Inbox — lives in the Collaboration tab (content stack index 2)
        self._pr_panel = PullRequestsPanel()
        self._pr_panel.pr_hovered.connect(self._canvas.set_pr_highlight)
        self._pr_panel.pr_cleared.connect(lambda: self._canvas.set_pr_highlight(set()))
        self._pr_panel.merge_requested.connect(self._on_pr_merge_requested)
        self._pr_panel.toast_requested.connect(lambda msg, kind: self._toast.show_message(msg, kind=kind, duration_ms=4000))
        self._pr_panel.graph_reload_requested.connect(self._on_pr_action_reload)
        self._pr_panel.help_requested.connect(self._open_pr_help)
        self._settings_panel.approval_count_ready.connect(self._pr_panel.set_approval_count)
        self._settings_panel.toast_requested.connect(
            lambda msg, kind: self._toast.show_message(msg, kind=kind, duration_ms=5000))
        self._settings_panel.upstream_pulled.connect(self._on_upstream_pulled)
        self._content_stack.addWidget(self._pr_panel)   # index 2 — Collaboration

        # PR Open Wizard — full-screen modal overlay
        from ui.dialogs.pr_open_wizard import PROpenWizard
        self._pr_wizard = PROpenWizard(self)
        self._pr_wizard.push_requested.connect(self._on_wizard_push)
        self._pr_wizard.pr_submitted.connect(self._on_wizard_pr_submit)
        self._pr_wizard.cancelled.connect(lambda: None)
        self._pr_wizard.raise_()

        self._conflict_dialog = _ConflictDialog(self)
        self._conflict_dialog._conflict_choice.connect(self._on_conflict_choice)
        self._conflict_dialog.raise_()

        self._pull_dirty_dialog = _PullDirtyDialog(self)
        self._pull_dirty_dialog._pull_dirty_choice.connect(self._on_pull_dirty_choice)
        self._pull_dirty_dialog.raise_()

        self._navigate_dirty_dialog = _NavigateDirtyDialog(self)
        self._navigate_dirty_dialog._navigate_dirty_choice.connect(self._on_navigate_dirty_choice)
        self._navigate_dirty_dialog.raise_()

        self._merge_conflict_dialog = _MergeConflictDialog(self)
        self._merge_conflict_dialog._merge_conflict_choice.connect(self._on_merge_conflict_choice)
        self._merge_conflict_dialog.raise_()

        self._loading = _LoadingOverlay(self)
        self._toast   = _Toast(self)
        self._loading.hide()

        self._github_connect_dialog = _GitHubConnectDialog(self)
        self._github_connect_dialog._connect_choice.connect(self._on_github_connect)
        self._github_connect_dialog.raise_()
        self._header.connect_requested.connect(self._on_connect_requested)
        self._header.help_requested.connect(self._open_visualizer_help)

        self._settings_loaded = False
        self._op_done.connect(self._on_branch_op_done)
        self._push_done_sig.connect(self._on_push_done)
        self._conflict_done_sig.connect(self._on_conflict_done)
        self._merge_done_sig.connect(self._on_merge_done)
        self._merge_resolve_done_sig.connect(self._on_merge_resolve_done)
        self._pull_done_sig.connect(self._on_pull_done)
        self._auto_pull_done_sig.connect(self._on_auto_pull_done)
        self._create_done_sig.connect(self._on_branch_create_done)
        self._checkout_branch_done_sig.connect(self._on_checkout_branch_done)
        self._stash_done_sig.connect(self._on_clear_stash_done)
        self._init_done_sig.connect(self._reload_after_init)
        # PR wizard / inbox signals
        self._wizard_push_done_sig.connect(self._on_wizard_push_done)
        self._wizard_pr_done_sig.connect(self._on_wizard_pr_done)
        self._pr_conflict_check_sig.connect(self._on_pr_conflict_check)
        self._pr_conflict_check_err_sig.connect(self._on_pr_conflict_check_err)
        self._fork_done_sig.connect(self._on_fork_done)
        self._pending_merge_pr: dict = {}

        self._orientation: str = ORIENT_LR
        self._author_display_map: dict[str, str] = {}
        self._filter_rebuilding: bool = False

        self._user: dict = {}
        self._pr_panel_loaded:      bool = False
        self._collab_thread:        Optional[QThread] = None
        self._collab_worker         = None
        self._pending_create_remote: bool = False
        self._create_remote_dlg                        = None
        self._fetch_thread:     Optional[QThread] = None
        self._detail_thread:    Optional[QThread] = None
        self._detail_gen: int   = 0
        self._vis_thread:       Optional[QThread] = None
        self._create_thread:    Optional[QThread] = None
        self._first_commit_thread: Optional[QThread] = None
        self._navigate_thread:  Optional[QThread] = None
        self._navigate_worker   = None
        self._nav_gen:          int  = 0
        self._navigating:       bool = False
        self._last_pull_branch: str  = ""
        self._last_dirty:       bool = False
        self._last_stash_id:    str  = ""
        self._uncommitted_thread: Optional[QThread] = None
        self._uncommitted_worker  = None
        self._update_thread: Optional[QThread] = None
        self._update_worker       = None
        self._commits: list = []
        self._collaborators: list = []
        self._collab_cache: dict[str, list[dict]] = {}
        self._you_shas: set = set()
        self._last_head_sha: str = ""
        self._last_commit_shas: tuple = ()
        self._last_branch_tips: dict = {}
        self._last_local_only: set = set()
        self._last_unpushed: set = set()
        self._last_stash_shas: set = set()
        self._local_tip_shas:   set  = set()
        self._local_tip_branch: dict = {}
        self._local_branch_tip: dict = {}   # {branch_name: sha} — all local refs
        self._remote_tip_shas:  set  = set()
        self._branch_head_shas: set  = set()
        self._protected_branches: set = set()
        self._can_push: bool = True
        self._branch_depths: dict    = {}
        self._jump_to_head:        bool = False
        self._jump_to_sha:         str  = ""    # specific SHA to jump to after canvas rebuild
        self._reload_from_remote:  bool = False
        self._last_remote_pusher:  str  = ""
        self._panel_op_active:     bool = False
        # How much history the graph asks for. Raised by the truncation banner's
        # "Show more"; reset per repo in load_repo().
        self._graph_limit:         int  = _Loader.DEFAULT_LIMIT
        # Last load failure, so a repeating fault doesn't re-toast every poll.
        self._last_load_error:     str  = ""
        # Set once the user knowingly saves an oversized file, so the warning does
        # not re-prompt on every subsequent save in the same session.
        self._oversize_ack:        bool = False
        # Credential files the user was warned about and chose to keep anyway.
        # Per path, not one flag for the session: clicking through on .env must not
        # silence a later id_rsa.
        self._risky_ack:           set  = set()
        # File subset chosen for the in-flight save, replayed if it hits a conflict
        # and has to be re-applied via save_stash_with_decisions.
        self._save_conflict_files = None
        self._pending_init_path: str  = ""
        self._current_tab:         str  = "schema"
        self._inflight: list = []   # keeps (thread, worker) pairs alive until C++ threads finish
        # Bumped by _stop_all_threads(). The raw daemon threads below aren't tracked
        # there, so this is how their results learn they belong to a repo we've left.
        self._op_epoch:            int  = 0
        # Branch the background auto-pull is currently holding off on because the
        # working tree is dirty. Remembered so the 30-second poll reports it once
        # rather than every tick; see _on_auto_pull_done.
        self._autopull_blocked_on: str  = ""

        self._poll_timer = QTimer()
        self._poll_timer.setInterval(30_000)
        self._poll_timer.timeout.connect(self._poll_remote)

        self._uncommitted_timer = QTimer()
        self._uncommitted_timer.setInterval(2_000)
        self._uncommitted_timer.timeout.connect(self._poll_uncommitted)

        # Desired-active state for the polling timers, so show/hideEvent can pause
        # them while the page isn't visible and restore exactly what should run.
        self._poll_wanted        = False
        self._uncommitted_wanted = False

        # Filesystem watcher — instant detection of any .git change
        self._fs_watcher = QFileSystemWatcher()
        self._fs_watcher.fileChanged.connect(self._on_git_file_changed)
        self._fs_watcher.directoryChanged.connect(self._on_git_dir_changed)

        # Short debounce so rapid multi-file git ops don't fire multiple reloads
        self._reload_debounce = QTimer()
        self._reload_debounce.setSingleShot(True)
        self._reload_debounce.setInterval(150)
        self._reload_debounce.timeout.connect(self._start_load)
        self._canvas.commit_clicked.connect(self._on_commit_clicked)
        self._canvas.contributor_badge_clicked.connect(self._on_collaborator_clicked)
        self._panel.panel_toggled.connect(lambda v: self._changes_panel.hide_panel() if not v else None)
        self._panel.file_selected.connect(self._changes_panel.show_file)
        self._panel.stash_file_selected.connect(
            lambda info: self._changes_panel.show_file(info, source="stash")
        )
        self._position_panel.jump_requested.connect(self._canvas.jump_to_commit)
        self._position_panel.pull_requested.connect(self._on_pull_branch)
        self._panel.navigate_requested.connect(self._on_navigate)
        self._panel.branch_create_requested.connect(self._on_branch_create)
        self._panel.push_requested.connect(self._on_push_branch)
        self._panel.pr_open_requested.connect(self._on_pr_open_requested)
        self._panel.pull_requested.connect(self._on_pull_branch)
        self._panel.sync_requested.connect(self._on_sync_branch)
        self._panel.merge_requested.connect(self._on_merge_branch)
        self._panel.save_stash_requested.connect(self._on_save_stash)
        self._panel.clear_stash_requested.connect(self._on_clear_stash)
        self._panel.hard_revert_requested.connect(self._on_hard_revert)
        self._panel.soft_revert_requested.connect(self._on_soft_revert)
        self._panel.delete_branch_requested.connect(self._on_delete_branch)
        self._panel.checkout_branch_requested.connect(self._on_checkout_branch)

    # ── Public ────────────────────────────────────────────────────────────

    def hideEvent(self, event):
        # Pause background polling while this page isn't visible so we don't run
        # a git fetch (30s) and three git subprocesses (2s) behind other pages.
        self._poll_timer.stop()
        self._uncommitted_timer.stop()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        # Restore only the timers that should be running for the loaded repo.
        if self._uncommitted_wanted:
            self._uncommitted_timer.start()
        if self._poll_wanted:
            self._poll_timer.start()

    def set_user(self, user: dict):
        self._user = user
        from core.ops.base_ops import set_commit_author
        name  = user.get("name") or user.get("login", "")
        login = user.get("login", "")
        email = user.get("email") or (f"{login}@users.noreply.github.com" if login else "")
        set_commit_author(name, email)

    def reset(self):
        """Full teardown — called on sign out."""
        from core.ops.base_ops import clear_commit_author
        clear_commit_author()
        self._stop_all_threads()
        if self._tracker:
            self._tracker.close()
            self._tracker = None
        if self._create_remote_dlg:
            self._create_remote_dlg.hide()
            self._create_remote_dlg = None
        self._pending_create_remote = False
        self._graph_limit = _Loader.DEFAULT_LIMIT
        self._last_load_error = ""
        self._truncation_banner.hide()
        self._thread = self._collab_thread = None
        self._commits = []
        self._collaborators = []
        self._you_shas = set()
        self._last_head_sha = ""
        self._last_commit_shas = ()
        self._last_branch_tips = {}
        self._last_local_only = set()
        self._last_unpushed = set()
        self._sha_to_branch: dict = {}
        self._user = {}
        self._poll_wanted        = False
        self._uncommitted_wanted = False
        self._poll_timer.stop()
        self._uncommitted_timer.stop()
        self._reload_debounce.stop()
        self._teardown_fs_watcher()
        self._canvas.load_graph([], {})
        self._changes_panel.hide_panel()
        self._panel.hide_panel()
        self._position_panel.clear()
        self._last_head_sha = ""
        self._header.set_repo("—")

    def _stop_all_threads(self):
        # 0. Retire this generation of work. The raw daemon threads started by the
        #    action handlers aren't in the tables below and can't be stopped, so
        #    instead they check this counter before emitting and drop their result
        #    if the page has moved on. Without it a merge started in one project
        #    lands in the next one: a success toast naming a branch that isn't on
        #    screen, a reload of the wrong graph, and flags cleared under whatever
        #    that project is currently doing.
        self._op_epoch += 1

        # 1. Disconnect all worker signals FIRST so no callbacks fire after this point
        for attr in ("_worker", "_collab_worker", "_fetch_worker",
                     "_detail_worker", "_vis_worker",
                     "_create_worker", "_first_commit_worker",
                     "_uncommitted_worker", "_navigate_worker"):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.finished.disconnect()
                except Exception:
                    pass

        # 2. Quit all threads and move them to _inflight so Python GC
        #    cannot delete the objects while the C++ thread is still running.
        for t_attr, w_attr in (
            ("_thread",             "_worker"),
            ("_collab_thread",      "_collab_worker"),
            ("_fetch_thread",       "_fetch_worker"),
            ("_detail_thread",      "_detail_worker"),
            ("_vis_thread",         "_vis_worker"),
            ("_navigate_thread",    "_navigate_worker"),
            ("_uncommitted_thread", "_uncommitted_worker"),
            ("_create_thread",      "_create_worker"),
            ("_first_commit_thread","_first_commit_worker"),
        ):
            t = getattr(self, t_attr, None)
            w = getattr(self, w_attr, None)
            if t and t.isRunning():
                t.quit()
                pair = [t, w]
                self._inflight.append(pair)
                t.finished.connect(lambda _=None, p=pair: self._drop_inflight(p))

        # 3. Reset anything a done-handler would have cleared. Step 1 guarantees no
        #    done-handler runs, so an operation caught in flight leaves its flags
        #    raised forever. A stuck _panel_op_active makes every panel action in
        #    the *next* project early-return: merge, push, checkout, revert, delete
        #    branch, save changes, navigate — all silently, with no toast and no log
        #    entry, until the app restarts. _navigating additionally freezes the
        #    uncommitted poll, so the changes panel stops updating too.
        self._panel_op_active  = False
        self._navigating       = False
        self._pending_merge_pr = {}
        # Per-project acknowledgements, not per-session ones: saying "save anyway"
        # to one project's big file or private key must not suppress the warning in
        # every later project.
        self._oversize_ack     = False
        self._risky_ack        = set()

    def _guarded(self, sig):
        """Bind a done-signal to the current op epoch.

        Returns a callable with the same arguments as `sig.emit`, which forwards to
        it only while the page is still on the repo the caller started from. The
        action handlers below run their git work on bare daemon threads that
        `_stop_all_threads` has no handle on, so this is the only thing standing
        between a slow merge and it reporting into whichever project is open when
        it finishes."""
        epoch = self._op_epoch

        def emit(*args):
            if epoch == self._op_epoch:
                sig.emit(*args)

        return emit

    def _drop_inflight(self, pair: list):
        try:
            self._inflight.remove(pair)
        except ValueError:
            pass

    def load_repo(self, repo_path: str):
        self._stop_all_threads()
        self._tab_bar._select("schema")

        # Clear the canvas and show the overlay immediately so the old project's
        # graph is never visible when this page becomes visible after the switch.
        self._canvas.load_graph([], {})
        self._pending_create_remote = False
        self._access_denied_shown = False
        # "Show more" is a per-repo decision — don't carry a raised limit (or a
        # stale banner) into the next project.
        self._graph_limit = _Loader.DEFAULT_LIMIT
        self._last_load_error = ""
        self._truncation_banner.hide()
        if self._create_remote_dlg:
            self._create_remote_dlg.hide()
            self._create_remote_dlg = None
        if getattr(self, "_fork_card", None):
            self._fork_card.hide()
        self._loading.show()
        self._loading.raise_()

        if self._tracker:
            self._tracker.close()

        self._commits        = []
        self._branch_tip_map = {}
        self._collaborators  = []
        self._you_shas       = set()
        self._last_commit_shas = ()
        self._last_head_sha    = ""
        self._last_branch_tips = {}
        self._last_local_only  = set()
        self._last_unpushed    = set()
        self._last_stash_shas  = set()
        self._sha_to_branch: dict = {}
        self._tracker = GitTracker(repo_path)
        self._panel.set_repo_path(repo_path)
        try:
            self._tracker.open()
        except Exception:
            # Not a git repo — auto-init silently then reload
            self._tracker = None
            self._pending_init_path = repo_path
            user_name  = self._user.get("name") or self._user.get("login", "")
            user_email = self._user.get("email", "")
            # Signal, not QTimer.singleShot: the timer would be created on this
            # worker thread, which has no event loop to run it. The epoch guard
            # matters more here than anywhere — the callback re-enters load_repo(),
            # so a slow init would drag the user back into a project they left.
            done = self._guarded(self._init_done_sig)
            def _auto_init():
                try:
                    from core.ops import init_repo
                    init_repo(repo_path, user_name, user_email)
                except Exception:
                    pass
                done(repo_path)
            import threading as _t
            _t.Thread(target=_auto_init, daemon=True).start()
            return

        self._header.set_repo(self._tracker.repo_name)
        self._header.set_local_path(repo_path)
        self._header.set_operation("")
        self._panel.hide_panel()
        self._filter_panel.hide()
        self._filter_panel.show_collaborators_loading()
        orientations = settings_store.get("repo_orientations", {})
        self._orientation = orientations.get(repo_path, ORIENT_LR)
        self._orient_bar.set_orientation(self._orientation)

        self._settings_loaded    = False
        self._pr_panel_loaded    = False
        self._can_push           = True
        token = self._user.get("access_token", "")
        self._settings_panel.setup(self._tracker, self._user, token)
        self._settings_loaded = True
        has_remote = self._tracker.has_remote()
        self._no_remote_banner.hide()
        self._header.set_connection_state(has_remote)
        if has_remote:
            self._header.set_url(self._tracker.remote_url())   # show URL immediately, badge loads async
            if token:
                self._start_visibility_check(token)
        else:
            self._header.set_url("")
        self._poll_timer.stop()
        self._poll_wanted = has_remote
        if has_remote:
            self._poll_timer.start()
            self._poll_remote()
        self._last_dirty    = False
        self._last_stash_id = ""
        self._autopull_blocked_on = ""
        self._uncommitted_wanted = True
        self._uncommitted_timer.start()
        self._setup_fs_watcher(self._tracker._repo.git_dir)

        if not has_remote:
            self._pending_create_remote = True
            self._show_create_remote_dialog(
                "Create GitHub Repository",
                "This repository isn't on GitHub yet. Create one to enable collaboration and backups.",
                self._tracker.repo_name,
            )
            return

        self._start_load(initial=True)
        self._load_collaborators()

    # ── Internal ──────────────────────────────────────────────────────────

    def _start_visibility_check(self, token: str):
        if self._vis_thread and self._vis_thread.isRunning():
            return
        self._vis_thread  = QThread()
        self._vis_worker  = _VisibilityWorker(self._tracker._path, token)
        self._vis_worker.moveToThread(self._vis_thread)
        self._vis_thread.started.connect(self._vis_worker.run)
        self._vis_worker.finished.connect(self._on_visibility_ready)
        self._vis_worker.finished.connect(self._vis_thread.quit)
        self._vis_thread.start()

    def _start_load(self, initial: bool = False):
        if not self._tracker:
            return
        if self._pending_create_remote:
            return

        # If a load is already running, queue another attempt instead of blocking
        if self._thread and self._thread.isRunning():
            self._reload_debounce.start()
            return

        # Only show the loading overlay on the very first open — background
        # refreshes (watcher / remote poll) update silently to avoid flicker
        if initial:
            self._loading.show()
            self._loading.raise_()

        self._thread = QThread()
        self._worker = _Loader(self._tracker._path, self._graph_limit)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.finished.connect(self._on_loaded)
        self._worker.finished.connect(self._thread.quit)
        self._thread.start()

    def _on_show_more(self):
        """Load the next tranche of history. Doubling keeps the clicks few on a big repo."""
        self._truncation_banner.set_loading()
        self._graph_limit *= 2
        self._last_commit_shas = ()     # force a rebuild; the SHA list is a superset
        self._start_load()

    def _on_visibility_ready(self, url: str, visibility: str, can_push: bool = True):
        self._header.set_url(url, visibility)
        self._can_push = can_push
        owner = self._tracker.repo_owner() if self._tracker else ""
        is_owner = bool(owner) and self._user.get("login", "") == owner
        if visibility == "not_found" and self._tracker and is_owner:
            self._loading.show()
            self._loading.raise_()
            self._pending_create_remote = True
            self._show_create_remote_dialog(
                "Remote Repository Deleted",
                f'The GitHub repository for "{self._tracker.repo_name}" no longer exists. Recreate it to restore your backup.',
                self._tracker.repo_name,
            )
            return
        if visibility == "not_found" and self._tracker and not is_owner:
            # GitHub hides private repos we can't see behind a 404. Since this
            # account doesn't own the repo, treat it as private / no access
            # rather than deleted: tell the user, then bounce back to projects
            # (main._on_access_denied removes the card).
            if not getattr(self, "_access_denied_shown", False):
                self._access_denied_shown = True
                from ui.dialogs import alert
                owner_txt = owner or "another account"
                alert(
                    self, "No access",
                    f'This repository is private and owned by {owner_txt}. '
                    f"Your current account doesn't have access to it, so it's "
                    f"being removed from your projects.",
                )
                self.access_denied.emit(self._tracker._path)
            return
        if can_push:
            role = "Owner" if is_owner else "Collaborator"
            self._settings_panel.set_role(role)
            if getattr(self, "_fork_card", None):
                self._fork_card.hide()
        elif not self._collaborators:
            self._settings_panel.set_role("Viewer")
        if not can_push and visibility and visibility != "not_found":
            self._show_fork_offer()

    def _show_fork_offer(self):
        if getattr(self, "_fork_card", None):
            self._fork_card.show()
            self._fork_card.raise_()
            return
        card = QWidget(self)
        card.setObjectName("forkCard")
        card.setAttribute(Qt.WA_StyledBackground, True)
        card.setStyleSheet(f"""
            #forkCard {{
                background: {COLORS['bg_card']};
                border: 1px solid {COLORS.get('warning', '#f59e0b')};
                border-radius: 10px;
            }}
        """)
        card.setFixedWidth(260)
        vl = QVBoxLayout(card)
        vl.setContentsMargins(14, 12, 14, 14)
        vl.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(6)
        warn_icon = QLabel()
        warn_icon.setPixmap(qta.icon("fa5s.eye", color=COLORS.get("warning", "#f59e0b")).pixmap(14, 14))
        warn_icon.setStyleSheet("background: transparent;")
        top.addWidget(warn_icon)
        title = QLabel("Viewing this repo")
        title.setStyleSheet(
            f"background: transparent; font-size: 13px; font-weight: 700;"
            f" color: {COLORS.get('warning', '#f59e0b')};"
        )
        top.addWidget(title)
        top.addStretch()
        close_btn = QPushButton("✕")
        close_btn.setFixedSize(20, 20)
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; border: none;
                color: {COLORS['text_muted']}; font-size: 12px; }}
            QPushButton:hover {{ color: {COLORS['text_primary']}; }}
        """)
        close_btn.clicked.connect(lambda: card.hide())
        top.addWidget(close_btn)
        vl.addLayout(top)
        body = QLabel("You can browse commits and diffs, but can't push changes.")
        body.setWordWrap(True)
        body.setStyleSheet(f"background: transparent; font-size: 12px; color: {COLORS['text_muted']};")
        vl.addWidget(body)
        fork_btn = QPushButton("Fork to your account")
        fork_btn.setCursor(Qt.PointingHandCursor)
        fork_btn.setFixedHeight(32)
        fork_btn.setStyleSheet(f"""
            QPushButton {{ background: {COLORS['accent']}; border: none; border-radius: 6px;
                color: {COLORS['text_on_accent']}; font-size: 13px; font-weight: 600;
                }}
            QPushButton:hover {{ background: {COLORS.get('accent_hover', COLORS['accent'])}; }}
        """)
        fork_btn.clicked.connect(lambda: (card.hide(), self._do_fork()))
        vl.addWidget(fork_btn)
        card.adjustSize()
        self._fork_card = card
        self._position_fork_card()
        card.show()
        card.raise_()

    def _position_fork_card(self):
        if not getattr(self, "_fork_card", None):
            return
        pw, margin = self.width(), 16
        cw = self._fork_card.width()
        self._fork_card.move(pw - cw - margin, 60)

    def _do_fork(self):
        if not self._tracker:
            return
        self._toast.show_message("Forking repository…", kind="loading")
        path = self._tracker._path
        token = self._user.get("access_token", "")
        login = self._user.get("login", "")
        import threading
        threading.Thread(
            target=self._fork_thread, args=(path, token, login), daemon=True
        ).start()

    def _fork_thread(self, path: str, token: str, login: str):
        from core.ops import fork_repo
        ok, result = fork_repo(path, token, login)
        self._fork_done_sig.emit(ok, result)

    def _on_fork_done(self, ok: bool, result: str):
        if ok:
            self._can_push = True
            if getattr(self, "_fork_card", None):
                self._fork_card.hide()
            # Clear stale collab cache for the old remote URL
            if self._tracker:
                old_key = self._tracker.remote_url()
                self._collab_cache.pop(old_key, None)
            self._toast.show_message("Forked! Switching to your fork…", kind="success", duration_ms=5000)
            self.repo_forked.emit()
            # Full reload — re-reads remote URL, header, settings, collabs, graph
            if self._tracker:
                self.load_repo(self._tracker._path)
        else:
            self._toast.show_message(result or "Fork failed.", kind="error", duration_ms=6000)

    def _poll_remote(self):
        if not self._tracker or not self._tracker.has_remote():
            return
        if self._fetch_thread and self._fetch_thread.isRunning():
            return
        self._fetch_thread  = QThread()
        self._fetch_worker  = _FetchWorker(self._tracker._path)
        self._fetch_worker.moveToThread(self._fetch_thread)
        self._fetch_thread.started.connect(self._fetch_worker.run)
        self._fetch_worker.finished.connect(self._on_fetch_done)
        self._fetch_worker.finished.connect(self._fetch_thread.quit)
        self._fetch_thread.start()

    # ── Update check worker ─────────────────────────────────────────────────────

    def _on_check_updates_requested(self):
        if self._update_thread and self._update_thread.isRunning():
            return
        from ui.workers.update_worker import _CheckUpdateWorker
        from version import __version__

        self._update_thread = QThread()
        self._update_worker = _CheckUpdateWorker(__version__)
        self._update_worker.moveToThread(self._update_thread)
        self._update_thread.started.connect(self._update_worker.run)
        self._update_worker.finished.connect(self._on_update_check_result)
        self._update_worker.finished.connect(self._update_thread.quit)
        self._update_thread.finished.connect(self._on_update_thread_done)
        self._update_thread.start()

    def _on_update_check_result(self, available: bool, version: str, url: str, download_url: str):
        from version import __version__
        if available:
            self._toast.show_message(
                f"Update available: v{version} — click the badge at the top to install",
                kind="info", duration_ms=6000,
            )
        elif version:
            self._toast.show_message(
                f"You're up to date (v{__version__})", kind="success", duration_ms=4000,
            )
        else:
            self._toast.show_message(
                "Couldn't check for updates — check your connection.",
                kind="error", duration_ms=6000,
            )

    def _on_update_thread_done(self):
        self._update_thread = None
        self._update_worker = None

    # ── Branch count worker ────────────────────────────────────────────────────

    def _on_branch_count_done(self, counts: dict):
        default = getattr(self._settings_panel, "_default_branch", "main")
        main_count = counts.get(default, counts.get("master", 0))
        self._header.set_count(main_count, default)

    # ── Fetch ──────────────────────────────────────────────────────────────────

    def _on_fetch_done(self, changed: bool, last_pusher: str = "", error: str = ""):
        self._last_remote_pusher = last_pusher
        if error:
            # Nothing to reload from — a failed fetch tells us nothing about the
            # remote, and reloading here would just redraw the same local state.
            return
        if changed:
            self._reload_from_remote = True

        # An operation in flight owns the graph. Reloading underneath a merge or a
        # checkout was the one thing this handler must not do — it already skips
        # auto-pull for that reason, then rebuilt the canvas anyway. The done-handler
        # for the running operation reloads when it finishes, and _reload_from_remote
        # survives until then.
        if self._panel_op_active or self._navigating:
            return

        if self._tracker:
            self._try_auto_pull()
        else:
            self._start_load()

    def _try_auto_pull(self):
        path = self._tracker._path
        done = self._guarded(self._auto_pull_done_sig)
        def _run():
            try:
                import subprocess as _sp
                from core.ops import has_uncommitted_changes, pull_ff, current_branch
                cur = current_branch(path)
                if cur == "HEAD":
                    done(True, "", "", "", "", "")
                    return
                dirty = has_uncommitted_changes(path)
                # Collect local branches that are behind their remote
                r = _sp.run(
                    ["git", "for-each-ref", "refs/heads/", "--format=%(refname:short) %(upstream:short) %(upstream:trackshort)"],
                    cwd=path, capture_output=True, text=True, timeout=5,
                    encoding="utf-8", errors="replace",
                    creationflags=_POPEN_FLAGS,
                )
                behind_branches = []
                all_local = []
                for line in (r.stdout or "").strip().splitlines():
                    parts = line.strip().split()
                    if not parts:
                        continue
                    all_local.append(parts[0])
                    if len(parts) >= 3 and parts[2] == "<":
                        behind_branches.append(parts[0])
                # Also check branches without tracking that have a matching origin/<name>
                for branch in all_local:
                    if branch in behind_branches:
                        continue
                    cnt = _sp.run(
                        ["git", "rev-list", "--count", f"{branch}..origin/{branch}"],
                        cwd=path, capture_output=True, text=True, timeout=5,
                        encoding="utf-8", errors="replace",
                        creationflags=_POPEN_FLAGS,
                    )
                    if cnt.returncode == 0 and cnt.stdout.strip() not in ("", "0"):
                        cnt2 = _sp.run(
                            ["git", "rev-list", "--count", f"origin/{branch}..{branch}"],
                            cwd=path, capture_output=True, text=True, timeout=5,
                            encoding="utf-8", errors="replace",
                            creationflags=_POPEN_FLAGS,
                        )
                        if cnt2.returncode != 0 or cnt2.stdout.strip() in ("", "0"):
                            behind_branches.append(branch)
                if not behind_branches:
                    done(True, "", "", "", "", "")
                    return
                pulled = []
                failed = []
                stash_conflicts = []
                blocked = []
                for branch in behind_branches:
                    if branch == cur and dirty:
                        # Skipping the checked-out branch while the working tree is
                        # dirty is correct — a fast-forward can clobber unsaved work,
                        # and the manual Pull offers three ways to handle that which
                        # nothing here can choose on the user's behalf. Reporting the
                        # skip is the part that was missing: this used to `continue`
                        # into a (True, no-pulls, no-failures) result, which reads as
                        # "nothing to do" all the way up to the toast, so the one
                        # branch the user is actually looking at silently stayed
                        # behind with no hint that anything had been held back.
                        blocked.append(branch)
                        continue
                    ok, err, stash_conflict = pull_ff(path, branch)
                    if ok:
                        pulled.append(branch)
                        if stash_conflict:
                            stash_conflicts.append(branch)
                    else:
                        failed.append((branch, err))
                first_err = failed[0][1] if failed else ""
                done(not failed, first_err,
                    ", ".join(pulled) if pulled else "",
                    ", ".join(b for b, _ in failed) if failed else "",
                    ", ".join(stash_conflicts) if stash_conflicts else "",
                    ", ".join(blocked) if blocked else "")
            except Exception:
                done(False, "", "", "", "", "")
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_auto_pull_done(self, ok: bool, err: str, pulled: str = "", failed: str = "",
                           stash_conflicts: str = "", blocked: str = ""):
        if pulled and stash_conflicts:
            self._toast.show_message(
                f"Synced: {pulled} — your stash conflicts with the new commits and wasn't re-applied.",
                kind="error", duration_ms=6000)
        elif pulled:
            self._toast.show_message(f"Synced: {pulled}", kind="success", duration_ms=4000)
        if not ok and err:
            # `detail=False`: this is the 30-second background sync, not something the
            # user asked for. A classified cause is worth interrupting them with; a
            # paragraph of git output they didn't invite is not.
            fallback = (f"Couldn't sync: {failed}" if failed
                        else "Auto-pull failed — pull manually to update.")
            self._toast.show_message(friendly_error(err, fallback, detail=False),
                                     kind="error", duration_ms=5000)
        # Last, so that on the rare tick where one branch synced and another was held
        # back, the held-back branch is the message left on screen — it is the one
        # with something for the user to do.
        #
        # Fires on the transition into the blocked state, not on every tick: this
        # runs behind a 30-second poll, and a branch stays blocked for as long as the
        # working tree is dirty, which can be all afternoon.
        if blocked and blocked != self._autopull_blocked_on:
            self._toast.show_message(
                f"Didn't sync '{blocked}' — you have unsaved changes. Open the "
                f"newest snapshot and use Pull latest to choose what happens to them.",
                kind="warning", duration_ms=8000)
        self._autopull_blocked_on = blocked
        self._start_load()

    def _find_nearest_surviving_ancestor(self, deleted_sha: str, new_sha_set: set) -> str:
        """BFS up the old commit graph from deleted_sha, returning the first
        ancestor SHA that exists in new_sha_set.  Uses self._commits (the
        pre-rebuild snapshot) so must be called before self._commits is updated.
        Returns "" if no surviving ancestor is found.
        """
        parent_map = {c.sha: c.parents for c in self._commits}
        visited: set = set()
        queue = [deleted_sha]
        while queue:
            sha = queue.pop(0)
            if sha in visited:
                continue
            visited.add(sha)
            if sha != deleted_sha and sha in new_sha_set:
                return sha          # nearest surviving ancestor
            queue.extend(p for p in parent_map.get(sha, []) if p not in visited)
        return ""

    def _handle_remote_deleted_commit(self, sha: str, new_sha_set: set):
        """Called when the commit currently open in the detail panel no longer
        exists after a remote fetch.  Hides the panel, queues a jump to the
        nearest surviving ancestor (or HEAD as fallback), and shows a toast.

        Any unsaved stash for the deleted SHA is silently orphaned — the user
        accepted this behaviour.
        """
        self._panel.hide_panel()

        target = self._find_nearest_surviving_ancestor(sha, new_sha_set)
        if target:
            self._jump_to_sha = target
        else:
            self._jump_to_head = True       # fallback: go to HEAD

        short  = sha[:7]
        dest   = target[:7] if target else "HEAD"
        pusher = self._last_remote_pusher
        if pusher:
            msg = f"Commit {short} was removed by {pusher} — moved to {dest}"
        else:
            msg = f"Commit {short} was removed from remote — moved to {dest}"
        self._toast.show_message(msg, kind="info", duration_ms=7000)

    def _setup_fs_watcher(self, git_dir: str):
        self._teardown_fs_watcher()
        paths = []
        for name in ("HEAD", "packed-refs", "ORIG_HEAD"):
            p = os.path.join(git_dir, name)
            if os.path.exists(p):
                paths.append(p)
        # Watch .git/ root and every directory under refs/ recursively
        # so loose ref updates (push, fetch, branch create) are caught at any depth
        for dirpath, dirnames, _ in os.walk(git_dir):
            rel = os.path.relpath(dirpath, git_dir)
            if rel == "." or rel.startswith("refs"):
                paths.append(dirpath)
            # Don't descend into object store — too many dirs, not useful
            dirnames[:] = [d for d in dirnames if d not in ("objects", "logs")]
        if paths:
            self._fs_watcher.addPaths(paths)

    def _teardown_fs_watcher(self):
        files = self._fs_watcher.files()
        dirs  = self._fs_watcher.directories()
        if files:
            self._fs_watcher.removePaths(files)
        if dirs:
            self._fs_watcher.removePaths(dirs)

    def _on_git_file_changed(self, path: str):
        if not self._tracker:
            return
        if not os.path.isdir(self._tracker._path):
            self._teardown_fs_watcher()
            return
        if os.path.exists(path) and path not in self._fs_watcher.files():
            self._fs_watcher.addPath(path)
        if self._navigating or self._panel_op_active:
            return
        self._header.set_operation(self._tracker.operation_in_progress())
        self._reload_debounce.start()

    def _on_git_dir_changed(self, path: str):
        if not self._tracker:
            return
        if not os.path.isdir(self._tracker._path):
            self._teardown_fs_watcher()
            return
        if self._navigating or self._panel_op_active:
            return
        self._header.set_operation(self._tracker.operation_in_progress())
        self._reload_debounce.start()

    def _start_create_repo(self, name: str, private: bool):
        if not self._tracker:
            return
        token      = self._user.get("access_token", "")
        username   = self._user.get("login", "")
        user_name  = self._user.get("name") or username
        user_email = self._user.get("email", "")
        if not token or not username:
            return
        if self._create_thread and self._create_thread.isRunning():
            return
        if self._create_remote_dlg:
            self._create_remote_dlg.set_creating(True)
        self._create_thread  = QThread()
        self._create_worker  = _CreateRepoWorker(
            self._tracker._path, name, token, username, private, user_name, user_email,
        )
        self._create_worker.moveToThread(self._create_thread)
        self._create_thread.started.connect(self._create_worker.run)
        self._create_worker.finished.connect(self._on_create_done)
        self._create_worker.finished.connect(self._create_thread.quit)
        self._create_thread.start()

    def _on_create_done(self, success: bool, error: str, clone_url: str):
        if not success:
            self._loading.hide()
            if self._create_remote_dlg:
                self._create_remote_dlg.set_error(error or "Something went wrong.")
            return
        # Success — close dialog, clear pending flag, proceed with normal load
        if self._create_remote_dlg:
            self._create_remote_dlg.hide()
            self._create_remote_dlg = None
        self._pending_create_remote = False
        self._tracker.close()
        self._tracker.open()
        token = self._user.get("access_token", "")
        self._header.set_url(self._tracker.remote_url())
        self._header.set_connection_state(True)
        if token:
            self._start_visibility_check(token)
        self._poll_wanted = True
        self._poll_timer.start()
        self._start_load(initial=True)
        self._load_collaborators()

    def _show_create_remote_dialog(self, title: str, subtitle: str, repo_name: str):
        if self._create_remote_dlg:
            self._create_remote_dlg.hide()
        dlg = _CreateRemoteDialog(self)
        dlg.setup(title, subtitle, repo_name)
        dlg.create_requested.connect(self._on_create_remote_requested)
        dlg.cancelled.connect(self._on_create_remote_cancelled)
        self._create_remote_dlg = dlg
        dlg.show()
        dlg.raise_()

    def _on_create_remote_requested(self, name: str, is_private: bool):
        self._start_create_repo(name, is_private)

    def _on_create_remote_cancelled(self):
        self._pending_create_remote = False
        if self._create_remote_dlg:
            self._create_remote_dlg.hide()
            self._create_remote_dlg = None
        path = self._tracker._path if self._tracker else ""
        self.access_denied.emit(path)

    def _on_loaded(self, commits: list[CommitInfo], branch_tip_map: dict,
                   local_only: set, unpushed: set, stash_shas: set = None,
                   remote_tip_shas: set = None, meta: object = None):
        meta = meta if isinstance(meta, dict) else {}

        if meta.get("error"):
            # The load failed, so `commits` is empty for a reason that has nothing
            # to do with the repo's contents. Blanking the canvas here would show
            # the user a lie, and falling through would offer to create a first
            # commit in a repo that already has plenty.
            self._loading.hide()
            # "warning" rather than "error" because the toast treats errors as
            # sticky (see _Toast.show_message) and this condition retries itself —
            # a permanent banner for a transient read failure is worse than useless.
            if meta.get("error") != self._last_load_error:
                self._last_load_error = meta.get("error", "")
                self._toast.show_message(
                    "Couldn't read this repository just now — still showing the "
                    "last view. It'll retry on its own.",
                    kind="warning", duration_ms=6000,
                )
            return
        self._last_load_error = ""

        self._truncation_banner.update_counts(
            int(meta.get("shown", len(commits))), int(meta.get("total", 0)))

        if not commits and self._tracker:
            self._make_first_commit()
            return

        new_shas = tuple(c.sha for c in commits)

        stash_shas = stash_shas or set()

        # Strip FF-merged branches via first-parent chain traversal.
        # c.branch is NOT yet set here (load_graph sets it later), so we walk
        # the default branch's first-parent ancestry using commit.parents.
        _dflt_now = getattr(self._settings_panel, "_default_branch", "main")
        _dflt_tip = next(
            (sha for sha, names in branch_tip_map.items() if _dflt_now in names),
            None,
        )
        _main_chain: set[str] = set()
        if _dflt_tip:
            _by_sha = {c.sha: c for c in commits}
            _cur = _dflt_tip
            while _cur and _cur in _by_sha:
                _main_chain.add(_cur)
                _p = _by_sha[_cur].parents
                _cur = _p[0] if _p else None
        _keep_names = {_dflt_now, f'origin/{_dflt_now}', 'main', 'master', 'origin/main', 'origin/master'}
        _ff = {
            name
            for sha, names in branch_tip_map.items()
            if sha in _main_chain
            for name in names
            if name not in _keep_names
        }
        if _ff:
            branch_tip_map = {
                sha: [n for n in names if n not in _ff]
                for sha, names in branch_tip_map.items()
            }
            branch_tip_map = {sha: ns for sha, ns in branch_tip_map.items() if ns}

        # Always rebuild local tip map — use subprocess, NOT GitPython, because
        # GitPython caches b.commit.hexsha in memory and returns stale SHAs after
        # back-to-back merges (e.g. A→B then immediately B→A).
        import subprocess as _sp
        _dflt = getattr(self._settings_panel, "_default_branch", "main")
        self._local_tip_shas   = set()
        self._local_tip_branch = {}
        self._local_branch_tip = {}
        try:
            _r = _sp.run(
                ["git", "for-each-ref",
                 "--format=%(objectname) %(refname:short)", "refs/heads/"],
                cwd=self._tracker._path, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=5,
                creationflags=_POPEN_FLAGS,
            )
            for _line in (_r.stdout or "").strip().splitlines():
                _parts = _line.strip().split(None, 1)
                if len(_parts) == 2:
                    sha, name = _parts[0], _parts[1]
                    self._local_tip_shas.add(sha)
                    self._local_branch_tip[name] = sha
                    # Prefer the default branch when two local branches share a tip SHA
                    # (e.g. new-branch created at main's tip before any new commits).
                    if sha not in self._local_tip_branch or name == _dflt:
                        self._local_tip_branch[sha] = name
        except Exception:
            pass
        self._real_local_branches = set(self._local_branch_tip.keys())

        # Auto-create virtual local tips for remote-only branches so every
        # branch shows a local tip indicator (hollow ring) in the graph.
        _local_names = set(self._local_branch_tip.keys())
        for sha, names in branch_tip_map.items():
            if sha in (remote_tip_shas or set()):
                for name in names:
                    if name not in _local_names:
                        self._local_tip_shas.add(sha)
                        self._local_branch_tip[name] = sha
                        if sha not in self._local_tip_branch:
                            self._local_tip_branch[sha] = name

        # _branch_head_shas must stay in sync before the early-return guard.
        # _branch_depths is computed AFTER load_graph (which sets commit.branch);
        # on early returns the old value is still valid since nothing changed.
        self._branch_head_shas = self._local_tip_shas

        # ── Remote deletion check ─────────────────────────────────────────────
        # Must run before the early-return guard so self._commits (old graph)
        # is still available for the ancestor BFS.
        if self._reload_from_remote:
            self._reload_from_remote = False
            panel_sha = getattr(self._panel, "_current_sha", "")
            _new_sha_set = {c.sha for c in commits}
            if (panel_sha
                    and getattr(self._panel, "_visible", False)
                    and panel_sha not in _new_sha_set
                    and not self._jump_to_head):
                self._handle_remote_deleted_commit(panel_sha, _new_sha_set)
        # ─────────────────────────────────────────────────────────────────────

        # Skip full canvas rebuild when nothing has changed
        if (new_shas == self._last_commit_shas
                and branch_tip_map == self._last_branch_tips
                and local_only == self._last_local_only
                and unpushed == self._last_unpushed
                and stash_shas == self._last_stash_shas):
            self._loading.hide()
            self._update_position_panel(commits, meta.get("head_sha"),
                                        meta.get("current_branch"))
            return

        is_initial = not bool(self._last_commit_shas)

        self._last_commit_shas = new_shas
        self._last_branch_tips = branch_tip_map
        self._last_local_only  = local_only
        self._last_unpushed    = unpushed
        self._last_stash_shas  = stash_shas

        self._commits        = commits
        self._branch_tip_map = branch_tip_map
        self._panel.set_stash_shas(stash_shas)
        # Use the ground-truth remote tip SHAs from git for-each-ref refs/remotes/
        # rather than a heuristic derived from branch_tip_map.  The heuristic
        # incorrectly excluded the actual remote tip when local is *behind* remote
        # (both SHAs share the same display name, and the newer remote SHA was
        # filtered out because it wasn't in local_tip_branch).
        self._remote_tip_shas: set[str] = remote_tip_shas or set()

        # Local tip is always the authoritative head — show the hollow ring on it
        # regardless of whether remote is ahead or behind. Actions and
        # head-tracking always follow the local tip.
        local_tip_visible: set[str] = set(self._local_tip_branch.keys())

        self._you_shas = self._compute_you_shas(commits)

        self._canvas.load_graph(commits, branch_tip_map,
                                you_shas=self._you_shas,
                                local_only_branches=local_only,
                                unpushed_shas=unpushed,
                                stash_shas=stash_shas,
                                orientation=self._orientation,
                                head_sha=self._last_head_sha or meta.get("head_sha", ""),
                                is_initial=is_initial,
                                local_tip_shas=local_tip_visible)
        # commit.branch is now set for all commits by load_graph.
        self._sha_to_branch = {c.sha: c.branch for c in commits}
        self._update_position_panel(commits, meta.get("head_sha"),
                                    meta.get("current_branch"))
        self._branch_depths = _compute_branch_depths(commits, self._local_tip_branch, _dflt)
        self._loading.hide()

        if self._jump_to_sha:
            target = self._jump_to_sha
            self._jump_to_sha = ""
            self._canvas.jump_to_commit(target)
        elif self._jump_to_head:
            self._jump_to_head = False
            head = meta.get("head_sha", "")
            if head:
                self._canvas.jump_to_commit(head)

        all_branches = sorted(
            {c.branch for c in commits if c.branch}
            | {n for names in branch_tip_map.values() for n in names if n}
        )

        self._filter_rebuilding = True
        self._filter_panel.set_branches(all_branches)

        # Branch list panel — count using effective_branch so FF-merged tips count
        # toward their own branch name, not the lane (main) they sit on.
        _lane_counts: dict[str, int] = {}
        for _c in commits:
            _tip = branch_tip_map.get(_c.sha, [])
            _nm  = [_n for _n in _tip if _n not in ('main', 'master')]
            _eff = _nm[0] if (_nm and _c.branch in ('main', 'master')) else _c.branch
            if _eff:
                _lane_counts[_eff] = _lane_counts.get(_eff, 0) + 1
        for _names in branch_tip_map.values():
            for _n in _names:
                if _n and _n not in _lane_counts:
                    _lane_counts[_n] = 0
        if _lane_counts:
            self._on_branch_count_done(_lane_counts)
        self._filter_rebuilding = False
        self._canvas.apply_commit_filter(set())

        if self._collaborators:
            self._place_contributor_badges()

    def _update_position_panel(self, commits: list, head_sha: str = None,
                               branch: str = None):
        """
        `head_sha` and `branch` come from the load worker, which resolved them on a
        background thread alongside `commits`. They default to None rather than "" so
        a caller with nothing to pass still gets a fresh read: "" is a real answer
        here (detached HEAD), and treating it as "not supplied" would send this
        looking up a value it had already been given.
        """
        if not self._tracker or self._current_tab != "schema":
            return
        if head_sha is None:
            head_sha = self._tracker.head_sha()
        if not head_sha or head_sha == self._last_head_sha:
            return
        head_commit = next((c for c in commits if c.sha == head_sha), None)
        if head_commit:
            if branch is None:
                branch = current_branch(self._tracker._path)
            if not branch:
                # Detached HEAD — use persistent sha→branch map built from the
                # last load_graph run (valid even in the early-return path where
                # fresh CommitInfo objects have branch="" before load_graph runs)
                branch = self._sha_to_branch.get(head_sha, "") or self._branch_for_head()
            avatar_url = self._avatar_url_for_author(head_commit.author)
            self._position_panel.load(head_commit.message, branch, head_commit.sha, head_commit.author, avatar_url)
            self._reposition_position()

            # Show pull button when HEAD branch is behind its remote tip
            commit_order = {c.sha: i for i, c in enumerate(commits)}
            local_sha = next((s for s, n in self._local_tip_branch.items() if n == branch), None)
            remote_sha = next(
                (s for s, names in self._last_branch_tips.items()
                 if branch in names and s not in self._local_tip_branch),
                None
            )
            is_behind = bool(local_sha and remote_sha and local_sha != remote_sha
                             and commit_order.get(remote_sha, 10**9)
                             < commit_order.get(local_sha, 10**9))
            self._position_panel.set_pull_state(is_behind)

        self._canvas.set_head_sha(head_sha)
        self._panel.set_head_sha(head_sha)
        self._last_head_sha = head_sha

    def _make_first_commit(self):
        if self._first_commit_thread and self._first_commit_thread.isRunning():
            return
        self._first_commit_thread  = QThread()
        self._first_commit_worker  = _FirstCommitWorker(self._tracker._path)
        self._first_commit_worker.moveToThread(self._first_commit_thread)
        self._first_commit_thread.started.connect(self._first_commit_worker.run)
        self._first_commit_worker.finished.connect(
            lambda ok: self._start_load() if ok else self._loading.hide()
        )
        self._first_commit_worker.finished.connect(self._first_commit_thread.quit)
        self._first_commit_thread.start()

    def _load_collaborators(self):
        token = self._user.get("access_token", "")
        if not token or not self._tracker:
            return

        cache_key = self._tracker.remote_url()
        if cache_key and cache_key in self._collab_cache:
            self._on_collabs_loaded(self._collab_cache[cache_key])
            return

        # On an in-memory miss, fall back to the on-disk TTL cache so the N+1
        # GitHub API fetch doesn't re-run on every app restart. If the entry is
        # fresh we're done; if stale, render it now and refresh in the background.
        if cache_key:
            disk_data, is_stale = collab_cache.get(cache_key)
            if disk_data is not None:
                self._on_collabs_loaded(disk_data)
                if not is_stale:
                    return

        if self._collab_thread and self._collab_thread.isRunning():
            return

        self._collab_thread  = QThread()
        self._collab_worker  = _CollabLoader(self._tracker._path, token)
        self._collab_worker.moveToThread(self._collab_thread)
        self._collab_thread.started.connect(self._collab_worker.run)
        self._collab_worker.finished.connect(self._on_collabs_fetched)
        self._collab_worker.finished.connect(self._collab_thread.quit)
        self._collab_thread.start()

    def _on_collabs_fetched(self, collabs: list[dict]):
        # Persist the raw API result (user-agnostic) to the disk cache before the
        # per-user enrichment in _on_collabs_loaded, so it can be reused next launch.
        if self._tracker:
            cache_key = self._tracker.remote_url()
            if cache_key:
                try:
                    collab_cache.save(cache_key, collabs)
                except Exception:
                    pass
        self._on_collabs_loaded(collabs)

    def _on_collabs_loaded(self, collabs: list[dict]):
        login = self._user.get("login", "")
        is_real_collab = bool(login) and any(c.get("login") == login for c in collabs)
        if login and not is_real_collab:
            nl = self._alpha(login)
            nn = self._alpha(self._user.get("name") or "")
            commit_count = sum(1 for c in self._commits
                               if (nl and nl == self._alpha(c.author))
                               or (nn and nn == self._alpha(c.author)))
            collabs = [{
                "login":         login,
                "avatar_url":    self._user.get("avatar_url", ""),
                "contributions": commit_count,
                "gh_name":       self._user.get("name") or login,
                "role":          "contributor" if commit_count else "viewer",
            }] + collabs
        owner = self._tracker.repo_owner() if self._tracker else ""
        for c in collabs:
            c["is_owner"] = (c.get("login") == owner)
            if c.get("login") == owner:
                c["role"] = "owner"
        self._collaborators = collabs
        if login:
            my_entry = next((c for c in collabs if c.get("login") == login), None)
            if my_entry:
                role = my_entry.get("role", "viewer")
                role_label = {"owner": "Owner", "admin": "Admin", "maintain": "Admin",
                              "write": "Collaborator", "contributor": "Contributor",
                              "viewer": "Viewer"}.get(role, "Viewer")
                self._settings_panel.set_role(role_label)

        if self._tracker:
            cache_key = self._tracker.remote_url()
            if cache_key:
                self._collab_cache[cache_key] = collabs

        token = self._user.get("access_token", "")
        if not self._settings_loaded and self._tracker:
            self._settings_panel.setup(self._tracker, self._user, token)
            self._settings_loaded = True
        self._settings_panel.load_collaborators(collabs, current_login=login)

        if self._commits:
            self._place_contributor_badges()

    def _on_branch_protection_state(self, branch: str, protected: bool):
        self._panel.set_branch_protection(branch if protected else None)

    def _on_protected_branches(self, branches: set):
        self._protected_branches = branches

    def _switch_tab(self, tab: str):
        if tab == "schema":
            self._content_stack.setCurrentIndex(0)
            for w in [self._zoom_bar, self._minimap, self._orient_bar, self._filter_btn]:
                w.show()
            if getattr(self, "_pos_panel_was_visible", False):
                self._position_panel.show()
                self._reposition_position()
        elif tab == "collaboration":
            if self._current_tab == "schema":
                self._pos_panel_was_visible = self._position_panel.isVisible()
            self._content_stack.setCurrentIndex(2)
            for w in [self._zoom_bar, self._minimap, self._orient_bar,
                      self._filter_btn, self._filter_panel, self._position_panel]:
                w.hide()
            self._panel.hide_panel()
            self._changes_panel.hide_panel()
            # Load inbox on first visit
            self._load_pr_inbox()
        else:
            # "settings"
            if self._current_tab == "schema":
                self._pos_panel_was_visible = self._position_panel.isVisible()
            self._content_stack.setCurrentIndex(1)
            for w in [self._zoom_bar, self._minimap, self._orient_bar,
                      self._filter_btn, self._filter_panel, self._position_panel]:
                w.hide()
            self._panel.hide_panel()
            self._changes_panel.hide_panel()
            # Initialise settings if collabs haven't loaded yet (e.g. no remote)
            if not self._settings_loaded and self._tracker:
                self._settings_panel.setup(
                    self._tracker, self._user,
                    self._user.get("access_token", ""),
                )
                self._settings_loaded = True
        self._current_tab = tab

    def _on_clear_stash(self, sha: str, stash_ref: str):
        if not self._tracker or self._panel_op_active:
            return
        self._panel_op_active = True
        path = self._tracker._path
        done = self._guarded(self._stash_done_sig)
        if stash_ref:
            self._toast.show_message("Clearing stash…", kind="loading")
            def _run():
                try:
                    from core.ops import drop_stash
                    ok = drop_stash(path, stash_ref)
                    err = "" if ok else "drop failed"
                except Exception as exc:
                    ok, err = False, str(exc)
                done(ok, "Stash cleared." if ok else err, [], {})
        else:
            self._toast.show_message("Discarding changes…", kind="loading")
            def _run():
                try:
                    from core.ops import discard_all_changes
                    ok, err = discard_all_changes(path)
                except Exception as exc:
                    ok, err = False, str(exc)
                done(ok, "Changes discarded." if ok else err, [], {})
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_clear_stash_done(self, ok: bool, msg: str, conflict_files: list, conflict_content: object):
        if ok:
            self._panel_op_active = False
            self._panel.unlock_actions()
            self._toast.show_message(msg, kind="success")
            self._panel.refresh_stash_section()
            self._start_load()
        elif msg == "save_conflict":
            branch = getattr(self._panel, "_action_branch", "")
            self._save_conflict_stash_ref = getattr(self._panel, "_stash_ref", "")
            self._merge_conflict_dialog.show_for_conflict(
                "stash", branch, conflict_files,
                prefetched_content=conflict_content or {},
                ours_label=f"on {branch} now", theirs_label="your saved changes")
            self._start_load()
        else:
            self._panel_op_active = False
            self._panel.unlock_actions()
            # The reassurance is the half that matters to a beginner, but on its
            # own there is nothing to act on and nothing to report — so say what
            # git said too, trimmed to one readable line.
            text = "Something went wrong — your changes are still safe. Try again."
            reason = (msg or "").strip().splitlines()
            if reason and reason[0]:
                detail = reason[0][:120]
                text = f"{text}\n{detail}"
            self._toast.show_message(text, kind="error", duration_ms=8000)
            self._start_load()

    def _on_connect_requested(self):
        if self._tracker:
            self._github_connect_dialog.show_near(self._tracker._path)

    def _open_visualizer_help(self):
        self.simulation_requested.emit("the_picture")

    def _open_pr_help(self):
        self.simulation_requested.emit("teamwork")

    def _on_github_connect(self, name: str, is_private: bool):
        if not self._tracker:
            return
        path       = self._tracker._path
        token      = self._user.get("access_token", "")
        username   = self._user.get("login", "")
        user_name  = self._user.get("name") or username
        user_email = self._user.get("email", "")
        if not token:
            self._toast.show_message("Not signed in to GitHub.", kind="error", duration_ms=6000)
            return
        self._toast.show_message("Connecting to GitHub…", kind="loading")
        done = self._guarded(self._push_done_sig)
        def _run():
            try:
                from core.ops import create_github_repo, push_to_github
                ok, err, clone_url = create_github_repo(name, is_private, token)
                if not ok:
                    done(False, err, "", [], {})
                    return
                ok2, err2 = push_to_github(path, clone_url, username, token, user_name, user_email)
                # empty branch signals "_on_push_done" this is a connect, not a push
                done(ok2, err2 if not ok2 else "", "", [], {})
            except Exception as exc:
                done(False, str(exc), "", [], {})
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _reload_after_init(self, path: str):
        self._pending_init_path = ""
        self.load_repo(path)

    def _on_merge_branch(self, source: str, target: str):
        if not self._tracker or self._panel_op_active:
            return
        # `_last_head_sha` rather than a fresh call: the very next condition already
        # trusts `_last_dirty`, which comes from the same 2-second poll, so a live
        # read here bought no extra accuracy — it only bought a 40 ms freeze on the
        # click. Both are cleared to "" by every operation that moves HEAD, and the
        # fallback covers that gap.
        head_sha = self._last_head_sha or self._tracker.head_sha()
        if self._last_dirty or head_sha in self._last_stash_shas:
            self._toast.show_message(
                "Save or clear your unsaved changes before merging.",
                kind="warning", duration_ms=5000,
            )
            return
        self._panel_op_active = True
        self._navigating = True
        self._reload_debounce.stop()
        self._toast.show_message("Merging…", kind="loading")
        path = self._tracker._path
        done = self._guarded(self._merge_done_sig)
        def _run():
            try:
                from core.ops import merge_branch, checkout_branch
                from core.ops import current_branch as _cur

                if _cur(path) != target:
                    ok_co, err_co = checkout_branch(path, target)
                    if not ok_co:
                        done(False, err_co, [], source, target, {})
                        return
                git_source = source if source in self._real_local_branches else f"origin/{source}"
                ok, err, files, content = merge_branch(path, git_source)
            except Exception as exc:
                ok, err, files, content = False, str(exc), [], {}
            done(ok, err, files, source, target, content)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_upstream_pulled(self):
        """New commits arrived from the forked-from project — redraw the graph."""
        self._last_branch_tips = {}
        self._last_head_sha    = ""
        self._start_load()

    def _on_checkout_branch(self, branch: str):
        """Switch onto a teammate's branch so the user can actually work on it."""
        if not self._tracker or self._panel_op_active:
            return
        # Same reasoning as _on_merge_branch: paired with `_last_dirty`, which is
        # polled, so a fresh read here only added latency.
        head_sha = self._last_head_sha or self._tracker.head_sha()
        if self._last_dirty or head_sha in self._last_stash_shas:
            self._toast.show_message(
                "Save or clear your unsaved changes before switching branches.",
                kind="warning", duration_ms=5000,
            )
            self._panel.unlock_actions()
            return
        self._panel_op_active = True
        self._navigating = True
        self._reload_debounce.stop()
        self._toast.show_message(f"Switching to '{branch}'…", kind="loading")
        path = self._tracker._path
        done = self._guarded(self._checkout_branch_done_sig)

        def _run():
            try:
                from core.ops import checkout_tracking_branch
                ok, err = checkout_tracking_branch(path, branch)
            except Exception as exc:
                ok, err = False, str(exc)
            done(ok, err, branch)

        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_checkout_branch_done(self, ok: bool, err: str, branch: str):
        self._panel_op_active = False
        self._navigating = False
        if ok:
            self._toast.show_message(
                f"You're now working on '{branch}'.", kind="success", duration_ms=5000)
            self._panel.hide_panel()
            self._last_branch_tips = {}
            self._last_head_sha    = ""
            self._panel.unlock_actions()
            self._start_load()
            return
        # No `{err}` in the fallback: _git_err_msg appends git's own words itself when
        # it can't classify the failure, and spelling them twice reads as a stutter.
        msg = _git_err_msg(err, f"Couldn't switch to '{branch}'.")
        self._toast.show_message(msg, kind="error", duration_ms=6000)
        self._panel.unlock_actions()

    def _on_merge_done(self, ok: bool, err: str, files: list, source: str, target: str, content: object):
        if ok:
            self._panel_op_active = False
            self._navigating = False
            self._pr_panel_loaded = False
            if err in ("already_up_to_date",) or err.startswith("already_merged:"):
                self._toast.show_message(
                    f"'{source}' is already fully merged into '{target}'.", kind="success", duration_ms=5000)
            elif err.startswith("empty_branch_deleted:"):
                deleted = err.split(":", 1)[1]
                self._toast.show_message(
                    f"'{deleted}' had no commits — branch deleted.", kind="success", duration_ms=5000)
            else:
                self._toast.show_message(
                    f"Merged '{source}' into '{target}'.", kind="success", duration_ms=5000)
            self._panel.hide_panel()
            self._last_branch_tips = {}
            self._last_head_sha    = ""
            self._panel.unlock_actions()
            self._start_load()
        elif err == "merge_conflict":
            self._merge_conflict_dialog.show_for_conflict(
                source, target, files, prefetched_content=content or {},
                ours_label=f"yours ({target})", theirs_label=f"theirs ({source})")
        else:
            self._panel_op_active = False
            self._navigating = False
            if err.startswith("fetch_failed:"):
                # Sync couldn't reach GitHub. Nothing was merged, so say that
                # rather than blaming the merge.
                raw = _git_err_msg(err.split(":", 1)[1].strip(), "")
                msg = ("Couldn't reach GitHub to sync — nothing was changed. "
                       "Check your connection and try again.")
                if raw:
                    msg += " (" + raw + ")"
            else:
                msg = _git_err_msg(err, "Merge failed — try again or check for conflicting changes.")
            self._toast.show_message(msg, kind="error", duration_ms=6000)
            self._panel.unlock_actions()

    def _on_merge_conflict_choice(self, decisions, source: str, target: str):
        # The dialog outlives the page's tracker if the user switches repo or signs
        # out while it is open — resolving into a torn-down page raises AttributeError
        # and leaves _panel_op_active stuck True, deadlocking every panel action.
        if self._tracker is None:
            self._panel_op_active = False
            self._navigating = False
            self._pending_merge_pr = {}
            return
        path = self._tracker._path
        if decisions is None:
            self._panel_op_active = False
            self._navigating = False
            self._pending_merge_pr = {}
            self._panel.unlock_actions()
            return
        # decisions is a dict {filepath: "ours"|"theirs"}
        done = self._guarded(self._merge_resolve_done_sig)
        if source == "stash":
            stash_ref = getattr(self, "_save_conflict_stash_ref", "")
            def _run():
                try:
                    from core.ops import save_stash_with_decisions
                    ok, err = save_stash_with_decisions(path, stash_ref, "saved changes",
                                                       decisions, self._save_conflict_files)
                except Exception as exc:
                    ok, err = False, str(exc)
                done(ok, err, "Changes saved as commit.")
            import threading as _threading
            _threading.Thread(target=_run, daemon=True).start()
            return
        def _run():
            try:
                from core.ops import merge_with_decisions, checkout_branch
                from core.ops import _run as git_run
                cur = current_branch(path)
                switched = False
                if cur != target:
                    ok_co, err_co = checkout_branch(path, target)
                    if not ok_co:
                        done(False, err_co, "")
                        return
                    switched = True
                git_source = source if source.startswith("origin/") or source in self._real_local_branches else f"origin/{source}"
                ok, err = merge_with_decisions(path, git_source, decisions)
                is_pr_merge = bool(self._pending_merge_pr)
                if ok and source.startswith("origin/"):
                    push_branch = source.removeprefix("origin/")
                    push_ok, push_err = git_run(path, ["git", "push", "origin", push_branch], timeout=30)
                    if not push_ok:
                        ok, err = False, push_err
                elif ok and is_pr_merge:
                    push_ok, push_err = git_run(path, ["git", "push", "origin", target], timeout=30)
                    if not push_ok:
                        ok, err = False, push_err
                    self._pending_merge_pr = {}
                if switched:
                    checkout_branch(path, cur)
            except Exception as exc:
                ok, err = False, str(exc)
            msg = f"Merged '{source}' into '{target}'."
            done(ok, err, msg)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_merge_resolve_done(self, ok: bool, err: str, success_msg: str):
        self._panel_op_active = False
        self._navigating = False
        if ok:
            self._pr_panel_loaded = False
            self._toast.show_message(success_msg, kind="success", duration_ms=5000)
            self._start_load()
            if self._current_tab == "collaboration":
                self._pr_panel._do_refresh()
        else:
            msg = _git_err_msg(err, "Couldn't finish the merge — try again.")
            self._toast.show_message(msg, kind="error", duration_ms=6000)
        self._panel.unlock_actions()

    def _on_pr_action_reload(self):
        self._pr_panel_loaded = False
        self._poll_remote()

    # ── Private-file guard ────────────────────────────────────────────────────

    @staticmethod
    def _name_list(items) -> str:
        """"a, b and 2 more" — keeps a long list from filling the dialog."""
        names = [n for n, _state in items]
        head = ", ".join(names[:3])
        return head + (f" and {len(names) - 3} more" if len(names) > 3 else "")

    def _risky_body(self, risky: list, verb: str) -> str:
        """Plain-language explanation, honest about what can and cannot be undone."""
        many = len(risky) > 1
        body = (f"{self._name_list(risky)}\n\n"
                f"{'These look' if many else 'This looks'} like "
                f"{'they hold' if many else 'it holds'} a password or key. Anyone who "
                f"can see this project on GitHub could read "
                f"{'them' if many else 'it'}.")

        published = [n for n, s in risky if s == "published"]
        tracked   = [n for n, s in risky if s == "tracked"]
        if published:
            # The one case nothing here can fix. Saying "protected" would be a lie.
            p_many = len(published) > 1
            body += (f"\n\n{self._name_list([(n, '') for n in published])} "
                     f"{'are' if p_many else 'is'} already on GitHub — anyone who has "
                     f"seen {'them' if p_many else 'it'} still has the contents. Change "
                     f"the password or key {'they hold' if p_many else 'it holds'}. "
                     f"Keeping {'them' if p_many else 'it'} private below stops future "
                     f"uploads, but can't undo what's already there.")
        if tracked:
            t_many = len(tracked) > 1
            body += (f"\n\n{self._name_list([(n, '') for n in tracked])} "
                     f"{'are' if t_many else 'is'} already being tracked, so this also "
                     f"stops that. Your own {'copies stay' if t_many else 'copy stays'} "
                     f"on your computer.")
        return body + f"\n\nOr {verb} anyway?"

    def _confirm_risky(self, path: str, risky: list, verb: str, title: str):
        """Ask before a credential file goes any further.

        Returns the paths the user chose to protect, or None if they cancelled. An
        empty list means "carry on unprotected" — they were told and said yes.
        """
        from ui.dialogs.confirm_dialog import ConfirmDialog
        dlg = ConfirmDialog(
            self,
            title=title,
            body=self._risky_body(risky, verb),
            confirm_text=f"{verb.capitalize()} anyway",
            danger=True,
            alt_text="Keep it private",
        )
        result = dlg.exec_()
        if result == ConfirmDialog.Alt:
            names = [n for n, _s in risky]
            try:
                from core.ops import protect_files
                ok, err = protect_files(path, names)
            except Exception as exc:
                ok, err = False, str(exc)
            if not ok:
                self._toast.show_message(
                    _git_err_msg(err, "Couldn't update .gitignore."),
                    kind="error", duration_ms=6000)
                return None
            self._toast.show_message(
                f"{self._name_list(risky)} will stay on your computer.",
                kind="success", duration_ms=5000)
            return names
        if result != ConfirmDialog.Accepted:
            return None
        # Told and accepted — don't nag again for these paths this session.
        self._risky_ack.update(n for n, _s in risky)
        return []

    def _confirm_risky_push(self, path: str, branch: str) -> bool:
        """Last gate before a secret becomes public. True if the push should go on.

        Catches what the save gate can't: a credential committed before this check
        existed, by an older build or by git on the command line. Those appear in
        neither `git status` nor the changes panel."""
        try:
            from core.ops import unpublished_risky_files
            risky = [(n, s) for n, s in unpublished_risky_files(path, branch)
                     if n not in self._risky_ack]
        except Exception:
            return True         # never block a push because the check itself broke
        if not risky:
            return True
        protected = self._confirm_risky(
            path, risky, verb="upload", title="Upload a private file?")
        if protected is None:
            self._panel.unlock_actions()
            return False
        if protected:
            # Untracking staged a removal; it has to be committed or the next push
            # would still carry the file.
            from core.ops import _run as git_run
            git_run(path, ["git", "commit", "-m",
                           "stop tracking private files"], timeout=30)
        return True

    def _on_save_stash(self, sha: str, stash_ref: str, message: str, branch: str = "",
                       files=None):
        if not self._tracker or self._panel_op_active:
            return
        path = self._tracker._path

        # Credentials first — a leaked key outranks a large file. Unlike the size
        # check below, this one is per-path: acknowledging .env must not silence a
        # later id_rsa.
        try:
            from core.ops import risky_files
            risky = [(n, s) for n, s in risky_files(path, only=files)
                     if n not in self._risky_ack]
        except Exception:
            risky = []
        if risky:
            protected = self._confirm_risky(
                path, risky, verb="save", title="This looks like a private file")
            if protected is None:
                self._panel.unlock_actions()
                return
            if protected and files:
                # Those paths are ignored now; leaving them in the subset would ask
                # git to commit a file it no longer tracks.
                keep = {p.replace("\\", "/") for p in protected}
                files = [f for f in files if f.replace("\\", "/") not in keep]

        # Catch files GitHub will reject *before* they enter history. Once a 100 MB
        # file is committed and pushed, the only removal tool in this app is Hard
        # Revert, which force-pushes — so the warning has to come first.
        try:
            from core.ops import oversized_files
            big = oversized_files(path)
        except Exception:
            big = []
        if big and not self._oversize_ack:
            names = ", ".join(f"{n} ({s / 1024 / 1024:.0f} MB)" for n, s in big[:3])
            if len(big) > 3:
                names += f" and {len(big) - 3} more"
            from ui.dialogs.confirm_dialog import ConfirmDialog
            dlg = ConfirmDialog(
                self,
                title="That's a very large file",
                body=(f"{names} — GitHub refuses files over 100 MB, so saving this "
                      f"could stop you uploading later. You can cancel and remove it, "
                      f"or add it to .gitignore.\n\nSave it anyway?"),
                confirm_text="Save anyway",
                danger=True,
            )
            if dlg.exec_() != ConfirmDialog.Accepted:
                self._panel.unlock_actions()
                return
            self._oversize_ack = True

        self._save_conflict_files = files
        self._panel_op_active = True   # block poll so stash section stays visible
        done = self._guarded(self._stash_done_sig)
        def _run():
            try:
                from core.ops import save_stash_as_commit
                ok, err, cf, cc = save_stash_as_commit(path, stash_ref, message, branch, files)
            except Exception as exc:
                ok, err, cf, cc = False, str(exc), [], {}
            done(ok, "Changes saved as commit." if ok else err, cf, cc)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_sync_branch(self, branch: str):
        if not self._tracker or self._panel_op_active:
            return
        self._panel_op_active = True
        self._navigating = True
        self._reload_debounce.stop()
        self._toast.show_message("Syncing with remote…", kind="loading")
        path = self._tracker._path
        done = self._guarded(self._merge_done_sig)
        def _run():
            try:
                from core.ops import _run as git_run, merge_branch, checkout_branch
                cur = current_branch(path)
                switched = False
                if cur != branch:
                    ok_co, err_co = checkout_branch(path, branch)
                    if not ok_co:
                        done(False, err_co, [], f"origin/{branch}", branch, {})
                        return
                    switched = True
                old_head = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=path, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=5,
                    creationflags=_POPEN_FLAGS,
                ).stdout.strip()
                # A failed fetch used to fall straight through to merging whatever
                # origin/<branch> happened to be cached, so an offline sync reported
                # a push error (or "already up to date") instead of saying it never
                # reached GitHub.
                fetch_ok, fetch_err = git_run(path, ["git", "fetch", "origin"], timeout=30)
                if not fetch_ok:
                    if switched:
                        checkout_branch(path, cur)
                    done(False, "fetch_failed:" + (fetch_err or ""), [],
                         f"origin/{branch}", branch, {})
                    return
                ok, err, files, content = merge_branch(path, f"origin/{branch}")
                if ok:
                    push_ok, push_err = git_run(path, ["git", "push", "origin", branch], timeout=30)
                    if not push_ok:
                        ok, err = False, push_err
                if ok and old_head:
                    from core.ops import migrate_stash_after_pull
                    migrate_stash_after_pull(path, old_head)
                if switched:
                    checkout_branch(path, cur)
            except Exception as exc:
                ok, err, files, content = False, str(exc), [], {}
            done(ok, err, files, f"origin/{branch}", branch, content)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_pull_branch(self, branch: str):
        if not self._tracker or self._panel_op_active:
            return
        from core.ops import has_uncommitted_changes
        if has_uncommitted_changes(self._tracker._path):
            self._panel.unlock_actions()
            self._pull_dirty_dialog.show_for_branch(branch)
        else:
            self._panel_op_active = True
            self._reload_debounce.stop()
            self._do_clean_pull(branch)

    def _do_clean_pull(self, branch: str):
        self._last_pull_branch = branch
        self._toast.show_message("Pulling…", kind="loading")
        path = self._tracker._path
        done = self._guarded(self._pull_done_sig)
        def _run():
            try:
                from core.ops import pull_ff
                ok, err, stash_conflict = pull_ff(path, branch)
            except Exception as exc:
                ok, err, stash_conflict = False, str(exc), False
            done(ok, err, f"Pulled latest '{branch}'.", [], stash_conflict)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_pull_dirty_choice(self, choice: str, branch: str):
        if choice == "cancel":
            self._panel.unlock_actions()
            return
        self._last_pull_branch = branch
        self._panel_op_active = True
        self._navigating = True
        self._reload_debounce.stop()
        self._toast.show_message("Pulling…", kind="loading")
        path = self._tracker._path
        done = self._guarded(self._pull_done_sig)
        if choice == "stash_pull":
            success_msg = f"Stash re-applied on top of '{branch}'."
            def _run():
                try:
                    from core.ops import pull_stash_apply
                    ok, err = pull_stash_apply(path, branch)
                except Exception as exc:
                    ok, err = False, str(exc)
                done(ok, err, success_msg, [], False)
        elif choice == "save_merge":
            success_msg = f"Saved changes merged with '{branch}'."
            def _run():
                try:
                    from core.ops import pull_save_merge
                    ok, err, cfiles = pull_save_merge(path, branch)
                except Exception as exc:
                    ok, err, cfiles = False, str(exc), []
                done(ok, err, success_msg, cfiles, False)
        else:  # discard_pull
            success_msg = f"Pulled '{branch}' — local changes discarded."
            def _run():
                try:
                    from core.ops import pull_discard
                    ok, err = pull_discard(path, branch)
                except Exception as exc:
                    ok, err = False, str(exc)
                done(ok, err, success_msg, [], False)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_pull_done(self, ok: bool, err: str, success_msg: str, conflict_files: list,
                      stash_conflict: bool = False):
        self._panel_op_active = False
        self._navigating = False
        if ok:
            if stash_conflict:
                self._toast.show_message(
                    f"{success_msg} Your stash conflicts with the new commits and wasn't re-applied.",
                    kind="error", duration_ms=6000)
            else:
                self._toast.show_message(success_msg, kind="success", duration_ms=5000)
            self._start_load()
            self._panel.unlock_actions()
        elif err == "stash_conflict":
            # Re-lock while the conflict dialog is open — _on_conflict_done will release.
            self._panel_op_active = True
            self._conflict_dialog.show_for_branch(
                getattr(self, "_last_pull_branch", ""), "PULL CONFLICT", [], arrow="←", repo_path=self._tracker._path if self._tracker else "")
        elif err == "merge_conflict":
            # Re-lock while the conflict dialog is open — _on_conflict_done will release.
            self._panel_op_active = True
            self._conflict_dialog.show_for_branch(
                getattr(self, "_last_pull_branch", ""), "PULL CONFLICT", conflict_files, arrow="←", repo_path=self._tracker._path if self._tracker else "")
        else:
            # Classification lives in core/error_messages.py. An unrecognised failure
            # keeps git's own words rather than being reported as a connection
            # problem — that guess is what used to send people to check their wifi
            # over an error git had already spelled out.
            msg = _git_err_msg(err, "Couldn't pull the latest changes.")
            self._toast.show_message(msg, kind="error", duration_ms=6000)
            self._panel.unlock_actions()

    def _on_push_branch(self, branch: str):
        if not self._tracker or self._panel_op_active:
            return
        # Before the flag goes up: cancelling here must leave the panel usable.
        if not self._confirm_risky_push(self._tracker._path, branch):
            return
        self._panel_op_active = True
        self._reload_debounce.stop()
        self._toast.show_message("Pushing…", kind="loading")
        path       = self._tracker._path
        username   = self._user.get("login", "")
        token      = self._user.get("access_token", "")
        remote_url = self._tracker.remote_url() if self._tracker else ""
        done = self._guarded(self._push_done_sig)
        def _run():
            try:
                from core.ops import push_branch
                ok, err = push_branch(path, branch, username, token, remote_url)
                conflict_files, conflict_content = [], {}
            except Exception as exc:
                ok, err, conflict_files, conflict_content = False, str(exc), [], {}
            done(ok, err, branch, conflict_files, conflict_content)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_push_done(self, ok: bool, err: str, branch: str, conflict_files: list, conflict_content: object = None):
        self._panel_op_active = False
        if ok:
            if branch:
                self._toast.show_message(f"'{branch}' pushed to remote.", kind="success")
                self._panel.set_push_state(False)
            else:
                self._toast.show_message("Connected to GitHub.", kind="success", duration_ms=5000)
                self._header.set_connection_state(True)
            self._start_load()
        elif err == "behind_remote":
            self._toast.show_message(
                f"Remote has new commits — pull '{branch}' first, then push.",
                kind="error", duration_ms=6000)
            self._start_load()
            self._panel.unlock_actions()
            return
        elif err == "merge_conflict":
            self._panel_op_active = True
            self._conflict_dialog.show_for_branch(
                branch, "PUSH CONFLICT", conflict_files, arrow="→",
                prefetched_content=conflict_content or {})
            return
        else:
            # Classification lives in core/error_messages.py — including the
            # workflow-scope case GitHub raises when a push touches
            # .github/workflows and the token lacks the 'workflow' scope. We
            # deliberately don't request that scope at sign-in: most projects never
            # need it, and asking up front would hand the app more access than it uses.
            #
            # Never swallow an unrecognised failure — the catch-all keeps git's own
            # words instead of calling everything a connection problem, which is how
            # a dropped auth header once reached the user as "check your wifi".
            msg = _git_err_msg(err, "Couldn't upload your work.")
            self._toast.show_message(msg, kind="error", duration_ms=6000)
        self._panel.unlock_actions()

    def _on_conflict_choice(self, choice: str, branch: str):
        if choice == "cancel":
            self._panel_op_active = False
            self._panel.unlock_actions()
            self._start_load()
            return
        self._toast.show_message("Resolving conflict…", kind="loading")
        path = self._tracker._path
        if choice == "discard":
            fn_name = "conflict_discard_local"
            success_msg = f"Local commits discarded — '{branch}' synced to remote."
        else:
            fn_name = "conflict_keep_local"
            success_msg = f"Local changes kept as new commit on '{branch}'."
        done = self._guarded(self._conflict_done_sig)
        def _run():
            try:
                fn = __import__("core.ops", fromlist=[fn_name])
                ok, err = getattr(fn, fn_name)(path, branch)
            except Exception as exc:
                ok, err = False, str(exc)
            done(ok, err, success_msg)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_conflict_done(self, ok: bool, err: str, success_msg: str):
        self._panel_op_active = False
        if ok:
            self._toast.show_message(success_msg, kind="success", duration_ms=5000)
            self._start_load()
        else:
            msg = _git_err_msg(err, "Couldn't resolve the conflict — try again.")
            self._toast.show_message(msg, kind="error", duration_ms=6000)
            self._start_load()
        self._panel.unlock_actions()

    def _on_hard_revert(self, branch: str, target_sha: str):
        _fp = not getattr(self, "_last_detail_diverged", False)
        self._run_branch_op(
            lambda p: __import__("core.ops", fromlist=["hard_revert_to"]).hard_revert_to(p, branch, target_sha, force_push=_fp),
            success_msg=f"Deleted the newest snapshot on '{branch}' and updated GitHub.",
            fail_prefix="Couldn't delete the snapshot",
            start_msg=f"Deleting the newest snapshot on '{branch}'…",
            close_panel=True,
        )

    def _on_soft_revert(self, branch: str, tip_sha: str, parent_sha: str):
        self._run_branch_op(
            lambda p: __import__("core.ops", fromlist=["soft_revert_to"]).soft_revert_to(p, branch, tip_sha, parent_sha),
            success_msg=f"Restored '{branch}' to the previous snapshot.",
            fail_prefix="Couldn't restore the previous snapshot",
            start_msg=f"Restoring '{branch}' to the previous snapshot…",
        )

    def _on_delete_branch(self, branch: str, parent_sha: str):
        self._run_branch_op(
            lambda p: __import__("core.ops", fromlist=["delete_branch_full"]).delete_branch_full(p, branch, parent_sha),
            success_msg=f"Branch '{branch}' deleted.",
            fail_prefix="Couldn't delete the branch",
            close_panel=True,
            start_msg=f"Deleting '{branch}'…",
        )

    def _run_branch_op(self, op, success_msg: str, fail_prefix: str,
                       close_panel: bool = False, start_msg: str = ""):
        if not self._tracker or self._panel_op_active:
            return
        self._panel_op_active = True
        self._navigating = True
        # Suppress watcher reloads while the op runs — intermediate git
        # checkout/add steps would otherwise trigger a mid-op canvas rebuild.
        self._reload_debounce.stop()
        path = self._tracker._path
        done = self._guarded(self._op_done)
        def _run():
            try:
                ok, err = op(path)
            except Exception as exc:
                ok, err = False, str(exc)
            done(ok, err, success_msg, fail_prefix, close_panel)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_branch_op_done(self, ok: bool, err: str, success_msg: str,
                           fail_prefix: str, close_panel: bool):
        self._panel_op_active = False
        self._navigating = False
        if ok:
            self._toast.show_message(success_msg, kind="success", duration_ms=5000)
            if close_panel:
                self._panel.hide_panel()
                self._last_branch_tips = {}
                self._last_head_sha    = ""
                self._last_stash_shas  = set()
            self._jump_to_head = True   # always scroll to new HEAD after any successful op
            self._start_load()
        else:
            # `fail_prefix` is what each caller wanted said when its op fails, and it
            # was being dropped on the floor here: an unclassified failure went out as
            # bare `err`, so the user got git's words with nothing naming the action
            # they had just taken.
            fallback = f"{fail_prefix}." if fail_prefix else "Something went wrong — try again."
            self._toast.show_message(_git_err_msg(err, fallback),
                                     kind="error", duration_ms=6000)
            if close_panel:
                self._panel.hide_panel()
                self._last_branch_tips = {}
                self._last_head_sha    = ""
                self._last_stash_shas  = set()
                self._start_load()
        self._panel.unlock_actions()

    def _on_branch_create(self, sha: str, branch_name: str, move_stash: bool = False):
        if not self._tracker or self._panel_op_active:
            return
        self._panel_op_active = True
        self._reload_debounce.stop()
        self._branch_move_stash = move_stash
        self._branch_source_sha = sha
        path = self._tracker._path
        done = self._guarded(self._create_done_sig)
        def _run():
            try:
                from core.ops import create_branch_with_commit
                ok, err = create_branch_with_commit(path, branch_name, sha)
            except Exception as exc:
                ok, err = False, str(exc)
            done(ok, err, branch_name)
        import threading as _threading
        _threading.Thread(target=_run, daemon=True).start()

    def _on_branch_create_done(self, ok: bool, err: str, branch_name: str):
        self._panel_op_active = False
        if ok:
            if getattr(self, "_branch_move_stash", False) and self._tracker:
                from core.ops import migrate_stash_after_pull
                migrate_stash_after_pull(self._tracker._path, self._branch_source_sha)
                self._branch_move_stash = False
            self._toast.show_message(f"Branch '{branch_name}' created.", kind="success")
            self._panel.hide_panel()           # close stale panel (HEAD has moved to new branch)
            self._last_branch_tips = {}        # force full graph redraw
            self._last_head_sha    = ""        # so load_graph reads actual HEAD (new empty commit)
            self._last_stash_shas  = set()     # defensive cleanup
            self._jump_to_head     = True      # scroll canvas to new branch's tip commit
            self._start_load()
        else:
            self._toast.show_message("Couldn't create that branch — the name may already be taken.", kind="error", duration_ms=6000)
            self._start_load()
        self._panel.unlock_actions()

    @staticmethod
    def _alpha(s: str) -> str:
        return re.sub(r'[^a-z]', '', s.lower())

    def _compute_you_shas(self, commits, gh_name: str = "") -> set:
        """Return SHAs of all commits authored by the logged-in user.
        Every such commit shows 'You' as the text label for consistency."""
        login = self._user.get("login", "")
        if not login:
            return set()
        nl = self._alpha(login)
        nn = self._alpha(gh_name)
        result = set()
        for commit in commits:
            na = self._alpha(commit.author)
            if not na:
                continue
            if (nl and nl == na) or (nn and nn == na):
                result.add(commit.sha)
        return result

    def _find_latest_commit_for_login(self, login: str, gh_name: str = "",
                                       tip_shas: set = None) -> Optional[CommitInfo]:
        """Find the latest commit by this user.
        When tip_shas is provided, prefer a tip commit over a non-tip one
        so the avatar badge lands on the user's latest pushed/local head —
        but only when that tip commit is at least as recent as their overall
        latest commit.  This prevents stale remote branches (merged into main
        but never deleted) from pulling the badge back to an older commit."""
        if not self._commits:
            return None
        nl = self._alpha(login)
        nn = self._alpha(gh_name)
        user_commits = []
        for commit in self._commits:
            na = self._alpha(commit.author)
            if not na:
                continue
            if (nl and nl == na) or (nn and nn == na):
                user_commits.append(commit)
        if not user_commits:
            return None
        best_overall = max(user_commits, key=lambda c: c.date)
        if tip_shas:
            tip_matches = [c for c in user_commits if c.sha in tip_shas]
            if tip_matches:
                best_tip = max(tip_matches, key=lambda c: c.date)
                if best_tip.date >= best_overall.date:
                    return best_tip
        return best_overall

    def _place_contributor_badges(self):
        enriched    = []
        badge_data  = []
        known_authors: set[str] = set()

        _has_remote = bool(self._tracker and self._tracker.has_remote())
        _badge_tips = self._remote_tip_shas if _has_remote else set(self._local_tip_branch.keys())

        for collab in self._collaborators:
            login   = collab.get("login", "")
            gh_name = collab.get("gh_name", "")
            commit  = self._find_latest_commit_for_login(login, gh_name, tip_shas=_badge_tips)
            is_self = login == self._user.get("login", "")
            enriched.append({**collab, "display_name": "You" if is_self else (commit.author if commit else None)})
            if commit:
                badge_data.append({
                    "login":      login,
                    "avatar_url": collab.get("avatar_url", ""),
                    "sha":        commit.sha,
                    "color":      _person_color(login),
                })
            # Collect every git author name that maps to this collaborator
            nl = self._alpha(login)
            nn = self._alpha(gh_name)
            for c in self._commits:
                na = self._alpha(c.author)
                if (nl and nl == na) or (nn and nn == na):
                    known_authors.add(c.author)

        you_gh_name = next(
            (c.get("gh_name", "") for c in self._collaborators
             if c.get("login") == self._user.get("login")), ""
        )
        self._you_shas = self._compute_you_shas(self._commits, you_gh_name)
        self._canvas.refresh_you_labels(self._you_shas)
        self._canvas.set_known_authors(known_authors)

        author_display: dict[str, str] = {}
        for entry in enriched:
            display = entry.get("display_name") or ""
            if display:
                for c in self._commits:
                    nl = self._alpha(entry.get("login", ""))
                    nn = self._alpha(entry.get("gh_name", ""))
                    na = self._alpha(c.author)
                    if (nl and nl == na) or (nn and nn == na):
                        author_display[c.author] = display
        self._author_display_map = author_display

        collab_names = [e["display_name"] for e in enriched if e.get("display_name")]
        graph_authors = sorted(
            {self._author_display_map.get(c.author, c.author) for c in self._commits if c.author}
            - set(collab_names)
        )
        self._filter_rebuilding = True
        self._filter_panel.set_authors(collab_names + graph_authors)
        self._filter_rebuilding = False

        self._settings_panel.load_collaborators(enriched, current_login=self._user.get("login", ""))
        self._canvas.load_contributor_avatars(badge_data)

    def _on_collaborator_clicked(self, login: str):
        collab  = next((c for c in self._collaborators if c.get("login") == login), {})
        gh_name = collab.get("gh_name", "")
        commit  = self._find_latest_commit_for_login(login, gh_name)
        if not commit:
            return
        self._canvas.jump_to_commit(commit.sha)
        detail = self._tracker.commit_detail(commit.sha) if self._tracker else {}
        files  = self._tracker.commit_files(commit.sha) if self._tracker else []
        is_you = commit.sha in self._you_shas
        if is_you:
            display_author = "You"
        else:
            display_author = collab.get("gh_name") or collab.get("login", "")
        self._panel.show_commit(commit, detail, collab.get("avatar_url", ""), display_author, files)

    def _on_commit_clicked(self, commit: CommitInfo):
        self._changes_panel.hide_panel()
        self._panel.deselect_files()
        if not self._tracker:
            return


        if self._detail_thread and self._detail_thread.isRunning():
            self._detail_thread.quit()
            # Park in _inflight so Python doesn't GC the wrapper while C++ thread is live
            pair = [self._detail_thread, self._detail_worker]
            self._inflight.append(pair)
            self._detail_thread.finished.connect(lambda p=pair: self._drop_inflight(p))

        self._detail_gen += 1
        gen = self._detail_gen

        thread = QThread()
        worker = _CommitDetailWorker(self._tracker._path, commit, gen)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_commit_detail_ready)
        worker.finished.connect(thread.quit)
        thread.finished.connect(lambda t=thread: self._on_detail_thread_done(t))
        self._detail_thread = thread
        self._detail_worker = worker
        thread.start()

    def _on_commit_detail_ready(self, commit: CommitInfo, detail: dict, files: list,
                                gen: int, stash_ref: str = "",
                                stash_files: list = None):
        if gen != self._detail_gen:
            return
        is_you = commit.sha in self._you_shas
        collab = next(
            (c for c in self._collaborators
             if self._alpha(c.get("login", "")) and
             (self._alpha(c.get("login", "")) in self._alpha(commit.author) or
              self._alpha(commit.author) in self._alpha(c.get("login", "")) or
              (c.get("gh_name") and self._alpha(c.get("gh_name", "")) in self._alpha(commit.author)))),
            {}
        )
        if is_you:
            display_author = "You"
        elif collab:
            display_author = collab.get("gh_name") or collab.get("login", "")
        else:
            display_author = ""   # not a known collaborator — show "—"
        self._panel.show_commit(commit, detail, collab.get("avatar_url", ""),
                                display_author, files,
                                stash_ref=stash_ref, stash_files=stash_files)
        has_remote = bool(self._tracker and self._tracker.has_remote())
        can_push = has_remote and self._can_push and (commit.sha in self._last_unpushed or
                                                      commit.branch in self._last_local_only)
        # True when the branch exists on remote (not local-only) and a remote is configured.
        is_remote_branch = has_remote and commit.branch not in self._last_local_only
        # Determine branch state: ahead / behind / diverged
        local_sha  = next((s for s, n in self._local_tip_branch.items()
                           if n == commit.branch), None)
        remote_sha = next(
            (s for s, names in self._last_branch_tips.items()
             if commit.branch in names and s not in self._local_tip_branch),
            None
        )
        is_behind = False
        is_diverged = False
        if local_sha and remote_sha and local_sha != remote_sha:
            _cmap = {c.sha: c for c in self._commits}
            _sha, _vis = local_sha, set()
            _local_ahead = False
            while _sha and _sha in _cmap and _sha not in _vis:
                _vis.add(_sha)
                if _sha == remote_sha:
                    _local_ahead = True
                    break
                _c = _cmap[_sha]
                _sha = _c.parents[0] if _c.parents else None
            _sha, _vis = remote_sha, set()
            _local_behind = False
            while _sha and _sha in _cmap and _sha not in _vis:
                _vis.add(_sha)
                if _sha == local_sha:
                    _local_behind = True
                    break
                _c = _cmap[_sha]
                _sha = _c.parents[0] if _c.parents else None
            is_behind = _local_behind
            is_diverged = not _local_ahead and not _local_behind

        self._last_detail_diverged = is_diverged

        # Mutually exclusive: Upload / Pull / Sync
        if is_diverged:
            is_local_tip = commit.sha in self._local_tip_shas
            self._panel.set_push_state(False, commit.branch)
            self._panel.set_pull_state(False, commit.branch)
            self._panel.set_sync_state(is_local_tip and self._can_push, commit.branch)
        elif is_behind:
            self._panel.set_push_state(False, commit.branch)
            self._panel.set_pull_state(True, commit.branch)
            self._panel.set_sync_state(False, commit.branch)
        else:
            self._panel.set_push_state(can_push, commit.branch)
            self._panel.set_pull_state(False, commit.branch)
            self._panel.set_sync_state(False, commit.branch)

        # Commit actions — follow same source of truth as branch-head detection.
        # Suppress all actions while another operation is in progress.
        is_head = commit.sha in self._branch_head_shas and not self._panel_op_active
        # Remote tip: a branch tip that exists on the remote but not locally checked out.
        # Used to gate the Delete button for remote-only / multi-commit branches.
        is_remote_head = (commit.sha in self._remote_tip_shas and commit.sha not in self._branch_head_shas) and not self._panel_op_active
        # Use the real git branch name for this tip, not the lane algo's assignment
        branch     = self._local_tip_branch.get(commit.sha, commit.branch)

        # Merge button — shown on branch heads, but not on merge commits
        # (re-merging from a merge commit causes broken state)
        # Use branch_tip_map (includes remote-only labels) filtered to commits
        # currently visible in the graph. Remote-only branches are resolved to
        # origin/<name> at merge time (see _on_merge_branch).
        _visible = {c.sha for c in self._commits}
        _seen: set = set()
        _all: list = []
        for _tip_sha, _names in self._branch_tip_map.items():
            if _tip_sha in _visible:
                for _name in _names:
                    if _name != branch and _name not in _seen:
                        _seen.add(_name)
                        _all.append(_name)
        all_branches = sorted(_all)
        is_merge_commit = len(commit.parents) > 1
        show_merge = is_head and bool(branch) and len(all_branches) > 0
        _dflt = getattr(self._settings_panel, "_default_branch", "main")
        _branch_colors = getattr(self._canvas, "_branch_colors", {})
        self._panel.set_merge_state(show_merge, branch, all_branches,
                                    default_branch=_dflt, branch_colors=_branch_colors)
        has_parent = len(commit.parents) > 0
        parent_sha = commit.parents[0] if commit.parents else ""
        # "Main" = default branch by name, OR any branch that exists on remote
        is_main = branch == getattr(self._settings_panel, "_default_branch", "main")

        parent_branch = self._sha_to_branch.get(parent_sha, "")
        canonical_branch = commit.branch  # lane-assigned; stable when multiple local branches share a SHA
        branch_commit_count = sum(1 for b in self._sha_to_branch.values() if b == canonical_branch)
        is_first = not has_parent or (
            not is_merge_commit
            and parent_branch
            and parent_branch != canonical_branch
            and branch_commit_count <= 1
        )

        self._panel.set_commit_actions(
            branch=branch,
            parent_sha=parent_sha,
            has_parent=has_parent,
            is_first_of_branch=is_first,
            is_main=is_main,
            is_head=is_head,
            is_remote_head=is_remote_head,
            is_merge_commit=is_merge_commit,
            branch_depth=self._branch_depths.get(branch, 0),
            is_remote_branch=is_remote_branch,
            is_remote_only=commit.sha in self._canvas._future_shas,
            is_protected=branch in self._protected_branches,
            can_push=self._can_push,
        )

    def _on_detail_thread_done(self, thread: QThread):
        if self._detail_thread is thread:
            self._detail_thread = None

    def _on_navigate(self, sha: str):
        if not self._tracker:
            return
        if self._panel_op_active:
            self._toast.show_message("Another operation is in progress — please wait.", kind="info")
            return
        if self._navigate_thread and self._navigate_thread.isRunning():
            self._toast.show_message("Navigation already in progress — please wait.", kind="info")
            return

        # If there are unsaved changes, auto-stash and navigate immediately.
        if self._last_dirty:
            self._launch_navigate(sha, discard=False)
            return

        self._launch_navigate(sha)

    def _launch_navigate(self, sha: str, discard: bool = False):
        """Spawn the navigate worker. Called directly (no dirty changes) or
        after the user has made a choice in _NavigateDirtyDialog."""
        # Block fs watcher reloads for the entire duration of the checkout
        # so the Loader thread can't start reading git state mid-checkout.
        self._navigating = True
        self._panel_op_active = True
        self._reload_debounce.stop()
        self._toast.show_message("Switching…", kind="loading")

        self._nav_gen += 1
        gen = self._nav_gen
        current_head = self._tracker.head_sha()
        self._navigate_thread = QThread()
        self._navigate_worker = _NavigateWorker(
            self._tracker._path, sha, current_head, discard=discard,
        )
        self._navigate_worker.moveToThread(self._navigate_thread)
        self._navigate_thread.started.connect(self._navigate_worker.run)
        self._navigate_worker.finished.connect(lambda ok, err, _gen=gen: self._on_navigate_done(ok, err, _gen))
        self._navigate_worker.finished.connect(self._navigate_thread.quit)
        self._navigate_thread.finished.connect(lambda: setattr(self, '_navigate_thread', None))
        self._navigate_thread.start()

    def _on_navigate_dirty_choice(self, choice: str, sha: str):
        if choice == "cancel":
            self._panel.unlock_actions()
            return
        self._launch_navigate(sha, discard=(choice == "discard"))

    def _on_navigate_done(self, ok: bool, err: str, gen: int = 0):
        # Stale-worker guard: if a newer navigate was launched, ignore this result.
        if gen != 0 and gen != self._nav_gen:
            return
        self._navigating = False
        self._panel_op_active = False
        self._panel.unlock_actions()
        if not ok:
            if err == "auto-save-failed":
                self._toast.show_message(
                    "Couldn't auto-save your changes. Commit them first, then retry.",
                    kind="error", duration_ms=7000,
                )
            elif err.startswith("discard-failed"):
                self._toast.show_message(
                    "Couldn't discard changes — try manually with git reset.",
                    kind="error", duration_ms=6000,
                )
            else:
                self._toast.show_message(
                    "Couldn't switch to that snapshot — try again.",
                    kind="error",
                )
            self._start_load()
            return
        if err == "stash-conflict":
            self._toast.show_message(
                "Switched to snapshot — saved changes couldn't be restored (conflict).",
                kind="error", duration_ms=6000,
            )
        self._start_load()

    def _poll_uncommitted(self):
        if not self._tracker or self._navigating or self._panel_op_active:
            return
        if self._uncommitted_thread is not None:
            return
        thread = QThread()
        # Tell the worker which commit the panel is showing so it can resolve that
        # commit's stash on this thread. The done-handler used to do it on the GUI
        # thread instead, three git processes at a time, on every single tick.
        panel_sha = (getattr(self._panel, "_current_sha", "")
                     if self._panel._visible else "")
        worker = _UncommittedRefreshWorker(self._tracker._path, panel_sha)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_uncommitted_done)
        worker.finished.connect(thread.quit)
        # A tick with nothing truthful to report (unborn HEAD, folder moved) emits
        # `aborted` instead of `finished`. Without this the thread would never quit,
        # `_uncommitted_thread` would never clear, and the guard at the top of this
        # method would kill the 2s poll for the rest of the session.
        worker.aborted.connect(thread.quit)
        # Clear the thread ref once it stops so the next poll can proceed.
        # Do NOT call worker.deleteLater — Python owns the worker via
        # self._uncommitted_worker; mixing deleteLater with Python GC causes a
        # double-free that crashes the process.
        thread.finished.connect(self._on_uncommitted_thread_done)
        self._uncommitted_thread = thread
        self._uncommitted_worker = worker
        thread.start()

    def _on_uncommitted_thread_done(self):
        self._uncommitted_thread = None
        # Leave _uncommitted_worker — Python drops it naturally when the next
        # poll overwrites the reference (safe: the thread has already stopped).

    def _on_uncommitted_done(self, dirty: bool, files: list, stash_id: str,
                             head_sha: str, stash_ref: str = "",
                             stash_files: list = None, worker_panel_sha: str = ""):
        if not self._tracker:
            return

        stash_changed = stash_id != self._last_stash_id
        dirty_changed = dirty != self._last_dirty
        if stash_changed:
            self._last_stash_id = stash_id
        if dirty_changed:
            self._last_dirty = dirty

        # Trigger a graph rebuild whenever state changes (updates amber dots etc.)
        if dirty_changed or stash_changed:
            self._start_load()

        # Always push the current file list into the panel if it is open and
        # showing HEAD — this handles additions, removals, and going fully clean.
        if self._panel._visible:
            panel_sha = getattr(self._panel, "_current_sha", "")
            if panel_sha == head_sha:
                if dirty:
                    self._panel.update_uncommitted_files(files)
                elif panel_sha in self._last_stash_shas:
                    self._refresh_stash_from(panel_sha, worker_panel_sha,
                                             stash_ref, stash_files, dirty, files)
                else:
                    self._panel.update_uncommitted_files(files)
            elif stash_changed:
                self._refresh_stash_from(panel_sha, worker_panel_sha,
                                         stash_ref, stash_files, dirty, files)

    def _refresh_stash_from(self, panel_sha, worker_panel_sha,
                            stash_ref, stash_files, dirty, files):
        """
        Redraw the panel's stash section from the poll worker's result.

        The worker looked the stash up for whichever commit was on screen when its
        tick began. A tick takes long enough for the user to click a different commit
        in the meantime, and reusing that answer would put one commit's changed files
        under another's heading — a wrong answer displayed confidently, which is worse
        than the slow-but-correct version this replaced. When the sha has moved, fall
        back to reading fresh; that costs the old three subprocesses, but only on the
        rare tick where it actually happened.
        """
        if panel_sha and panel_sha == worker_panel_sha:
            self._panel.refresh_stash_section(
                stash_ref=stash_ref, stash_files=stash_files or [],
                dirty=dirty, working_files=files)
        else:
            self._panel.refresh_stash_section()

    def _branch_for_head(self) -> str:
        if not self._tracker:
            return ""
        path   = self._tracker._path
        branch = current_branch(path)
        if branch:
            return branch
        head = self._tracker.head_sha()
        if head:
            return branch_for_commit(path, head)
        return ""

    def _avatar_url_for_author(self, author: str) -> str:
        na = re.sub(r'[^a-z]', '', author.lower())
        for collab in self._collaborators:
            nl = re.sub(r'[^a-z]', '', collab.get("login", "").lower())
            nn = re.sub(r'[^a-z]', '', (collab.get("gh_name", "") or "").lower())
            if (nl and nl == na) or (nn and nn == na):
                return collab.get("avatar_url", "")
        return ""

    def _reposition_position(self):
        margin = 16
        pp = self._position_panel
        pp.adjustSize()
        pp.move(margin, self._header.height() + margin)

    def toggle_filter_panel(self):
        visible = not self._filter_panel.isVisible()
        self._filter_panel.setVisible(visible)
        self._filter_btn.setChecked(visible)
        if visible:
            self._filter_panel.raise_()
            self._reposition_filter()

    def _set_orientation(self, orient: str):
        if orient == self._orientation:
            return
        self._orientation = orient
        self._orient_bar.set_orientation(orient)
        if self._tracker:
            orientations = settings_store.get("repo_orientations", {})
            orientations[self._tracker._path] = orient
            settings_store.save({"repo_orientations": orientations})
        if self._commits:
            # is_initial=True: prev_centre is captured in the OLD orientation's
            # coordinate space, but lane/row axes swap between orientations, so
            # those scene coordinates point at an unrelated spot in the new
            # layout. Skip restoring prev_centre and re-centre on HEAD instead
            # (load_graph falls back to an orientation-appropriate default if
            # head_sha isn't found).
            self._canvas.load_graph(
                self._commits,
                self._last_branch_tips,
                you_shas=self._you_shas,
                local_only_branches=self._last_local_only,
                unpushed_shas=self._last_unpushed,
                # load_graph has no remote_tip_shas parameter and never has — this
                # raised TypeError on every rotate, so the canvas kept the old layout
                # while the new orientation was still written to settings and picked
                # up on the next load. What the redraw actually needs from the last
                # load is the stash markers and the local-tip rings; dropping those
                # would have quietly un-drawn them on rotate.
                stash_shas=self._last_stash_shas,
                local_tip_shas=set(self._local_tip_branch.keys()),
                orientation=orient,
                head_sha=self._last_head_sha,
                is_initial=True,
            )

    def _apply_canvas_filter(self):
        if self._filter_rebuilding or not self._commits:
            return
        active_branches = self._filter_panel.active_branches()
        active_authors  = self._filter_panel.active_authors()
        all_branches    = self._filter_panel._all_branches()
        all_authors     = self._filter_panel._all_authors()
        if active_branches == all_branches and active_authors == all_authors:
            self._canvas.apply_commit_filter(set())
            return
        dimmed: set[str] = set()
        for commit in self._commits:
            display   = self._author_display_map.get(commit.author, commit.author)
            tip_names = self._branch_tip_map.get(commit.sha, [])
            non_main_tips = [n for n in tip_names if n not in ('main', 'master')]
            effective_branch = (
                non_main_tips[0]
                if (non_main_tips and commit.branch in ('main', 'master'))
                else commit.branch
            )
            branch_ok = (
                (not effective_branch)
                or (effective_branch in active_branches)
            )
            author_ok = (display in active_authors) if (display in all_authors) else True
            if not branch_ok or not author_ok:
                dimmed.add(commit.sha)
        self._canvas.apply_commit_filter(dimmed)

    def _reposition_filter(self):
        fp = self._filter_panel
        fp.adjustSize()
        fb = self._filter_btn
        # Align left edge with button, pop up above it
        x = fb.x()
        y = fb.y() - fp.height() - 8
        # Clamp so panel doesn't clip outside the window
        x = max(8, min(x, self.width() - fp.width() - 8))
        y = max(self._header.height() + 8, y)
        fp.move(x, y)

    # ── Resize ────────────────────────────────────────────────────────────

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._panel.reposition()
        self._changes_panel.reposition()
        self._loading.setGeometry(self.rect())
        if self._conflict_dialog.isVisible():
            self._conflict_dialog.setGeometry(self.rect())
        if self._pull_dirty_dialog.isVisible():
            self._pull_dirty_dialog.setGeometry(self.rect())
        if self._navigate_dirty_dialog.isVisible():
            self._navigate_dirty_dialog.setGeometry(self.rect())
        if self._github_connect_dialog.isVisible():
            self._github_connect_dialog.setGeometry(self.rect())
        if self._merge_conflict_dialog.isVisible():
            self._merge_conflict_dialog.setGeometry(self.rect())
        margin = 16
        mm = self._minimap
        mm.move(margin, self.height() - mm.MAP_H - margin)
        zb = self._zoom_bar
        zb.move(margin + mm.MAP_W + margin,
                self.height() - zb.height() - margin)
        ob = self._orient_bar
        ob.adjustSize()
        ob.move(margin + mm.MAP_W + margin + zb.width() + margin,
                self.height() - ob.height() - margin)
        fb = self._filter_btn
        fb.adjustSize()
        fb.move(margin + mm.MAP_W + margin + zb.width() + margin + ob.width() + margin,
                self.height() - fb.height() - margin)
        # PR panel is now in the content stack — no float button to reposition
        if self._position_panel.isVisible():
            self._reposition_position()
        if self._filter_panel.isVisible():
            self._reposition_filter()
        self._toast.reposition()
        self._position_fork_card()

