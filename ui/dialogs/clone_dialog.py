"""CloneDialog and RepoRow — the "Track a Project" dialog.

Two ways in, framed by where the project already is rather than by which git
command it maps to: a folder on this computer, or a repository on GitHub.
"""
from __future__ import annotations

import os
import re
import sys

import qtawesome as qta
from PyQt5.QtCore import Qt, QSize, pyqtSignal, QThread
from PyQt5.QtGui import QPalette, QColor
from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFileDialog, QScrollArea, QSizePolicy,
    QLineEdit, QWidget, QFrame, QStackedWidget,
)
from styles.theme import COLORS, card_shadow, scrollbar_style
from core import settings_store
from ui.workers.repo_workers import _FetchReposWorker, _CloneWorker

# Sub-pages of the "On this computer" tab.
_BROWSE_PICK = 0
_BROWSE_INIT = 1


def _rel_time(iso: str) -> str:
    """Convert ISO 8601 timestamp to a human-readable relative string."""
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        delta = datetime.now(timezone.utc) - dt
        s = delta.total_seconds()
        if s < 3600:  return f"{int(s // 60)}m ago"
        if s < 86400: return f"{int(s // 3600)}h ago"
        d = int(s // 86400)
        if d == 1:    return "yesterday"
        if d < 30:    return f"{d} days ago"
        if d < 365:   return f"{d // 30} months ago"
        return f"{d // 365} years ago"
    except Exception:
        return ""


def _remote_url(repo_path: str) -> str:
    """Return the origin remote URL for a local repo, or '' if not found."""
    import configparser
    try:
        cfg = configparser.ConfigParser()
        cfg.read(os.path.join(repo_path, ".git", "config"), encoding="utf-8")
        return cfg.get('remote "origin"', "url", fallback="")
    except Exception:
        return ""


def _default_dest() -> str:
    """
    Where a downloaded copy lands when the user has not chosen anywhere yet.

    The Desktop, because a beginner has to be able to find the folder afterwards
    without being told where to look. Asked of Windows rather than assumed to be
    ~/Desktop: it is commonly redirected into OneDrive, and on a non-English
    install it is not called "Desktop" at all.
    """
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            CSIDL_DESKTOPDIRECTORY = 0x0010
            buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
            if ctypes.windll.shell32.SHGetFolderPathW(
                    None, CSIDL_DESKTOPDIRECTORY, None, 0, buf) == 0:
                if buf.value and os.path.isdir(buf.value):
                    return buf.value
        except Exception:
            pass
    guess = os.path.join(os.path.expanduser("~"), "Desktop")
    return guess if os.path.isdir(guess) else os.path.expanduser("~")


def _norm_url(url: str) -> str:
    return url.strip().rstrip("/").removesuffix(".git").lower()


def _name_from_url(url: str) -> str:
    """
    The folder name git would create for this URL — 'repo' from any of the
    https / ssh / scp spellings. Empty while the URL is still only a host, so
    the destination preview does not flash a nonsense folder as you type.
    """
    u = url.strip().rstrip("/").removesuffix(".git")
    if not u:
        return ""
    tail = re.split(r"[/:]", u)[-1]
    if not tail or tail in ("http:", "https:"):
        return ""
    # "github.com" on its own is the host, not a repo.
    return "" if "." in tail and "/" not in u.split("//")[-1] else tail


class _RepoRow(QWidget):
    """Minimal clickable row for one GitHub repo."""
    clicked = pyqtSignal(dict)
    activated = pyqtSignal(dict)   # double-click — pick it and go

    def __init__(self, repo: dict, parent=None):
        super().__init__(parent)
        self._repo = repo
        self._selected = False
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(36)
        self._apply_style(False)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 10, 0)
        layout.setSpacing(0)

        name_lbl = QLabel(repo.get("name", ""))
        name_lbl.setStyleSheet(
            f"font-size: 14px; font-weight: 500; color: {COLORS['text_primary']};"
        )
        name_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout.addWidget(name_lbl)

        layout.addStretch()

        is_private = repo.get("private", False)
        if is_private:
            lock_lbl = QLabel()
            lock_lbl.setPixmap(
                qta.icon("fa5s.lock", color=COLORS["text_muted"]).pixmap(10, 10)
            )
            lock_lbl.setFixedSize(14, 14)
            lock_lbl.setToolTip("Only you can see this one")
            lock_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            layout.addWidget(lock_lbl)
            layout.addSpacing(8)

        date_lbl = QLabel(_rel_time(repo.get("updated_at", "")))
        date_lbl.setStyleSheet(
            f"font-size: 12px; color: {COLORS['text_muted']};"
        )
        date_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout.addWidget(date_lbl)

    def set_selected(self, selected: bool):
        self._selected = selected
        self._apply_style(selected)

    def _apply_style(self, selected: bool):
        if selected:
            self.setStyleSheet(
                f"background: {COLORS['accent_dim']}; border-radius: 6px;"
            )
        else:
            self.setStyleSheet("background: transparent; border-radius: 6px;")

    def enterEvent(self, _):
        if not self._selected:
            self.setStyleSheet(f"background: {COLORS['bg_hover']}; border-radius: 6px;")

    def leaveEvent(self, _):
        self._apply_style(self._selected)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self._repo)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.activated.emit(self._repo)
        super().mouseDoubleClickEvent(event)


