"""
The simulated screens.

Both stages are built from the real widgets the app uses, driven with the
invented data in fake_data. Nothing here opens a repo, starts a timer, or
touches the network — see the neutralising done in ProjectStage._make_inert.
"""
from __future__ import annotations

import qtawesome as qta
from collections import namedtuple

from PyQt5.QtCore import Qt, QSize, QRect, QPointF
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton,
    QScrollArea, QFrame,
)

from styles.theme import COLORS, card_shadow
from ui.dialogs.clone_dialog import CloneDialog
from ui.canvas.constants import ORIENT_LR, START_R
from . import fake_data as fd


# A spotlight target that is a bare rectangle (a commit dot on the canvas)
# rather than a widget, plus the widget clicks should be forwarded to.
TargetRect = namedtuple("TargetRect", "rect forward")


class _NullPool:
    """Stands in for the PR panel thread pool so no detail fetch ever runs."""

    def submit(self, *args, **kwargs):
        return None


# ── Projects stage ───────────────────────────────────────────────────────────

class _DemoPicker(CloneDialog):
    """
    The real Track a Project dialog, embedded in the page and cut off from the
    outside world.

    A hand-built replica would mean two dialogs to keep in step, and the copy
    would quietly drift from the thing it is teaching. So the real one is
    constructed, fed invented repositories, and has every method that would
    reach the network, the filesystem, or a native file dialog replaced below.
    """

    def __init__(self, parent=None):
        super().__init__(parent, user={"access_token": "demo", "login": "you"})
        # A QDialog is a window until told otherwise; as Qt.Widget it lays out
        # as an ordinary child of the stage.
        self.setWindowFlags(Qt.Widget)
        # Shorter than the real thing so the dialog and the spotlight's caption
        # both fit a 1000x620 window.
        self._list_stack.setFixedHeight(112)
        self._stack.setFixedHeight(310)
        # Nothing is typed during the tour, and a focused line edit would eat
        # the arrow keys the tour steers with.
        for field in (self._url_input, self._search_input):
            field.setReadOnly(True)
            field.setFocusPolicy(Qt.NoFocus)
        self._dest = fd.DESKTOP_PATH
        self._on_repos_fetched(fd.demo_github_repos())
        self._select_tab(0)
        self.adjustSize()

    # ── Cut off from the outside world ───────────────────────────────────────

    def _start_fetch(self):
        """No call to GitHub — the listing is fed in by __init__."""

    def _browse_folder(self):
        """Stands in for the OS folder picker, which always picks the tour's
        own project."""
        self._handle_folder(fd.REPO_PATH)

    def _pick_dest(self):
        """The tour keeps its own Desktop."""

    def _do_init(self):
        """The real one shells out to git. Here the next step is what starting
        to track looks like."""

    def _start_clone(self):
        """Never downloads. The tour shows the GitHub side, it does not use it."""

    def accept(self):
        """The tour owns what happens next, not the dialog."""

    def reject(self):
        pass

    # ── What the tour points at ──────────────────────────────────────────────

    @property
    def seg_bar(self):
        return self._tab_browse.parentWidget()

    @property
    def seg_browse(self):
        return self._tab_browse

    @property
    def seg_github(self):
        return self._tab_clone

    @property
    def drop_box(self):
        return self._drop_box

    @property
    def repo_list(self):
        return self._list_stack

    @property
    def dest_row(self):
        return self._dest_label

    @property
    def primary_btn(self):
        return self._primary_btn

    # ── State, declared rather than nudged ───────────────────────────────────

    def set_state(self, tab: str = "browse", picked: bool = False,
                  repo: bool = False):
        """
        Idempotent and complete, like every other setup in the tour — a step is
        as likely to be reached backwards as forwards.
        """
        self._select_tab(1 if tab == "github" else 0)
        if tab == "github":
            if repo and self._all_repos:
                self._on_repo_clicked(self._all_repos[0])
            else:
                self._url_input.setText("")
                self._refresh_dest()
        elif picked:
            self._handle_folder(fd.REPO_PATH)