# Public alias
RepoRow = _RepoRow


class CloneDialog(QDialog):
    """Add a project — either a folder already on this computer, or a copy
    downloaded from GitHub."""

    cloned = pyqtSignal(str)   # emits the added (or already-tracked) repo path
    _init_done_sig = pyqtSignal(bool, str, str)  # ok, err, folder

    def __init__(self, parent=None, user: dict | None = None,
                 existing_repos: list | None = None):
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedWidth(520)
        self._user           = user or {}
        self._token          = self._user.get("access_token", "")
        self._has_auth       = bool(self._token)
        self._existing_repos = existing_repos or []
        self._all_repos: list = []
        self._selected_row: _RepoRow | None = None
        # A stored choice still wins; only the first-time default is the Desktop.
        self._dest = settings_store.get("last_clone_dest", "") or _default_dest()
        # Set when the destination already holds a copy of the same repo: there
        # is nothing to download, so the primary button opens it instead.
        self._open_instead = ""
        self._busy = False
        # Set when the user backs out while work is in flight. Neither `git
        # init` nor `git clone` can be interrupted once running, so cancelling
        # cannot undo them — but it must at least mean the result is not acted
        # on. Without this the cancelled folder was still tracked and opened.
        self._cancelled = False
        # Two independent thread pairs
        self._fetch_thread = self._fetch_worker = None
        self._clone_thread = self._clone_worker = None
        self._init_folder = ""
        self._init_running = False
        self._disposing = False
        self._init_done_sig.connect(self._on_init_done)
        self._setup_ui()
        if self._has_auth:
            self._start_fetch()

    # ── Shared styles ─────────────────────────────────────────────────────────

    @staticmethod
    def _field_style() -> str:
        return f"""
            QLineEdit {{
                background: {COLORS['bg_primary']}; border: 1px solid {COLORS['border']};
                border-radius: 8px; color: {COLORS['text_primary']};
                font-size: 14px; padding: 8px 12px;
            }}
            QLineEdit:focus {{ border-color: {COLORS['accent']}; }}
        """

    @staticmethod
    def _ghost_style() -> str:
        return f"""
            QPushButton {{
                background: transparent; border: 1px solid {COLORS['border']};
                border-radius: 8px; color: {COLORS['text_secondary']};
                font-size: 14px; font-weight: 600; padding: 0 20px;
            }}
            QPushButton:hover {{ border-color: {COLORS['text_secondary']};
                                 color: {COLORS['text_primary']}; }}
        """

    @staticmethod
    def _primary_style() -> str:
        return f"""
            QPushButton {{
                background: {COLORS['accent']}; border: none;
                border-radius: 8px; color: {COLORS['text_on_accent']};
                font-size: 14px; font-weight: 700; padding: 0 22px;
            }}
            QPushButton:hover {{ background: {COLORS['accent_hover']}; }}
            QPushButton:disabled {{ background: {COLORS['bg_hover']};
                                    color: {COLORS['text_muted']}; }}
        """

    # ── UI construction ────────────────────────────────────────────────────────

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        card = QWidget()
        card.setObjectName("cloneCard")
        card.setStyleSheet(f"""
            #cloneCard {{
                background: {COLORS['bg_card']};
                border: 1px solid {COLORS['border']};
                border-radius: 12px;
            }}
            #cloneCard QWidget {{
                background: transparent;
            }}
        """)
        card_shadow(card, blur=32, offset_y=8, alpha=110)
        vl = QVBoxLayout(card)
        vl.setContentsMargins(24, 20, 24, 20)
        vl.setSpacing(0)

        # ── Title row with close button ────────────────────────────────────
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title = QLabel("Track a Project")
        title.setStyleSheet(
            f"font-size: 17px; font-weight: 700; "
            f"color: {COLORS['text_primary']};"
        )
        title_row.addWidget(title)
        title_row.addStretch()

        close_btn = QPushButton()
        close_btn.setFixedSize(28, 28)
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.setIcon(qta.icon("fa5s.times", color=COLORS["text_muted"]))
        close_btn.setToolTip("Close")
        close_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; border-radius: 14px; }}"
            f"QPushButton:hover {{ background: {COLORS['bg_hover']}; }}"
        )
        close_btn.clicked.connect(self.reject)
        title_row.addWidget(close_btn)
        vl.addLayout(title_row)

        vl.addSpacing(4)
        sub = QLabel("Point Git Dummy at a project and it keeps a copy every "
                     "time you save.")
        sub.setWordWrap(True)
        sub.setStyleSheet(f"font-size: 13px; color: {COLORS['text_muted']};")
        vl.addWidget(sub)
        vl.addSpacing(16)

        # ── Segmented control ──────────────────────────────────────────────
        # "Where is the project?" is a question the reader can answer. "Browse
        # folder or clone repository?" asks which git verb they want.
        seg = QWidget()
        seg.setObjectName("segBar")
        seg.setFixedHeight(38)
        seg.setStyleSheet(f"""
            #segBar {{ background: {COLORS['bg_primary']};
                       border: 1px solid {COLORS['border']}; border-radius: 9px; }}
        """)
        seg_row = QHBoxLayout(seg)
        seg_row.setContentsMargins(3, 3, 3, 3)
        seg_row.setSpacing(3)
        self._tab_browse = self._seg_button("fa5s.folder-open", "On this computer")
        self._tab_clone = self._seg_button("fa5s.cloud-download-alt", "From GitHub")
        self._tab_browse.clicked.connect(lambda: self._select_tab(0))
        self._tab_clone.clicked.connect(lambda: self._select_tab(1))
        seg_row.addWidget(self._tab_browse)
        seg_row.addWidget(self._tab_clone)
        vl.addWidget(seg)
        vl.addSpacing(16)

        # ── The two tabs, at one fixed height so switching never makes the
        #    dialog jump under the pointer. ─────────────────────────────────
        self._stack = QStackedWidget()
        self._browse_stack = QStackedWidget()
        self._browse_stack.addWidget(self._build_pick_page())
        self._browse_stack.addWidget(self._build_init_page())
        self._stack.addWidget(self._browse_stack)
        self._stack.addWidget(self._build_clone_page())
        self._stack.setFixedHeight(346 if self._has_auth else 190)
        vl.addWidget(self._stack)

        # ── Error label ────────────────────────────────────────────────────
        self._error_label = QLabel("")
        self._error_label.setStyleSheet(f"font-size: 13px; color: {COLORS['danger']};")
        self._error_label.setWordWrap(True)
        self._error_label.hide()
        vl.addSpacing(12)
        vl.addWidget(self._error_label)

        # ── Footer — one pair of buttons for every page, so the way out is
        #    always in the same place. ───────────────────────────────────────
        vl.addSpacing(4)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()
        self._secondary_btn = QPushButton("Cancel")
        self._secondary_btn.setFixedHeight(38)
        self._secondary_btn.setCursor(Qt.PointingHandCursor)
        self._secondary_btn.setStyleSheet(self._ghost_style())
        self._secondary_btn.clicked.connect(self._on_secondary)
        btn_row.addWidget(self._secondary_btn)

        self._primary_btn = QPushButton("Choose folder…")
        self._primary_btn.setFixedHeight(38)
        self._primary_btn.setCursor(Qt.PointingHandCursor)
        self._primary_btn.setStyleSheet(self._primary_style())
        self._primary_btn.clicked.connect(self._on_primary)
        btn_row.addWidget(self._primary_btn)
        vl.addLayout(btn_row)

        root.addWidget(card)

        if not self._has_auth:
            self._repo_section.hide()
            self._url_caption.setText("Paste a link to the repository")
        self._refresh_dest()
        self._select_tab(0)

    def _seg_button(self, icon: str, label: str) -> QPushButton:
        btn = QPushButton(f"  {label}")
        btn.setCheckable(True)
        btn.setIcon(qta.icon(icon, color=COLORS["text_muted"]))
        btn.setIconSize(QSize(13, 13))
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFixedHeight(32)
        btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none; border-radius: 7px;
                color: {COLORS['text_muted']}; font-size: 13px; font-weight: 600;
            }}
            QPushButton:hover {{ color: {COLORS['text_secondary']}; }}
            QPushButton:checked {{ background: {COLORS['bg_card']};
                                   color: {COLORS['text_primary']}; }}
        """)
        return btn

    # ── Tab 1, page 0: pick a folder ──────────────────────────────────────────

    def _build_pick_page(self) -> QWidget:
        page = QWidget()
        page.setAcceptDrops(True)
        page.dragEnterEvent = self._drop_drag_enter
        page.dragLeaveEvent = self._drop_drag_leave
        page.dropEvent = self._drop_drop
        vl = QVBoxLayout(page)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(14)

        self._drop_box = QWidget()
        self._drop_box.setObjectName("dropBox")
        self._drop_box.setCursor(Qt.PointingHandCursor)
        self._drop_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._set_drop_active(False)
        dl = QVBoxLayout(self._drop_box)
        dl.setAlignment(Qt.AlignCenter)
        dl.setSpacing(6)

        di = QLabel()
        di.setPixmap(qta.icon("fa5s.folder-open", color=COLORS["text_muted"]).pixmap(30, 30))
        di.setAlignment(Qt.AlignCenter)
        di.setStyleSheet("border: none;")
        dl.addWidget(di)
        dl.addSpacing(4)

        dt = QLabel("Drop a project folder here")
        dt.setAlignment(Qt.AlignCenter)
        dt.setStyleSheet(
            f"border: none; font-size: 15px; font-weight: 600;"
            f" color: {COLORS['text_secondary']};"
        )
        dl.addWidget(dt)

        # The box has always been clickable; nothing said so.
        dh = QLabel("or click to choose one")
        dh.setAlignment(Qt.AlignCenter)
        dh.setStyleSheet(f"border: none; font-size: 13px; color: {COLORS['text_muted']};")
        dl.addWidget(dh)

        self._drop_box.mousePressEvent = lambda _: self._browse_folder()
        vl.addWidget(self._drop_box)

        # Says up front what the old flow only revealed after you had picked a
        # folder and been bounced to a confirmation page.
        note = QHBoxLayout()
        note.setSpacing(8)
        ni = QLabel()
        ni.setPixmap(qta.icon("fa5s.info-circle", color=COLORS["text_muted"]).pixmap(13, 13))
        ni.setFixedSize(14, 18)
        ni.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        note.addWidget(ni)
        nt = QLabel("Any folder works. If it is not set up for versioning yet, "
                    "Git Dummy sets it up — your files are left exactly as they are.")
        nt.setWordWrap(True)
        nt.setStyleSheet(f"font-size: 12px; color: {COLORS['text_muted']};")
        note.addWidget(nt, 1)
        vl.addLayout(note)
        return page

    def _set_drop_active(self, active: bool):
        edge = COLORS["accent"] if active else COLORS["border"]
        fill = COLORS["accent_dim"] if active else "transparent"
        self._drop_box.setStyleSheet(f"""
            #dropBox {{
                background: {fill};
                border: 2px dashed {edge};
                border-radius: 10px;
            }}
            #dropBox:hover {{ border-color: {COLORS['accent']}; }}
        """)

    # ── Tab 1, page 1: this folder is not set up yet ──────────────────────────

    def _build_init_page(self) -> QWidget:
        page = QWidget()
        vl = QVBoxLayout(page)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(10)

        self._init_title = QLabel()
        self._init_title.setWordWrap(True)
        self._init_title.setStyleSheet(
            f"font-size: 15px; font-weight: 700; color: {COLORS['text_primary']};"
        )
        vl.addWidget(self._init_title)

        self._init_desc = QLabel()
        self._init_desc.setWordWrap(True)
        self._init_desc.setStyleSheet(
            f"font-size: 13px; color: {COLORS['text_secondary']};")
        vl.addWidget(self._init_desc)

        self._init_path = QLabel()
        self._init_path.setWordWrap(True)
        self._init_path.setStyleSheet(f"""
            background: {COLORS['bg_primary']}; border: 1px solid {COLORS['border']};
            border-radius: 8px; color: {COLORS['text_muted']};
            font-size: 12px; padding: 8px 12px;
        """)
        vl.addWidget(self._init_path)

        vl.addStretch()
        self._init_status = QLabel("")
        self._init_status.setWordWrap(True)
        self._init_status.setStyleSheet(f"font-size: 13px; color: {COLORS['text_muted']};")
        self._init_status.hide()
        vl.addWidget(self._init_status)
        return page

    # ── Tab 2: from GitHub ────────────────────────────────────────────────────

    def _build_clone_page(self) -> QWidget:
        page = QWidget()
        vl = QVBoxLayout(page)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(0)

        self._repo_section = QWidget()
        rs_vl = QVBoxLayout(self._repo_section)
        rs_vl.setContentsMargins(0, 0, 0, 0)
        rs_vl.setSpacing(8)

        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search your repositories…")
        self._search_input.setStyleSheet(self._field_style())
        self._search_input.textChanged.connect(self._apply_filter)
        rs_vl.addWidget(self._search_input)

        # One fixed-height box holds the list and both of its stand-ins, so the
        # page keeps its shape whether the repos are loading, missing, or listed.
        self._list_stack = QStackedWidget()
        self._list_stack.setFixedHeight(148)

        self._loading_label = QLabel("Loading your repositories…")
        self._loading_label.setAlignment(Qt.AlignCenter)
        self._loading_label.setStyleSheet(f"font-size: 13px; color: {COLORS['text_muted']};")
        self._list_stack.addWidget(self._loading_label)

        self._empty_label = QLabel("No repositories found.")
        self._empty_label.setAlignment(Qt.AlignCenter)
        self._empty_label.setWordWrap(True)
        self._empty_label.setStyleSheet(f"font-size: 13px; color: {COLORS['text_muted']};")
        self._list_stack.addWidget(self._empty_label)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        pal = scroll.palette()
        pal.setColor(QPalette.Window, QColor(COLORS['bg_card']))
        scroll.setPalette(pal)
        scroll.viewport().setPalette(pal)
        scroll.viewport().setAutoFillBackground(True)
        scroll.setStyleSheet(scrollbar_style())

        self._list_widget = QWidget()
        self._list_layout = QVBoxLayout(self._list_widget)
        self._list_layout.setContentsMargins(2, 2, 2, 2)
        self._list_layout.setSpacing(1)
        self._list_layout.setAlignment(Qt.AlignTop)
        lp = self._list_widget.palette()
        lp.setColor(QPalette.Window, QColor(COLORS['bg_card']))
        self._list_widget.setPalette(lp)
        self._list_widget.setAutoFillBackground(True)
        scroll.setWidget(self._list_widget)
        self._list_stack.addWidget(scroll)
        self._list_scroll = scroll

        rs_vl.addWidget(self._list_stack)
        vl.addWidget(self._repo_section)
        vl.addSpacing(12)

        self._url_caption = QLabel("or paste a link to any repository")
        self._url_caption.setStyleSheet(f"font-size: 12px; color: {COLORS['text_muted']};")
        vl.addWidget(self._url_caption)
        vl.addSpacing(6)

        self._url_input = QLineEdit()
        self._url_input.setPlaceholderText("https://github.com/user/repo")
        self._url_input.setStyleSheet(self._field_style())
        self._url_input.textChanged.connect(self._on_url_changed)
        self._url_input.returnPressed.connect(self._on_primary)
        vl.addWidget(self._url_input)
        vl.addSpacing(12)

        # Shows the folder that will actually be created, not just its parent —
        # the old dialog left you to work that part out yourself.
        dest_row = QHBoxLayout()
        dest_row.setSpacing(8)
        self._dest_label = QLabel()
        self._dest_label.setTextFormat(Qt.RichText)
        self._dest_label.setStyleSheet(f"""
            background: {COLORS['bg_primary']}; border: 1px solid {COLORS['border']};
            border-radius: 8px; color: {COLORS['text_secondary']};
            font-size: 12px; padding: 0 12px;
        """)
        self._dest_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._dest_label.setFixedHeight(34)
        dest_row.addWidget(self._dest_label)

        self._dest_btn = QPushButton("Change")
        self._dest_btn.setFixedSize(78, 34)
        self._dest_btn.setCursor(Qt.PointingHandCursor)
        self._dest_btn.setStyleSheet(f"""
            QPushButton {{
                background: {COLORS['bg_primary']}; border: 1px solid {COLORS['border']};
                border-radius: 8px; color: {COLORS['text_secondary']};
                font-size: 13px; font-weight: 600;
            }}
            QPushButton:hover {{ border-color: {COLORS['accent']}; color: {COLORS['accent']}; }}
        """)
        self._dest_btn.clicked.connect(self._pick_dest)
        dest_row.addWidget(self._dest_btn)
        vl.addLayout(dest_row)

        vl.addSpacing(6)
        self._dest_note = QLabel("")
        self._dest_note.setWordWrap(True)
        self._dest_note.setStyleSheet(f"font-size: 12px; color: {COLORS['warning']};")
        self._dest_note.hide()
        vl.addWidget(self._dest_note)
        vl.addStretch()
        return page

    # ── Tabs & footer ─────────────────────────────────────────────────────────

    def _select_tab(self, idx: int):
        self._stack.setCurrentIndex(idx)
        self._tab_browse.setChecked(idx == 0)
        self._tab_clone.setChecked(idx == 1)
        self._error_label.hide()
        if idx == 0:
            self._browse_stack.setCurrentIndex(_BROWSE_PICK)
        else:
            self._url_input.setFocus()
        self._update_footer()

    def _update_footer(self):
        """
        One pair of buttons, relabelled per page, so the way forward and the way
        out never move. Skipped while an operation is in flight — _set_busy owns
        the primary label then.
        """
        if self._busy:
            return
        if self._stack.currentIndex() == 0:
            if self._browse_stack.currentIndex() == _BROWSE_INIT:
                self._secondary_btn.setText("Back")
                self._primary_btn.setText("Start tracking")
                self._primary_btn.setEnabled(True)
            else:
                self._secondary_btn.setText("Cancel")
                self._primary_btn.setText("Choose folder…")
                self._primary_btn.setEnabled(True)
        else:
            self._secondary_btn.setText("Cancel")
            if self._open_instead:
                self._primary_btn.setText("Open it")
                self._primary_btn.setEnabled(True)
            else:
                self._primary_btn.setText("Download")
                self._primary_btn.setEnabled(self._can_clone())

    def _can_clone(self) -> bool:
        url = self._url_input.text().strip()
        if not url:
            return False
        name = _name_from_url(url)
        # A folder already sitting in the way is the most common way a clone
        # fails; catch it before the user commits to it.
        return not (name and os.path.isdir(os.path.join(self._dest, name)))

    def _on_secondary(self):
        # While busy it reads "Cancel" and must mean it — the step-back branch
        # would otherwise leave the setup running behind the pick page.
        if (not self._busy
                and self._stack.currentIndex() == 0
                and self._browse_stack.currentIndex() == _BROWSE_INIT):
            self._browse_stack.setCurrentIndex(_BROWSE_PICK)
            self._update_footer()
            return
        self.reject()

    def reject(self):
        """Backing out — by the button, by Esc, or by the window closing."""
        self._cancelled = True
        super().reject()

    def _on_primary(self):
        if self._busy:
            return
        if self._stack.currentIndex() == 0:
            if self._browse_stack.currentIndex() == _BROWSE_INIT:
                self._do_init()
            else:
                self._browse_folder()
        elif self._open_instead:
            self.cloned.emit(self._open_instead)
            self.accept()
        elif self._can_clone():
            self._start_clone()

    def _set_busy(self, busy: bool, label: str = ""):
        self._busy = busy
        self._primary_btn.setEnabled(not busy)
        self._tab_browse.setEnabled(not busy)
        self._tab_clone.setEnabled(not busy)
        if busy:
            self._primary_btn.setText(label)
            # The secondary button is the only way out while work is running,
            # so it has to say so. _update_footer is skipped when busy, which
            # otherwise left the init page's "Back" label sitting there.
            self._secondary_btn.setText("Cancel")
        else:
            self._update_footer()

    # ── Browse ────────────────────────────────────────────────────────────────

    def _browse_folder(self):
        # The same place the download half saves to. Opening at the home folder
        # asked a beginner to navigate out of it to reach the Desktop, which is
        # where the dialog's other half had just put their last project.
        folder = QFileDialog.getExistingDirectory(
            self, "Choose a project folder", _default_dest())
        if folder:
            self._handle_folder(folder)

    def _handle_folder(self, folder: str):
        if os.path.isdir(os.path.join(folder, ".git")):
            self.cloned.emit(folder)
            self.accept()
        else:
            self._init_folder = folder
            name = os.path.basename(folder.rstrip("/\\")) or folder
            self._init_title.setText(f"Set up “{name}”?")
            self._init_desc.setText(
                "This folder is not being versioned yet. Git Dummy will set it "
                "up so it can start keeping your work — nothing already in the "
                "folder is changed or removed."
            )
            self._init_path.setText(folder)
            self._init_status.hide()
            self._browse_stack.setCurrentIndex(_BROWSE_INIT)
            self._update_footer()

    def _do_init(self):
        self._set_busy(True, "Setting up…")
        self._init_status.setText("Setting up…")
        self._init_status.setStyleSheet(f"font-size: 13px; color: {COLORS['text_muted']};")
        self._init_status.show()
        import threading
        folder = self._init_folder
        u = self._user
        def _run():
            from core import ops as git_ops
            name = (u.get("name") or u.get("login", "")) if u else ""
            email = u.get("email", "") if u else ""
            ok, err = git_ops.init_repo(folder, name, email)
            self._init_done_sig.emit(ok, err, folder)
        self._init_running = True
        threading.Thread(target=_run, daemon=True).start()

    def _on_init_done(self, ok: bool, err: str, folder: str):
        self._init_running = False
        if self._cancelled:
            # The folder was set up anyway — git init had already run — but the
            # user said no, so it is not tracked and not opened.
            self._maybe_dispose()
            return
        if ok:
            self.cloned.emit(folder)
            self.accept()
        else:
            self._init_status.setText(f"Could not set it up — {err}")
            self._init_status.setStyleSheet(f"font-size: 13px; color: {COLORS['danger']};")
            self._set_busy(False)

    def _drop_drag_enter(self, event):
        if event.mimeData().hasUrls():
            self._set_drop_active(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def _drop_drag_leave(self, _event):
        self._set_drop_active(False)

    def _drop_drop(self, event):
        self._set_drop_active(False)
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path and os.path.isdir(path):
                self._handle_folder(path)
                return

    # ── Fetch GitHub repos ─────────────────────────────────────────────────────

    def _start_fetch(self):
        self._list_stack.setCurrentWidget(self._loading_label)
        self._fetch_thread = QThread()
        self._fetch_worker = _FetchReposWorker(self._token)
        self._fetch_worker.moveToThread(self._fetch_thread)
        self._fetch_thread.started.connect(self._fetch_worker.run)
        self._fetch_worker.finished.connect(self._on_repos_fetched)
        self._fetch_worker.finished.connect(self._fetch_thread.quit)
        self._fetch_thread.finished.connect(self._on_fetch_thread_done)
        self._fetch_thread.start()

    def _on_repos_fetched(self, repos: list):
        self._all_repos = repos
        if not repos:
            self._empty_label.setText(
                "No repositories found. Check your connection, or paste a link below."
            )
            self._list_stack.setCurrentWidget(self._empty_label)
        else:
            self._apply_filter(self._search_input.text())

    def _on_fetch_thread_done(self):
        self._fetch_thread = None
        self._fetch_worker = None
        self._maybe_dispose()

    # ── Filtering & selection ─────────────────────────────────────────────────

    def _apply_filter(self, text: str):
        query = text.strip().lower()
        # Destroy existing rows and reset selection
        self._selected_row = None
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        filtered = [r for r in self._all_repos if query in r.get("name", "").lower()]

        if not filtered:
            self._empty_label.setText(
                f"Nothing matching “{text.strip()}”." if query
                else "No repositories found.")
            self._list_stack.setCurrentWidget(self._empty_label)
        else:
            self._list_stack.setCurrentWidget(self._list_scroll)
            for repo in filtered:
                row = _RepoRow(repo)
                row.clicked.connect(self._on_repo_clicked)
                row.activated.connect(self._on_repo_activated)
                self._list_layout.addWidget(row)

    def _on_repo_clicked(self, repo: dict):
        if self._selected_row is not None:
            self._selected_row.set_selected(False)
        for i in range(self._list_layout.count()):
            w = self._list_layout.itemAt(i).widget()
            if isinstance(w, _RepoRow) and w._repo is repo:
                w.set_selected(True)
                self._selected_row = w
                break
        # Fill URL field without triggering deselection
        self._url_input.blockSignals(True)
        self._url_input.setText(repo.get("clone_url", ""))
        self._url_input.blockSignals(False)
        self._error_label.hide()
        self._refresh_dest()

    def _on_repo_activated(self, repo: dict):
        """Double-click — pick it and go, rather than making the user cross the
        dialog to press the button."""
        self._on_repo_clicked(repo)
        self._on_primary()

    def _on_url_changed(self, _text: str):
        """User manually edited the URL field — deselect any highlighted repo row."""
        if self._selected_row is not None:
            self._selected_row.set_selected(False)
            self._selected_row = None
        self._refresh_dest()

    # ── Destination ───────────────────────────────────────────────────────────

    def _refresh_dest(self):
        name = _name_from_url(self._url_input.text())
        # normpath, not a bare join: QFileDialog hands back forward slashes on
        # Windows, which would otherwise show as "C:/Users/me/Desktop\repo".
        parent = os.path.normpath(self._dest)
        shown = os.path.join(parent, name) if name else parent + os.sep + "…"
        # Trim from the left: the tail is the part that identifies it.
        if len(shown) > 56:
            shown = "…" + shown[-55:]
        self._dest_label.setText(
            f"<span style='color:{COLORS['text_muted']}'>Saves to&nbsp;&nbsp;</span>"
            f"<span style='color:{COLORS['text_secondary']}'>{shown}</span>"
        )

        self._open_instead = ""
        note = ""
        if name:
            full = os.path.join(self._dest, name)
            if os.path.isdir(full):
                if (os.path.isdir(os.path.join(full, ".git"))
                        and _norm_url(_remote_url(full))
                        == _norm_url(self._url_input.text())):
                    self._open_instead = full
                    note = "You already have this one here — it will just be opened."
                    self._dest_note.setStyleSheet(
                        f"font-size: 12px; color: {COLORS['text_muted']};")
                else:
                    note = (f"A folder called “{name}” is already there. "
                            f"Choose somewhere else to save it.")
                    self._dest_note.setStyleSheet(
                        f"font-size: 12px; color: {COLORS['warning']};")
        self._dest_note.setText(note)
        self._dest_note.setVisible(bool(note))
        self._update_footer()

    def _pick_dest(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Choose where to save it", self._dest)
        if folder:
            self._dest = folder
            settings_store.save({"last_clone_dest": folder})
            self._refresh_dest()

    # ── Clone ─────────────────────────────────────────────────────────────────

    def _start_clone(self):
        url = self._url_input.text().strip()
        if not url:
            self._show_error("Paste a link to the repository first.")
            return

        # If this URL is already tracked locally, just open it — don't re-clone
        for path in self._existing_repos:
            existing_url = _remote_url(path)
            if existing_url and _norm_url(existing_url) == _norm_url(url):
                self.cloned.emit(path)
                self.accept()
                return

        self._error_label.hide()
        self._set_busy(True, "Downloading…")
        if self._has_auth:
            self._repo_section.setEnabled(False)

        self._clone_thread = QThread()
        self._clone_worker = _CloneWorker(url, self._dest)
        self._clone_worker.moveToThread(self._clone_thread)
        self._clone_thread.started.connect(self._clone_worker.run)
        self._clone_worker.finished.connect(self._on_done)
        self._clone_worker.finished.connect(self._clone_thread.quit)
        self._clone_thread.finished.connect(self._on_clone_thread_done)
        self._clone_thread.start()

    def _on_done(self, ok: bool, err: str, path: str):
        if self._cancelled:
            # Same as init: the download cannot be called back, so the copy is
            # on disk, but the user cancelled and it stays untracked.
            return
        if ok:
            self.cloned.emit(path)
            self.accept()
        else:
            self._show_error(self._friendly_clone_error(err))
            self._set_busy(False)
            if self._has_auth:
                self._repo_section.setEnabled(True)

    @staticmethod
    def _friendly_clone_error(err: str) -> str:
        e = err.lower()
        if "already exists" in e:
            return "A folder with that name is already where you chose to save it."
        if "not found" in e or "does not exist" in e:
            return "Repository not found — check the link is correct."
        if "authentication" in e or "denied" in e or "403" in e:
            return "Access denied — you may need permission to open this repository."
        if "could not resolve" in e or "unable to access" in e:
            return "Can't reach GitHub — check your internet connection."
        if "timed out" in e or "timeout" in e:
            return "Connection timed out — try again in a moment."
        return err or "Download failed — check the link and your internet connection."

    def _on_clone_thread_done(self):
        self._clone_thread = None
        self._clone_worker = None
        self._maybe_dispose()

    def _show_error(self, msg: str):
        self._error_label.setText(msg)
        self._error_label.show()

    # ── Disposal ──────────────────────────────────────────────────────────────

    def dispose(self):
        """
        Called by the opener once exec_() returns. The dialog is parented, so
        without this every "Track a Project" left another live child of the
        page behind with `cloned` still wired up.

        Deletion is deferred until nothing can still call back into us: a fetch
        or a clone already inside a subprocess cannot be stopped, and deleting
        the dialog out from under a pending signal takes the app down with it.
        """
        self._disposing = True
        self._maybe_dispose()

    def _maybe_dispose(self):
        if not self._disposing or self._init_running:
            return
        for t in (self._fetch_thread, self._clone_thread):
            if t is not None and t.isRunning():
                return
        self.deleteLater()

    def closeEvent(self, event):
        # quit() only asks the thread's event loop to stop; it cannot interrupt
        # a git command already running, so the old wait(500) froze the UI for
        # half a second and changed nothing. _cancelled is what makes a late
        # result harmless — QDialog's closeEvent rejects, which sets it — and
        # _maybe_dispose is what makes the wait unnecessary.
        for t in (self._fetch_thread, self._clone_thread):
            if t is not None:
                t.quit()
        super().closeEvent(event)