class ProjectsStage(QWidget):
    """The Projects screen — empty at first, gaining a card as the tour runs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(f"background: {COLORS['bg_primary']};")

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(0)

        header_row = QHBoxLayout()
        header_row.setSpacing(12)
        title = QLabel("Your Projects")
        title.setStyleSheet(
            f"background: transparent; font-size: 24px; font-weight: 700;"
            f" color: {COLORS['text_primary']};")
        header_row.addWidget(title)
        header_row.addStretch()

        self.track_btn = QPushButton("  Track a Project")
        self.track_btn.setIcon(qta.icon("mdi.connection", color=COLORS["text_secondary"]))
        self.track_btn.setIconSize(QSize(12, 12))
        self.track_btn.setFixedHeight(36)
        self.track_btn.setCursor(Qt.PointingHandCursor)
        self.track_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: 1px solid {COLORS['border']};
                border-radius: 8px; color: {COLORS['text_secondary']};
                font-size: 14px; font-weight: 600; padding: 0 14px;
            }}
            QPushButton:hover {{ border-color: {COLORS['accent']}; color: {COLORS['accent']}; }}
        """)
        header_row.addWidget(self.track_btn)

        self.help_btn = QPushButton()
        self.help_btn.setIcon(qta.icon("mdi.help-circle-outline", color=COLORS["text_secondary"]))
        self.help_btn.setIconSize(QSize(18, 18))
        self.help_btn.setFixedSize(36, 36)
        self.help_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: 1px solid {COLORS['border']};
                border-radius: 18px;
            }}
        """)
        header_row.addWidget(self.help_btn)
        root.addLayout(header_row)
        root.addSpacing(12)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("background: transparent;")
        self._container = QWidget()
        self._container.setStyleSheet("background: transparent;")
        self._grid = QGridLayout(self._container)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(8)
        self._grid.setVerticalSpacing(8)
        self._grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        for col in range(3):
            self._grid.setColumnStretch(col, 1)
        scroll.setWidget(self._container)
        root.addWidget(scroll)

        self.card = None
        self._empty = self._build_empty_state()
        self._grid.addWidget(self._empty, 0, 0, 1, 3)

        self.picker = _DemoPicker(self)
        self.picker.hide()

    def _build_empty_state(self) -> QWidget:
        """Same copy as RepoPage._show_empty_state."""
        wrap = QWidget()
        wrap.setStyleSheet("background: transparent;")
        col = QVBoxLayout(wrap)
        col.setContentsMargins(0, 60, 0, 0)
        col.setSpacing(0)
        col.setAlignment(Qt.AlignHCenter)

        head = QLabel("No projects yet")
        head.setAlignment(Qt.AlignCenter)
        head.setStyleSheet(
            f"background: transparent; font-size: 17px; font-weight: 700;"
            f" color: {COLORS['text_primary']};")
        col.addWidget(head)
        col.addSpacing(8)

        sub = QLabel("Track a local Git repository to visualize\nits history, branches, and collaborators.")
        sub.setAlignment(Qt.AlignCenter)
        sub.setStyleSheet(
            f"background: transparent; font-size: 14px; color: {COLORS['text_muted']};")
        col.addWidget(sub)
        return wrap

    # ── Tour actions ─────────────────────────────────────────────────────────

    def set_state(self, picker: bool = False, card: bool = False,
                  tab: str = "browse", picked: bool = False,
                  repo: bool = False):
        """
        Put the screen into an exact state from whatever it is in now.

        The tour can be stepped backwards as well as forwards, so each step
        declares the state it needs rather than relying on the ones before it
        having run. tab/picked/repo are passed through to the picker.
        """
        if card:
            self.add_card()
        else:
            self.remove_card()
        if picker:
            self.picker.set_state(tab=tab, picked=picked, repo=repo)
            self.show_picker()
        else:
            self.picker.hide()

    def show_picker(self):
        self._place_picker()
        self.picker.show()
        self.picker.raise_()

    def _place_picker(self):
        """
        Centred, nudged up to leave the caption room underneath — but never far
        enough up to push its own top off the stage, which the taller two-tab
        picker will do in a short window.
        """
        x = max(0, (self.width() - self.picker.width()) // 2)
        y = max(8, (self.height() - self.picker.height()) // 2 - 20)
        self.picker.move(x, y)

    def add_card(self):
        """Swap the empty state for a real RepoCard running in demo mode."""
        from ui.repo_page import RepoCard

        self.picker.hide()
        if self.card is not None:
            return
        self._grid.removeWidget(self._empty)
        self._empty.hide()
        self._empty.setParent(None)
        self._empty.deleteLater()
        self._empty = None
        self.card = RepoCard(fd.REPO_PATH, user={"login": "you"}, demo=True)
        self._grid.addWidget(self.card, 0, 0)
        self.card._on_stats(*fd.DEMO_CARD_STATS)

    def remove_card(self):
        """Put the empty state back — the tour stepping back past 'Add a project'."""
        if self.card is None:
            return
        self._grid.removeWidget(self.card)
        self.card.hide()
        self.card.setParent(None)
        self.card.deleteLater()
        self.card = None
        self._empty = self._build_empty_state()
        self._grid.addWidget(self._empty, 0, 0, 1, 3)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        if self.picker.isVisible():
            self._place_picker()


# ── Project stage ────────────────────────────────────────────────────────────

class ProjectStage(QWidget):
    """
    A real CommitViewPage, never given a repo.

    CommitViewPage.__init__ only calls _setup_ui — the polling timers it creates
    are started by load_repo, which the tour never calls. That leaves the page
    completely inert, so it can be driven straight from fake data.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(f"background: {COLORS['bg_primary']};")

        from ui.commit_view import CommitViewPage

        self.page = CommitViewPage(self)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.page)

        self._orientation = ORIENT_LR
        self._prs_loaded = False
        self._make_inert()
        self._populate()

    # ── Convenience accessors used by the script ─────────────────────────────

    @property
    def header(self):      return self.page._header

    @property
    def canvas(self):      return self.page._canvas

    @property
    def panel(self):       return self.page._panel

    @property
    def tab_bar(self):     return self.page._tab_bar

    @property
    def minimap(self):     return self.page._minimap

    @property
    def zoom_bar(self):    return self.page._zoom_bar

    @property
    def orient_bar(self):  return self.page._orient_bar

    @property
    def filter_btn(self):  return self.page._filter_btn

    @property
    def pr_panel(self):    return self.page._pr_panel

    # ── Neutralising ─────────────────────────────────────────────────────────

    def _make_inert(self):
        """
        Cut every wire that would reach git, GitHub, or a worker thread, and
        route the action buttons to a scripted message instead.

        The tab bar and the filter panel keep their real connections — they only
        switch a stack index and set item opacity.
        """
        p = self.page

        # Canvas: the real handler starts a detail worker on every click.
        self._rewire(p._canvas.commit_clicked, self._on_commit_clicked)
        self._rewire(p._canvas.contributor_badge_clicked, lambda *_: None)
        self._rewire(p._orient_bar.orientation_changed, self._on_orientation)

        # Switching to the Pull Requests tab calls _load_pr_inbox, which hits
        # the GitHub API. The tour renders invented rows through load_prs.
        p._load_pr_inbox = lambda *_, **__: None

        # The PR panel also fetches each row detail through a thread pool,
        # and its refresh button re-queries GitHub.
        p._pr_panel._detail_pool = _NullPool()
        p._pr_panel._do_refresh = lambda *_, **__: None
        p._pr_panel._on_approve = lambda *_: self._say(
            "In the real app this would approve the pull request on GitHub.")
        p._pr_panel._on_close = lambda *_: self._say(
            "In the real app this would close the pull request.")
        self._rewire(p._pr_panel.merge_requested, lambda *_: self._say(
            "In the real app this would merge the pull request on GitHub."))
        self._rewire(p._pr_panel.graph_reload_requested, lambda *_: None)
        self._rewire(p._pr_panel.help_requested, lambda *_: None)

        self._rewire(p._header.connect_requested, lambda *_: None)
        self._rewire(p._header.help_requested, lambda *_: None)
        self._rewire(p._position_panel.pull_requested, lambda *_: None)

        # The action buttons are rebound at the button, not just at the signal
        # they eventually emit. Several of their handlers (_on_create_branch,
        # _on_merge, _on_hard_revert, _on_delete_branch, _on_clear_stash) open a
        # real modal dialog with exec_() *before* emitting, and the spotlight
        # replays a genuine click on whatever it is highlighting — so leaving
        # these connected would drop a live dialog on top of the tour.
        button_messages = {
            "_goto_btn":          "In the real app your files would switch to this snapshot.",
            "_branch_btn":        "In the real app this would ask for a name, then start a new branch here.",
            "_push_btn":          "In the real app this would upload your commits to GitHub.",
            "_pull_btn":          "In the real app this would download the latest changes.",
            "_sync_btn":          "In the real app this would merge the remote changes into yours.",
            "_save_stash_btn":    "In the real app this would ask for a note, then save your changes as a new version.",
            "_clear_stash_btn":   "In the real app this would discard your unsaved changes.",
            "_hard_revert_btn":   "In the real app this would undo this commit and its changes.",
            "_soft_revert_btn":   "In the real app this would undo the commit but keep the changes.",
            "_merge_btn":         "In the real app this would ask which branch to merge into.",
            "_delete_branch_btn": "In the real app this would delete the branch.",
            "_work_branch_btn":   "In the real app your files would switch to this branch.",
        }
        for attr, msg in button_messages.items():
            btn = getattr(p._panel, attr, None)
            if btn is not None:
                self._rewire(btn.clicked, (lambda m: lambda *_: self._say(m))(msg))

        # Belt and braces: if anything still emits one of these directly, it
        # lands on a sentence rather than on a git command.
        messages = {
            "navigate_requested":      "In the real app your files would switch to this snapshot.",
            "branch_create_requested": "In the real app this would start a new branch here.",
            "push_requested":          "In the real app this would upload your commits to GitHub.",
            "pr_open_requested":       "In the real app this would open a pull request.",
            "pull_requested":          "In the real app this would download the latest changes.",
            "sync_requested":          "In the real app this would merge the remote changes into yours.",
            "merge_requested":         "In the real app this would merge one branch into another.",
            "save_stash_requested":    "In the real app this would save your changes as a new version.",
            "clear_stash_requested":   "In the real app this would discard your unsaved changes.",
            "hard_revert_requested":   "In the real app this would undo this commit and its changes.",
            "soft_revert_requested":   "In the real app this would undo the commit but keep the changes.",
            "delete_branch_requested": "In the real app this would delete the branch.",
            "checkout_branch_requested": "In the real app your files would switch to this branch.",
        }
        for name, msg in messages.items():
            sig = getattr(p._panel, name, None)
            if sig is not None:
                self._rewire(sig, (lambda m: lambda *_: self._say(m))(msg))

    @staticmethod
    def _rewire(signal, slot):
        try:
            signal.disconnect()
        except TypeError:
            pass
        signal.connect(slot)

    def _say(self, message: str):
        # Every detail-panel action calls lock_actions before emitting, so
        # the buttons have to be released again by hand.
        self.panel.unlock_actions()
        self.page._toast.show_message(message, kind="info", duration_ms=3600)

    # ── Populating ───────────────────────────────────────────────────────────

    def _populate(self):
        p = self.page
        p._header.set_repo(fd.REPO_NAME)
        p._header.set_url(fd.REPO_URL, "Public")
        p._header.set_connection_state(True)
        p._header.set_count(len(fd.demo_commits()), fd.MAIN_BRANCH)
        self._draw_graph()

    def _draw_graph(self):
        self.canvas.load_graph(
            fd.demo_commits(),
            fd.demo_branch_tip_map(),
            you_shas=fd.DEMO_YOU_SHAS,
            unpushed_shas=fd.DEMO_UNPUSHED,
            stash_shas=fd.DEMO_STASH,
            orientation=self._orientation,
            head_sha=fd.DEMO_HEAD,
            is_initial=True,
            local_tip_shas=fd.DEMO_LOCAL_TIPS,
        )

    def _on_orientation(self, orientation: str):
        self._orientation = orientation
        self._draw_graph()

    def _on_commit_clicked(self, commit):
        self.open_panel(commit.sha)

    # ── Tour actions ─────────────────────────────────────────────────────────

    def set_state(self, tab: str = "schema", panel_sha: str = "", focus: str = ""):
        """
        Put the screen into an exact state from whatever it is in now.

        The tour can be stepped backwards as well as forwards, so each step
        declares the state it needs rather than relying on the ones before it
        having run.
        """
        self.switch_tab(tab)
        if panel_sha:
            self.open_panel(panel_sha)
        else:
            self.close_panel()
        if focus:
            self.focus_commit(focus)

    def open_panel(self, sha: str):
        """
        Show the detail panel for a fake commit, with the button set that the
        real app would genuinely show for that commit.
        """
        commit = fd.demo_commit(sha)
        panel = self.panel
        panel.set_repo_path("")
        panel.set_stash_shas(set())        # keep _populate_stash_files away from git
        panel.set_head_sha(fd.DEMO_HEAD)
        panel.set_branch_protection(None)

        is_head = sha == fd.DEMO_HEAD
        panel.show_commit(commit, fd.demo_detail(sha), files=fd.demo_files())
        panel.set_commit_actions(
            branch=fd.MAIN_BRANCH,
            parent_sha=commit.parents[0] if commit.parents else "",
            has_parent=bool(commit.parents),
            is_first_of_branch=False,
            is_main=True,
            is_head=is_head,
            branch_depth=0,
        )
        # Upload only makes sense on a tip that has commits the remote lacks.
        panel.set_push_state(is_head, fd.MAIN_BRANCH)
        panel.set_pull_state(False, fd.MAIN_BRANCH)
        panel.set_sync_state(False, fd.MAIN_BRANCH)
        panel.set_merge_state(True, fd.MAIN_BRANCH,
                              [fd.MAIN_BRANCH, fd.FEAT_BRANCH], fd.MAIN_BRANCH)

        if is_head:
            # HEAD is the only place unsaved work can live.
            panel.update_uncommitted_files(fd.demo_files())
            panel._stash_section.show()
            panel._save_stash_btn.show()
            panel._clear_stash_btn.show()
        else:
            panel.update_uncommitted_files([])
            panel._stash_section.hide()
            panel._save_stash_btn.hide()
            panel._clear_stash_btn.hide()

    def focus_commit(self, sha: str):
        """
        Scroll a commit into view without selecting it. jump_to_commit would
        also emit commit_clicked, which opens the detail panel — not what the
        graph chapter wants while it is still explaining the picture.
        """
        pos = self.canvas._positions.get(sha)
        if pos:
            self.canvas.centerOn(QPointF(pos[0], pos[1]))

    def close_panel(self):
        if self.panel.isVisible():
            self.panel.hide_panel()

    def switch_tab(self, key: str):
        """
        Drive the real tab bar so the underline animates as it normally does.

        select() rather than clicking the button: the button is checkable, so a
        click on the tab that is already active would toggle it off and _select
        would return early without putting it back.
        """
        self.tab_bar.select(key)

    def load_prs(self):
        """
        Render real PR rows from invented dicts, with the fetch pool stubbed.

        Only ever once: the rows never change, and re-rendering would throw away
        the row the tour is currently pointing at and build a new one in its
        place, moving the spotlight target out from under itself.
        """
        if self._prs_loaded:
            return
        self._prs_loaded = True
        panel = self.pr_panel
        panel._owner, panel._repo, panel._token = "you", fd.REPO_NAME, ""
        panel._commits = fd.demo_commits()
        panel._all_prs = fd.demo_prs()
        panel._filter = "open"
        panel._render_prs()

        # Expanding a row fetches its files and conversation on two threads.
        from ui.panels.pr_panel import _PRRow

        for i in range(panel._list_layout.count()):
            row = panel._list_layout.itemAt(i).widget()
            if isinstance(row, _PRRow):
                row._load_files = lambda *_, **__: None
                row._load_convo = lambda *_, **__: None
                row._fetch_detail = lambda *_, **__: None

    def bottom_tools(self) -> list:
        """The floating chrome along the bottom, highlighted as one group."""
        return [self.minimap, self.zoom_bar, self.orient_bar]

    def first_pr_row(self):
        from ui.panels.pr_panel import _PRRow

        layout = self.pr_panel._list_layout
        for i in range(layout.count()):
            w = layout.itemAt(i).widget()
            if isinstance(w, _PRRow):
                return w
        return self.pr_panel

    def pr_filter_bar(self):
        btn = self.pr_panel._filter_btns.get("open")
        return btn.parent() if btn else self.pr_panel

    def node_rect(self, sha: str):
        """
        A spotlight target for one commit dot on the canvas, in global
        coordinates, with clicks forwarded to the canvas so the real node
        selection still happens.
        """
        pos = self.canvas._positions.get(sha)
        if not pos:
            return None
        centre = self.canvas.mapFromScene(QPointF(pos[0], pos[1]))
        g = self.canvas.mapToGlobal(centre)
        r = max(16, int((START_R + 8) * self.canvas.transform().m11()))
        return TargetRect(QRect(g.x() - r, g.y() - r, r * 2, r * 2), self.canvas)
