"""Main commit detail panel — slides in from the right."""
from __future__ import annotations

import threading

import qtawesome as qta

from PyQt5.QtCore import Qt, QSize, QPropertyAnimation, QEasingCurve, QRect, QPoint, QTimer, pyqtSignal
from PyQt5.QtGui import QPainter, QColor, QBrush, QPen, QPainterPath, QPixmap, QFont
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFrame, QLineEdit,
)

from styles.theme import COLORS, scrollbar_style, hash_color
from ui.dialogs import confirm
from ui.dialogs.message_dialog import CommitMessageDialog
from .diff_renderer import (
    _VScrollArea, _trunc, _close_btn_style,
    _STATUS_COLOR, _MiniBar, _fade_in, _fade_out_and_remove, _divider, _Row,
    PANEL_W, CHANGES_W, SWIPE_THRESHOLD,
)
from .all_changes_popup import AllChangesPopup


# --- Button help text --------------------------------------------------------
# These buttons are where "for people who don't know git" is easiest to break:
# the two that undo your last snapshot sit next to each other, look alike, and
# only one of them destroys history.
#
# They were "Hard Revert" and "Soft Revert" — git vocabulary, and inverted:
# in git, revert is the *safe* operation (it adds a commit), while what this panel
# called Hard Revert is reset --hard plus a force-push. The one user who arrived
# knowing a little git read the danger backwards.
#
# The pair now names its object rather than its intensity: one acts on your files
# (Restore Previous Snapshot), the other on your history (Delete Snapshot). Both
# land on the same parent commit, so destination could only ever name one of them.
#
# Every tip answers the two questions a beginner actually has — what does this
# do to my files, and can I undo it — in that order, and none of them names the
# git command underneath. "Snapshot" is the word this app already uses for a
# commit (see the legend); keep it.
_TIPS = {
    "goto":
        "Put your files back the way they were at this snapshot. Nothing is "
        "lost — your later work is still in the history.",
    "goto_here":
        "Your files are already at this snapshot.",
    "branch":
        "Start a separate line of work from here, so you can try something "
        "without affecting the main version.",
    "push":
        "Send the snapshots you have saved on this branch up to GitHub, so "
        "they are backed up and your team can see them.",
    "push_pr":
        "This branch is protected, so your work goes up as a pull request for "
        "review instead of straight onto the branch.",
    "pull":
        "Bring down the work your team has added on GitHub so your copy is up "
        "to date.",
    "sync":
        "You and GitHub each have work the other does not have. This combines "
        "both into one, keeping everything.",
    "save":
        "Save your current edits as a new snapshot, with a note about what "
        "changed.",
    "clear":
        "Throw away every edit you have made since your last snapshot. This "
        "cannot be undone.",
    "delete_snapshot":
        "Delete the newest snapshot from this branch's history, here and on "
        "GitHub, as if it had never been taken. This cannot be undone.",
    "delete_snapshot_locked":
        "This branch is protected on GitHub, so its history cannot be "
        "rewritten.",
    "restore_previous":
        "Put the files back as they were at the previous snapshot, and record "
        "that as a new snapshot. Nothing is deleted, so you can change your "
        "mind later.",
    "merge":
        "Copy the work done on this branch into another branch.",
    "delete":
        "Remove this branch. Any work that exists only here is lost.",
}


class _HeaderAvatar(QWidget):
    """Circular avatar in the detail panel header — initials first, photo on load."""

    SIZE = 40

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(self.SIZE, self.SIZE)
        self._initials = ""
        self._color    = QColor("#6366f1")
        self._pixmap: QPixmap | None = None

    def set_author(self, name: str, avatar_url: str = ""):
        self._initials = (name[:1] + (name.split()[-1][:1] if " " in name else "")).upper()
        self._color    = QColor(hash_color(name))
        self._pixmap   = None
        self.update()
        if avatar_url:
            threading.Thread(target=self._fetch, args=(avatar_url,), daemon=True).start()

    def _fetch(self, url: str):
        try:
            import requests
            resp = requests.get(url, timeout=10)
            if resp.status_code == 200:
                pm = QPixmap()
                pm.loadFromData(resp.content)
                if not pm.isNull():
                    s = self.SIZE
                    self._pixmap = pm.scaled(s, s, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                    self.update()
        except Exception:
            pass

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        s = self.SIZE

        clip = QPainterPath()
        clip.addEllipse(0, 0, s, s)
        p.setClipPath(clip)

        if self._pixmap:
            src = self._pixmap
            x = (src.width()  - s) // 2
            y = (src.height() - s) // 2
            p.drawPixmap(0, 0, src, x, y, s, s)
        else:
            bg = QColor(self._color.red(), self._color.green(), self._color.blue(), 50)
            p.setBrush(QBrush(bg))
            p.setPen(Qt.NoPen)
            p.drawEllipse(0, 0, s, s)
            p.setClipping(False)
            p.setPen(QPen(self._color))
            p.setFont(QFont("Urbanist", s // 4, QFont.Bold))
            p.drawText(self.rect(), Qt.AlignCenter, self._initials)

        p.setClipping(False)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(self._color, 1.5))
        p.drawEllipse(1, 1, s - 2, s - 2)
        p.end()


class _FileCard(QWidget):
    """Card showing one changed file. Click to open the changes panel."""

    file_clicked = pyqtSignal(dict)
    include_changed = pyqtSignal(str, bool)   # path, included

    def __init__(self, info: dict, parent=None, selectable: bool = False):
        super().__init__(parent)
        self._info     = info
        self._selected = False
        self._check    = None
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self._apply_style()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        hdr = QWidget()
        hdr.setAttribute(Qt.WA_StyledBackground, True)
        hdr.setObjectName("fcHdr")
        self._hdr = hdr
        self._update_hdr_style()
        hdr.setFixedHeight(54)

        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(12, 0, 12, 0)
        hl.setSpacing(8)

        if selectable:
            # Untick to leave a file out of this save. Without this, the only way to
            # undo an accidentally committed secret or huge asset is a force-push.
            from PyQt5.QtWidgets import QCheckBox
            self._check = QCheckBox()
            self._check.setChecked(True)
            self._check.setCursor(Qt.PointingHandCursor)
            self._check.setToolTip("Include this file when you save changes")
            self._check.setStyleSheet(f"""
                QCheckBox {{ background: transparent; }}
                QCheckBox::indicator {{
                    width: 15px; height: 15px; border-radius: 4px;
                    border: 1px solid {COLORS['border']};
                    background: {COLORS['bg_secondary']};
                }}
                QCheckBox::indicator:checked {{
                    background: {COLORS['accent']};
                    border-color: {COLORS['accent']};
                }}
            """)
            self._check.toggled.connect(
                lambda on: self.include_changed.emit(info["path"], on))
            hl.addWidget(self._check)

        color = _STATUS_COLOR.get(info["status"], COLORS["accent"])
        dot = QLabel("●")
        dot.setFixedWidth(12)
        dot.setStyleSheet(f"background: transparent; font-size: 10px; color: {color};")
        hl.addWidget(dot)

        nb = QVBoxLayout()
        nb.setSpacing(1)
        nb.setAlignment(Qt.AlignVCenter)

        name_lbl = QLabel(_trunc(info["name"], 36))
        name_lbl.setToolTip(info["name"])
        name_lbl.setStyleSheet(
            f"background: transparent; font-size: 13px; font-weight: 600;"
            f" color: {COLORS['text_primary']};"
        )
        nb.addWidget(name_lbl)

        parts = info["path"].split("/")
        if len(parts) > 1:
            dir_text = "/".join(parts[:-1])
            dir_lbl = QLabel(_trunc(dir_text, 32))
            dir_lbl.setToolTip(dir_text)
            dir_lbl.setStyleSheet(
                f"background: transparent; font-size: 11px; color: {COLORS['text_muted']};"
            )
            nb.addWidget(dir_lbl)

        hl.addLayout(nb)
        hl.addStretch()

        if info["is_binary"]:
            bin_lbl = QLabel("binary")
            bin_lbl.setStyleSheet(f"background: transparent; font-size: 11px; color: {COLORS['text_muted']};")
            hl.addWidget(bin_lbl)
        else:
            counts = QLabel(f"+{info['insertions']}  −{info['deletions']}")
            counts.setStyleSheet(
                f"background: transparent; font-size: 12px;"
                f" color: {COLORS['text_muted']}; font-family: monospace;"
            )
            hl.addWidget(counts)
            hl.addWidget(_MiniBar(info["insertions"], info["deletions"]))

        chevron = QLabel("›")
        chevron.setStyleSheet(f"background: transparent; font-size: 17px; color: {COLORS['text_muted']};")
        hl.addWidget(chevron)

        root.addWidget(hdr)

    def set_selected(self, selected: bool):
        self._selected = selected
        self._update_hdr_style()

    def _apply_style(self):
        self.setStyleSheet("background: transparent; border-radius: 6px;")

    def _update_hdr_style(self):
        if self._selected:
            border_color = COLORS["accent"]
            bg = COLORS["bg_hover"]
        else:
            border_color = COLORS["border"]
            bg = COLORS["bg_card"]
        self._hdr.setStyleSheet(f"""
            #fcHdr {{
                background: {bg};
                border: 1px solid {border_color};
                border-radius: 6px;
            }}
        """) if hasattr(self, "_hdr") else None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.file_clicked.emit(self._info)
        super().mousePressEvent(event)

    def enterEvent(self, _):
        # _hdr fills the card and is opaque, so the hover highlight must be
        # applied to it (not `self`) to be visible.
        if not self._selected:
            self._hdr.setStyleSheet(f"""
                #fcHdr {{
                    background: {COLORS['bg_hover']};
                    border: 1px solid {COLORS['border']};
                    border-radius: 6px;
                }}
            """)

    def leaveEvent(self, _):
        self._update_hdr_style()


class DetailPanel(QWidget):
    """
    Slides in from the right edge of its parent when show_commit() is called.
    Parent must call reposition() whenever its size changes.
    """
    panel_toggled        = pyqtSignal(bool)
    file_selected        = pyqtSignal(dict)
    stash_file_selected  = pyqtSignal(dict)
    navigate_requested      = pyqtSignal(str)        # commit sha
    branch_create_requested = pyqtSignal(str, str, bool)  # sha, branch_name, move_stash
    push_requested          = pyqtSignal(str)          # branch name (kept for compat)
    pr_open_requested       = pyqtSignal(str)          # branch name → triggers PR wizard
    pull_requested          = pyqtSignal(str)          # branch name
    sync_requested          = pyqtSignal(str)          # branch name (merge remote into local)
    merge_requested         = pyqtSignal(str, str)    # source_branch, target_branch
    save_stash_requested    = pyqtSignal(str, str, str, str, object)  # sha, stash_ref, message, branch, files|None
    clear_stash_requested   = pyqtSignal(str, str)    # commit sha, stash_ref
    hard_revert_requested   = pyqtSignal(str, str)   # branch, target_sha
    soft_revert_requested   = pyqtSignal(str, str, str)   # branch, tip_sha, parent_sha
    delete_branch_requested = pyqtSignal(str, str)    # branch name, parent sha
    checkout_branch_requested = pyqtSignal(str)       # branch name

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        # Paths the user has unticked in the Unsaved section. Kept as an exclusion
        # set rather than an inclusion set so newly-appearing files default to
        # included — a file that shows up mid-edit should not be silently dropped.
        self._excluded_files: set = set()
        self.setFixedWidth(PANEL_W)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            DetailPanel {{
                background: {COLORS['bg_secondary']};
                border-left: 1px solid {COLORS['border']};
            }}
        """)
        self.raise_()

        self._anim = QPropertyAnimation(self, b"geometry")
        self._anim.setDuration(220)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)

        self._visible = False
        self._protected_branch_name: str | None = None
        self._current_action_branch: str = ""
        self._viewer_mode: bool = False
        self._setup_ui()
        self._place(visible=False, animate=False)

    # ── UI ────────────────────────────────────────────────────────────────────

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QWidget()
        header.setObjectName("panelHeader")
        header.setFixedHeight(64)
        header.setStyleSheet(f"""
            #panelHeader {{
                background: {COLORS['bg_card']};
                border-bottom: 1px solid {COLORS['border']};
            }}
        """)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(20, 0, 16, 0)
        header_layout.setSpacing(14)

        self._header_avatar = _HeaderAvatar()
        header_layout.addWidget(self._header_avatar)

        name_block = QVBoxLayout()
        name_block.setSpacing(2)
        name_block.setContentsMargins(0, 0, 0, 0)
        name_block.setAlignment(Qt.AlignVCenter)

        self._header_name = QLabel("—")
        self._header_name.setStyleSheet(
            f"background: transparent; font-size: 15px; font-weight: 600; color: {COLORS['text_primary']};"
        )
        self._header_branch = QLabel("—")
        self._header_branch.setStyleSheet(
            f"background: transparent; font-size: 12px; color: {COLORS['text_muted']};"
        )
        _warn = COLORS.get("warning", "#f59e0b")
        self._protected_badge = QWidget()
        self._protected_badge.setStyleSheet("background: transparent;")
        _badge_hl = QHBoxLayout(self._protected_badge)
        _badge_hl.setContentsMargins(0, 0, 0, 0)
        _badge_hl.setSpacing(3)
        _badge_icon = QLabel()
        _badge_icon.setPixmap(qta.icon("ph.lock", color=_warn).pixmap(10, 10))
        _badge_icon.setStyleSheet("background: transparent;")
        _badge_text = QLabel("Protected")
        _badge_text.setStyleSheet(f"background: transparent; font-size: 11px; color: {_warn};")
        _badge_hl.addWidget(_badge_icon)
        _badge_hl.addWidget(_badge_text)
        self._protected_badge.hide()

        branch_row = QHBoxLayout()
        branch_row.setSpacing(6)
        branch_row.setContentsMargins(0, 0, 0, 0)
        branch_row.addWidget(self._header_branch)
        branch_row.addWidget(self._protected_badge)
        branch_row.addStretch()

        name_block.addWidget(self._header_name)
        name_block.addLayout(branch_row)
        header_layout.addLayout(name_block)
        header_layout.addStretch()

        close_btn = QPushButton()
        close_btn.setIcon(qta.icon("fa5s.times", color=COLORS["text_muted"]))
        close_btn.setIconSize(QSize(12, 12))
        close_btn.setFixedSize(40, 40)
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.setStyleSheet(_close_btn_style(COLORS))
        close_btn.clicked.connect(self.hide_panel)
        header_layout.addWidget(close_btn)
        root.addWidget(header)

        scroll = _VScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }\n" + scrollbar_style())

        content = QWidget()
        content.setStyleSheet("background: transparent;")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(20, 20, 20, 20)
        content_layout.setSpacing(16)

        self._sha    = _Row("Committed on")
        self._branch = _Row("Branch")
        self._author = _Row("Made by")
        self._date   = _Row("When")

        content_layout.addWidget(self._sha)
        content_layout.addWidget(_divider())
        content_layout.addWidget(self._branch)
        content_layout.addWidget(self._author)
        content_layout.addWidget(self._date)
        content_layout.addWidget(_divider())

        msg_label = QLabel("Description")
        msg_label.setStyleSheet(
            f"background: transparent; font-size: 11px; font-weight: 600; color: {COLORS['text_muted']};"
        )
        content_layout.addWidget(msg_label)

        self._message = QLabel("—")
        self._message.setWordWrap(True)
        self._message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._message.setStyleSheet(f"background: transparent; font-size: 14px; color: {COLORS['text_primary']}; line-height: 1.5;")
        content_layout.addWidget(self._message)

        content_layout.addWidget(_divider())

        self._goto_btn = QPushButton("Go to this snapshot")
        self._goto_btn.setIcon(qta.icon("fa5s.arrow-right", color=COLORS['text_on_accent']))
        self._goto_btn.setCursor(Qt.PointingHandCursor)
        self._goto_btn.setStyleSheet(f"""
            QPushButton {{
                background: {COLORS['accent']}; border: none; border-radius: 8px;
                color: {COLORS['text_on_accent']}; font-size: 13px; font-weight: 600; padding: 9px 16px;
            }}
            QPushButton:hover {{ background: {COLORS['accent_dim']}; }}
        """)
        self._goto_btn.setToolTip(_TIPS["goto"])
        self._goto_btn.clicked.connect(self._on_goto)
        content_layout.addWidget(self._goto_btn)

        self._branch_btn = QPushButton("Create new branch")
        self._branch_btn.setIcon(qta.icon("fa5s.code-branch", color=COLORS['text_secondary']))
        self._branch_btn.setCursor(Qt.PointingHandCursor)
        self._branch_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent;
                border: 1px solid {COLORS['border']};
                border-radius: 8px;
                color: {COLORS['text_secondary']};
                font-size: 13px; font-weight: 600; padding: 9px 16px;
            }}
            QPushButton:hover {{
                border-color: {COLORS['accent']};
                color: {COLORS['accent']};
            }}
        """)
        self._branch_btn.setToolTip(_TIPS["branch"])
        self._branch_btn.clicked.connect(self._on_create_branch)
        content_layout.addWidget(self._branch_btn)

        self._push_btn = QPushButton("Upload")
        self._push_btn.setIcon(qta.icon("mdi.upload", color=COLORS['text_secondary']))
        self._push_btn.setCursor(Qt.PointingHandCursor)
        self._push_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent;
                border: 1px solid {COLORS['border']};
                border-radius: 8px;
                color: {COLORS['text_secondary']};
                font-size: 13px; font-weight: 600; padding: 9px 16px;
            }}
            QPushButton:hover {{
                border-color: {COLORS['accent']};
                color: {COLORS['accent']};
            }}
        """)
        self._push_btn.clicked.connect(self._on_push)
        self._push_btn.hide()
        content_layout.addWidget(self._push_btn)

        self._pull_btn = QPushButton("Pull latest")
        self._pull_btn.setIcon(qta.icon("fa5s.cloud-download-alt", color=COLORS['text_secondary']))
        self._pull_btn.setCursor(Qt.PointingHandCursor)
        self._pull_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent;
                border: 1px solid {COLORS['border']};
                border-radius: 8px;
                color: {COLORS['text_secondary']};
                font-size: 13px; font-weight: 600; padding: 9px 16px;
            }}
            QPushButton:hover {{
                border-color: {COLORS['accent']};
                color: {COLORS['accent']};
            }}
        """)
        self._pull_btn.setToolTip(_TIPS["pull"])
        self._pull_btn.clicked.connect(self._on_pull)
        self._pull_btn.hide()
        content_layout.addWidget(self._pull_btn)

        self._sync_btn = QPushButton("Sync with remote")
        self._sync_btn.setIcon(qta.icon("fa5s.sync", color=COLORS['text_secondary']))
        self._sync_btn.setCursor(Qt.PointingHandCursor)
        self._sync_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent;
                border: 1px solid {COLORS['border']};
                border-radius: 8px;
                color: {COLORS['text_secondary']};
                font-size: 13px; font-weight: 600; padding: 9px 16px;
            }}
            QPushButton:hover {{
                border-color: {COLORS['accent']};
                color: {COLORS['accent']};
            }}
        """)
        self._sync_btn.setToolTip(_TIPS["sync"])
        self._sync_btn.clicked.connect(self._on_sync)
        self._sync_btn.hide()
        content_layout.addWidget(self._sync_btn)

        def _action_style(color: str) -> str:
            return (f"QPushButton {{ background: transparent;"
                    f" border: 1px solid {color}; border-radius: 8px;"
                    f" color: {color}; font-size: 13px; font-weight: 600; padding: 9px 16px; }}"
                    f"QPushButton:hover {{ background: {color}; color: {COLORS['text_on_accent']}; }}"
                    f"QPushButton:disabled {{ border-color: {COLORS['border']};"
                    f" color: {COLORS['text_muted']}; }}")


        self._save_stash_btn = QPushButton("Save Changes")
        self._save_stash_btn.setCursor(Qt.PointingHandCursor)
        self._save_stash_btn.setStyleSheet(_action_style(COLORS["accent"]))
        self._save_stash_btn.setToolTip(_TIPS["save"])
        self._save_stash_btn.clicked.connect(self._on_save_stash)
        self._save_stash_btn.hide()
        content_layout.addWidget(self._save_stash_btn)

        self._clear_stash_btn = QPushButton("Clear Changes")
        self._clear_stash_btn.setCursor(Qt.PointingHandCursor)
        self._clear_stash_btn.setStyleSheet(_action_style(COLORS["danger"]))
        self._clear_stash_btn.setToolTip(_TIPS["clear"])
        self._clear_stash_btn.clicked.connect(self._on_clear_stash)
        self._clear_stash_btn.hide()
        content_layout.addWidget(self._clear_stash_btn)

        self._hard_revert_btn = QPushButton("Delete Snapshot")
        self._hard_revert_btn.setCursor(Qt.PointingHandCursor)
        self._hard_revert_btn.setStyleSheet(_action_style(COLORS["warning"]))
        self._hard_revert_btn.setToolTip(_TIPS["delete_snapshot"])
        self._hard_revert_btn.clicked.connect(self._on_hard_revert)
        self._hard_revert_btn.hide()
        content_layout.addWidget(self._hard_revert_btn)

        self._soft_revert_btn = QPushButton("Restore Previous Snapshot")
        self._soft_revert_btn.setCursor(Qt.PointingHandCursor)
        self._soft_revert_btn.setStyleSheet(_action_style(COLORS["text_secondary"]))
        self._soft_revert_btn.setToolTip(_TIPS["restore_previous"])
        self._soft_revert_btn.clicked.connect(self._on_soft_revert)
        self._soft_revert_btn.hide()
        content_layout.addWidget(self._soft_revert_btn)

        self._merge_btn = QPushButton("Merge into…")
        self._merge_btn.setCursor(Qt.PointingHandCursor)
        self._merge_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: 1px solid {COLORS['border']};
                border-radius: 8px; color: {COLORS['text_secondary']};
                font-size: 13px; font-weight: 600; padding: 9px 16px;
            }}
            QPushButton:hover {{ border-color: {COLORS['accent']}; color: {COLORS['accent']}; }}
            QPushButton:disabled {{ color: {COLORS['text_muted']}; }}
        """)
        self._merge_btn.setToolTip(_TIPS["merge"])
        self._merge_btn.clicked.connect(self._on_merge)
        self._merge_btn.hide()
        content_layout.addWidget(self._merge_btn)

        self._delete_branch_btn = QPushButton("Delete Branch")
        self._delete_branch_btn.setCursor(Qt.PointingHandCursor)
        self._delete_branch_btn.setStyleSheet(_action_style(COLORS["danger"]))
        self._delete_branch_btn.setToolTip(_TIPS["delete"])
        self._delete_branch_btn.clicked.connect(self._on_delete_branch)
        self._delete_branch_btn.hide()
        content_layout.addWidget(self._delete_branch_btn)

        # A teammate's branch could be merged or viewed but never actually worked
        # on — there was no way to switch onto one from inside the app.
        self._work_branch_btn = QPushButton("Work on This Branch")
        self._work_branch_btn.setCursor(Qt.PointingHandCursor)
        self._work_branch_btn.setStyleSheet(_action_style(COLORS["accent"]))
        self._work_branch_btn.setToolTip(
            "Switch your files to this branch so you can make changes on it."
        )
        self._work_branch_btn.clicked.connect(self._on_work_branch)
        self._work_branch_btn.hide()
        content_layout.addWidget(self._work_branch_btn)

        self._stash_section = QWidget()
        self._stash_section.setStyleSheet("background: transparent;")
        self._stash_section.hide()
        stash_vl = QVBoxLayout(self._stash_section)
        stash_vl.setContentsMargins(0, 0, 0, 0)
        stash_vl.setSpacing(6)

        stash_hdr = QWidget()
        stash_hdr.setStyleSheet("background: transparent;")
        stash_hl = QHBoxLayout(stash_hdr)
        stash_hl.setContentsMargins(0, 0, 0, 0)
        stash_hl.setSpacing(0)

        self._stash_label = QLabel("Unsaved")
        self._stash_label.setStyleSheet(
            f"background: transparent; font-size: 11px; font-weight: 600;"
            f" color: {COLORS['warning']};"
        )
        stash_hl.addWidget(self._stash_label)
        stash_hl.addStretch()

        self._view_stash_btn = QPushButton("View all →")
        self._view_stash_btn.setCursor(Qt.PointingHandCursor)
        self._view_stash_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                font-size: 11px; color: {COLORS['warning']};
                padding: 0;
            }}
            QPushButton:hover {{ color: {COLORS['text_primary']}; }}
        """)
        self._view_stash_btn.hide()
        self._view_stash_btn.clicked.connect(self._open_stash_view)
        stash_hl.addWidget(self._view_stash_btn)

        stash_vl.addWidget(stash_hdr)

        self._stash_files_container = QWidget()
        self._stash_files_container.setStyleSheet("background: transparent;")
        self._stash_files_layout = QVBoxLayout(self._stash_files_container)
        self._stash_files_layout.setContentsMargins(0, 0, 0, 0)
        self._stash_files_layout.setSpacing(6)
        stash_vl.addWidget(self._stash_files_container)

        content_layout.addWidget(self._stash_section)
        content_layout.addWidget(_divider())

        files_hdr = QWidget()
        files_hdr.setStyleSheet("background: transparent;")
        fhl = QHBoxLayout(files_hdr)
        fhl.setContentsMargins(0, 0, 0, 0)
        fhl.setSpacing(0)

        self._files_label = QLabel("Changes")
        self._files_label.setStyleSheet(
            f"background: transparent; font-size: 11px; font-weight: 600;"
            f" color: {COLORS['text_muted']};"
        )
        fhl.addWidget(self._files_label)
        fhl.addStretch()

        self._view_all_btn = QPushButton("View all →")
        self._view_all_btn.setCursor(Qt.PointingHandCursor)
        self._view_all_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                font-size: 11px; color: {COLORS['accent']};
                padding: 0;
            }}
            QPushButton:hover {{ color: {COLORS['text_primary']}; }}
        """)
        self._view_all_btn.hide()
        self._view_all_btn.clicked.connect(self._open_all_changes)
        fhl.addWidget(self._view_all_btn)
        content_layout.addWidget(files_hdr)

        self._files_container = QWidget()
        self._files_container.setStyleSheet("background: transparent;")
        self._files_layout = QVBoxLayout(self._files_container)
        self._files_layout.setContentsMargins(0, 0, 0, 0)
        self._files_layout.setSpacing(6)
        content_layout.addWidget(self._files_container)

        content_layout.addStretch()
        scroll.setWidget(content)
        scroll.viewport().setStyleSheet("background: transparent;")
        root.addWidget(scroll)

    # ── Public ────────────────────────────────────────────────────────────────

    def _populate_files(self, files: list):
        self._files_data = files
        while self._files_layout.count():
            item = self._files_layout.takeAt(0)
            w = item.widget()
            if w:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        self._file_cards: list[_FileCard] = []
        self._selected_card: _FileCard | None = None
        n = len(files)
        self._files_label.setText(f"Changes  —  {n} file{'s' if n != 1 else ''}")
        self._view_all_btn.setVisible(n > 0)
        for info in files:
            card = _FileCard(info)
            card.file_clicked.connect(self._on_file_card_clicked)
            self._files_layout.addWidget(card)
            self._file_cards.append(card)

    def _open_all_changes(self):
        files = getattr(self, "_files_data", [])
        if not files:
            return
        commit_label = self._header_branch.text()
        popup = AllChangesPopup(files, commit_label, self.parent())
        popup.show()

    def _on_file_card_clicked(self, info: dict):
        for card in getattr(self, "_stash_cards", []):
            card.set_selected(False)
        for card in self._file_cards:
            card.set_selected(card._info is info)
        self._selected_card = next((c for c in self._file_cards if c._info is info), None)
        self.file_selected.emit(info)

    def _on_stash_card_clicked(self, info: dict):
        for card in getattr(self, "_file_cards", []):
            card.set_selected(False)
        self._selected_card = None
        for card in getattr(self, "_stash_cards", []):
            card.set_selected(card._info is info)
        self.stash_file_selected.emit(info)

    def deselect_files(self):
        for card in getattr(self, "_file_cards", []):
            card.set_selected(False)
        for card in getattr(self, "_stash_cards", []):
            card.set_selected(False)
        self._selected_card = None

    def lock_actions(self):
        for btn in (self._goto_btn, self._branch_btn, self._push_btn,
                    self._pull_btn, self._sync_btn, self._merge_btn, self._hard_revert_btn,
                    self._soft_revert_btn, self._delete_branch_btn,
                    self._work_branch_btn,
                    self._save_stash_btn, self._clear_stash_btn):
            btn.setEnabled(False)

    def unlock_actions(self):
        self._refresh_goto_btn()
        self._branch_btn.setEnabled(True)
        self._merge_btn.setEnabled(True)
        for btn in (self._push_btn, self._pull_btn, self._sync_btn,
                    self._hard_revert_btn, self._soft_revert_btn,
                    self._delete_branch_btn, self._work_branch_btn):
            if btn.isVisible():
                btn.setEnabled(True)
        self._apply_hard_revert_protection()

    def set_merge_state(self, show: bool, source_branch: str, all_branches: list,
                        default_branch: str = "main", branch_colors: dict = None):
        self._merge_source = source_branch
        self._merge_branches = [b for b in all_branches if b != source_branch]
        self._merge_default = default_branch
        self._merge_branch_colors = branch_colors or {}
        self._merge_btn.setVisible(show)

    def _on_merge(self):
        current_branch = getattr(self, "_merge_source", "")
        branches = getattr(self, "_merge_branches", [])
        default = getattr(self, "_merge_default", "main")
        colors = getattr(self, "_merge_branch_colors", {})
        if not current_branch or not branches:
            return
        from ui.dialogs.confirm_dialog import MergeDialog
        dlg = MergeDialog(self, source_branch=current_branch,
                          branches=branches, default_branch=default,
                          branch_colors=colors)
        if dlg.exec_() == MergeDialog.Accepted:
            target = dlg.get_target()
            if target:
                self.lock_actions()
                self.merge_requested.emit(target, current_branch)

    def set_pull_state(self, can_pull: bool, branch: str):
        self._pull_branch = branch
        self._pull_btn.setVisible(can_pull)
        self._pull_btn.setEnabled(can_pull)

    def set_sync_state(self, is_diverged: bool, branch: str):
        self._sync_branch = branch
        self._sync_btn.setVisible(is_diverged)
        self._sync_btn.setEnabled(is_diverged)

    def _on_sync(self):
        branch = getattr(self, "_sync_branch", "")
        if branch:
            self.lock_actions()
            self.sync_requested.emit(branch)

    def _on_pull(self):
        branch = getattr(self, "_pull_branch", "")
        if branch:
            self.lock_actions()
            self.pull_requested.emit(branch)

    def _on_save_stash(self):
        sha       = getattr(self, "_current_sha", "")
        stash_ref = getattr(self, "_stash_ref", "")
        if not sha:
            return
        total  = len(getattr(self, "_stash_data", []))
        chosen = self._included_paths()
        n      = total if chosen is None else len(chosen)
        subtitle = (f"Saving all {total} changed file{'s' if total != 1 else ''}."
                    if chosen is None else
                    f"Saving {n} of {total} changed files — the rest stay unsaved.")
        dlg = CommitMessageDialog(self, subtitle=subtitle, multiline=True)
        if dlg.exec_() != CommitMessageDialog.Accepted:
            return
        msg = dlg.get_message()
        if not msg:
            return
        body = dlg.get_body()
        if body:
            msg = msg + "\n\n" + body
        branch = getattr(self, "_action_branch", "")
        self.lock_actions()
        # None => stage everything (unchanged behaviour). A list => only these files.
        self.save_stash_requested.emit(sha, stash_ref, msg, branch, self._included_paths())

    def set_commit_actions(self, branch: str, parent_sha: str,
                            has_parent: bool, is_first_of_branch: bool,
                            is_main: bool, is_head: bool,
                            is_remote_head: bool = False,
                            is_merge_commit: bool = False,
                            branch_depth: int = 0,
                            is_remote_branch: bool = False,
                            is_remote_only: bool = False,
                            is_protected: bool = False,
                            can_push: bool = True):
        self._last_action_kwargs = dict(
            branch=branch, parent_sha=parent_sha, has_parent=has_parent,
            is_first_of_branch=is_first_of_branch, is_main=is_main,
            is_head=is_head, is_remote_head=is_remote_head,
            is_merge_commit=is_merge_commit,
            branch_depth=branch_depth, is_remote_branch=is_remote_branch,
        )

        self._action_branch          = branch
        self._action_parent_sha      = parent_sha
        self._action_is_merge_commit = is_merge_commit
        self._is_remote_head         = is_remote_head
        self._current_action_branch  = branch
        self._viewer_mode            = not can_push
        if is_protected:
            self._protected_branch_name = branch
        elif self._protected_branch_name == branch:
            self._protected_branch_name = None
        self._protected_badge.setVisible(is_protected)
        self._protected_badge.setToolTip(
            "This branch is protected on GitHub.\n"
            "Direct pushes are blocked — use a Pull Request instead."
            if is_protected else "")

        if not can_push:
            self._branch_btn.hide()
            self._hard_revert_btn.hide()
            self._soft_revert_btn.hide()
            self._delete_branch_btn.hide()
            self._merge_btn.hide()
            self._work_branch_btn.hide()
            return

        # A branch tip that exists on the remote but isn't checked out here — i.e.
        # a teammate's branch. Decided before the is_remote_only early return below,
        # which hides everything and bails out.
        show_work = bool(branch) and is_remote_head and not is_head
        self._work_branch_btn.setVisible(show_work)
        self._work_branch_btn.setEnabled(show_work)
        if show_work:
            self._work_branch_btn.setText(f"Work on “{branch}”")

        if is_remote_only:
            self._goto_btn.hide()
            self._branch_btn.hide()
            self._hard_revert_btn.hide()
            self._soft_revert_btn.hide()
            self._delete_branch_btn.hide()
            return

        can_branch = branch_depth < 2
        self._branch_btn.setVisible(can_branch)
        self._branch_btn.setEnabled(can_branch)

        if not is_head:
            self._hard_revert_btn.hide()
            self._soft_revert_btn.hide()
            if not is_remote_head:
                self._delete_branch_btn.hide()
                return

        show_delete = not is_main and bool(branch) and (is_head or is_remote_head) and not is_merge_commit and is_first_of_branch
        self._delete_branch_btn.setVisible(show_delete)
        self._delete_branch_btn.setEnabled(show_delete)

        if is_first_of_branch:
            self._hard_revert_btn.hide()
            self._soft_revert_btn.hide()
        else:
            show_hard = has_parent and bool(branch)
            show_soft = show_hard
            self._hard_revert_btn.setVisible(show_hard)
            self._hard_revert_btn.setEnabled(show_hard)
            self._soft_revert_btn.setVisible(show_soft)
            self._soft_revert_btn.setEnabled(show_soft)

        self._current_action_branch = branch or ""
        self._apply_hard_revert_protection()

    def _on_goto(self):
        if getattr(self, "_current_sha", None):
            self.lock_actions()
            self.navigate_requested.emit(self._current_sha)

    def _on_create_branch(self):
        sha = getattr(self, "_current_sha", None)
        if not sha:
            return
        dlg = CommitMessageDialog(self, title="Create Branch",
                                   placeholder="Branch name…")
        if dlg.exec_() != CommitMessageDialog.Accepted:
            return
        name = dlg.get_message()
        if not name:
            return
        move_stash = False
        from core.ops import get_stash_ref_for_commit
        if get_stash_ref_for_commit(self._repo_path, sha):
            from ui.dialogs.confirm_dialog import ConfirmDialog
            ask = ConfirmDialog(
                self,
                title="Move unsaved changes?",
                body="This commit has unsaved changes. Move them to the new branch?",
                confirm_text="Move",
                danger=False,
            )
            move_stash = ask.exec_() == ConfirmDialog.Accepted
        self.lock_actions()
        self.branch_create_requested.emit(sha, name, move_stash)

    def set_branch_protection(self, protected_branch: str | None):
        self._protected_branch_name = protected_branch
        self._apply_hard_revert_protection()
        self._refresh_push_btn_label()

    def _refresh_push_btn_label(self):
        branch = getattr(self, "_push_branch", "")
        protected = bool(self._protected_branch_name) and branch == self._protected_branch_name
        self._push_btn.setText("Open Pull Request" if protected else "Upload")
        self._push_btn.setToolTip(_TIPS["push_pr" if protected else "push"])

    def _apply_hard_revert_protection(self):
        protected = (
            bool(self._protected_branch_name)
            and self._current_action_branch == self._protected_branch_name
            and self._hard_revert_btn.isVisible()
        )
        self._hard_revert_btn.setEnabled(not protected)
        self._hard_revert_btn.setToolTip(
            _TIPS["delete_snapshot_locked" if protected else "delete_snapshot"]
        )
        self._protected_badge.setVisible(protected)

    def set_push_state(self, can_push: bool, branch: str = "", is_protected: bool = False):
        self._push_branch = branch
        self._push_btn.setVisible(can_push)
        self._push_btn.setEnabled(can_push)
        self._refresh_push_btn_label()

    def _on_push(self):
        branch = getattr(self, "_push_branch", "")
        if branch:
            self.lock_actions()
            if self._protected_branch_name and branch == self._protected_branch_name:
                self.pr_open_requested.emit(branch)
            else:
                self.push_requested.emit(branch)

    def _on_hard_revert(self):
        branch   = getattr(self, "_action_branch", "")
        sha      = getattr(self, "_action_parent_sha", "")
        is_merge = getattr(self, "_action_is_merge_commit", False)
        if not branch or not sha:
            return
        if is_merge:
            title = "Undo Merge"
            body  = (f"Undo the merge on '{branch}'?\n\n"
                     f"The files go back to how they were before the merge, and "
                     f"the merge is deleted from the history here and on GitHub. "
                     f"This cannot be undone.")
        else:
            title = "Delete Snapshot"
            body  = (f"Delete the newest snapshot on '{branch}'?\n\n"
                     f"The files go back to the previous snapshot, and the newest "
                     f"one is deleted from the history here and on GitHub. "
                     f"This cannot be undone.")
        if confirm(self, title, body, "Yes"):
            self.lock_actions()
            self.hard_revert_requested.emit(branch, sha)

    def _on_soft_revert(self):
        branch = getattr(self, "_action_branch", "")
        tip    = getattr(self, "_current_sha", "")
        parent = getattr(self, "_action_parent_sha", "")
        if branch and tip:
            self.lock_actions()
            self.soft_revert_requested.emit(branch, tip, parent)

    def _on_delete_branch(self):
        branch = getattr(self, "_action_branch", "")
        if not branch:
            return
        if confirm(self, "Delete branch",
                   f"Delete '{branch}' locally and from remote?", "Delete"):
            self.lock_actions()
            parent_sha = getattr(self, "_action_parent_sha", "")
            self.delete_branch_requested.emit(branch, parent_sha)

    def _on_work_branch(self):
        branch = getattr(self, "_action_branch", "")
        if not branch:
            return
        self.lock_actions()
        self.checkout_branch_requested.emit(branch)

    def _on_clear_stash(self):
        sha       = getattr(self, "_current_sha", "")
        stash_ref = getattr(self, "_stash_ref", "")
        if sha:
            if confirm(self, "Clear unsaved changes",
                       "Permanently discard all unsaved changes? This cannot be undone."):
                self.lock_actions()
                self.clear_stash_requested.emit(sha, stash_ref)

    def set_head_sha(self, head_sha: str):
        self._head_sha = head_sha
        self._refresh_goto_btn()

    def _refresh_goto_btn(self):
        is_current = bool(
            getattr(self, "_current_sha", None) and
            self._current_sha == getattr(self, "_head_sha", "")
        )
        self._goto_btn.setText("You are here" if is_current else "Go to this snapshot")
        self._goto_btn.setEnabled(not is_current)
        self._goto_btn.setToolTip(_TIPS["goto_here" if is_current else "goto"])
        self._goto_btn.setStyleSheet(f"""
            QPushButton {{
                background: {'transparent' if is_current else COLORS['accent']};
                border: {'1px solid ' + COLORS['border'] if is_current else 'none'};
                border-radius: 8px;
                color: {COLORS['text_muted'] if is_current else COLORS['text_on_accent']};
                font-size: 13px; font-weight: 600; padding: 9px 16px;
            }}
            QPushButton:hover {{
                background: {COLORS['bg_hover'] if is_current else COLORS['accent_dim']};
            }}
        """)

    def set_repo_path(self, path: str):
        self._repo_path = path

    def set_stash_shas(self, shas: set):
        self._stash_shas = shas

    def show_commit(self, commit, detail: dict, avatar_url: str = "",
                    display_author: str = None, files: list = None,
                    stash_ref=None, stash_files=None):
        self._current_sha = commit.sha
        self._refresh_goto_btn()
        self._save_stash_btn.hide()
        self._clear_stash_btn.hide()
        has_stash = commit.sha in getattr(self, "_stash_shas", set())
        self._stash_section.setVisible(has_stash)
        if has_stash:
            self._populate_stash_files(stash_ref, stash_files)
        shown_name = display_author or commit.author
        self._header_avatar.set_author(commit.author, avatar_url)
        self._header_name.setText(shown_name)
        self._header_branch.setText(commit.branch or "—")

        d = commit.date
        saved_at = f"{d.day} {d.strftime('%b')} {d.year}  {d.strftime('%H:%M')}"
        self._sha.set(saved_at, color=COLORS["text_secondary"])
        self._branch.set(commit.branch)
        self._author.set(commit.author, color=COLORS["text_secondary"])
        self._date.set(commit.date_str, color=COLORS["text_secondary"])
        self._message.setText(detail.get("message", commit.message))
        self._populate_files(files or [])

        if not self._visible:
            self._place(visible=True, animate=True)

    def _populate_stash_files(self, stash_ref=None, stash_files=None):
        from core.ops import (get_stash_ref_for_commit, get_stash_diff_files,
                              has_uncommitted_changes, get_working_dir_diff_files)
        repo_path = getattr(self, "_repo_path", "")
        if not repo_path or not self._current_sha:
            return

        while self._stash_files_layout.count():
            item = self._stash_files_layout.takeAt(0)
            w = item.widget()
            if w:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        self._stash_cards_by_path: dict[str, _FileCard] = {}

        # `stash_ref`/`stash_files` arrive from the detail worker, which resolved them
        # on a background thread. Doing it here cost four git processes — about
        # 150 ms of frozen UI — on every click, and clicking a commit is the most
        # common thing anyone does in this app.
        if stash_ref is None:
            stash_ref = get_stash_ref_for_commit(repo_path, self._current_sha)
            stash_files = None
        is_head = self._current_sha == getattr(self, "_head_sha", "")
        self._stash_ref = stash_ref

        if stash_files is not None:
            files = stash_files
            if not files and not stash_ref:
                self._stash_section.hide()
                return
        elif stash_ref:
            files = get_stash_diff_files(repo_path, stash_ref)
        elif is_head and has_uncommitted_changes(repo_path):
            files = get_working_dir_diff_files(repo_path)
        else:
            self._stash_section.hide()
            return

        n = len(files)
        self._stash_label.setText(f"Unsaved  —  {n} file{'s' if n != 1 else ''}")
        self._view_stash_btn.setVisible(n > 0)
        if not getattr(self, "_is_remote_head", False):
            self._clear_stash_btn.setVisible(n > 0)
            self._clear_stash_btn.setEnabled(n > 0)
            self._save_stash_btn.setVisible(n > 0)
            self._save_stash_btn.setEnabled(n > 0)
            self._refresh_save_btn_label()
        self._stash_data = files
        self._excluded_files &= {f["path"] for f in files}

        for info in files:
            card = _FileCard(info)
            card.file_clicked.connect(self._on_stash_card_clicked)
            self._stash_files_layout.addWidget(card)
            _fade_in(card)
            self._stash_cards_by_path[info["path"]] = card

    def _on_include_changed(self, path: str, included: bool):
        if included:
            self._excluded_files.discard(path)
        else:
            self._excluded_files.add(path)
        self._refresh_save_btn_label()

    def _included_paths(self):
        """Paths to stage, or None to stage everything (the historic behaviour)."""
        all_paths = [f["path"] for f in getattr(self, "_stash_data", [])]
        chosen = [p for p in all_paths if p not in self._excluded_files]
        if not all_paths or len(chosen) == len(all_paths):
            return None
        return chosen

    def _refresh_save_btn_label(self):
        """Make the exclusion visible on the button itself, so a user cannot save a
        partial commit while believing everything was included."""
        total = len(getattr(self, "_stash_data", []))
        chosen = self._included_paths()
        if chosen is None or total == 0:
            self._save_stash_btn.setText("Save Changes")
        else:
            self._save_stash_btn.setText(f"Save {len(chosen)} of {total} Files")

    def update_uncommitted_files(self, files: list):
        old_cards: dict[str, _FileCard] = getattr(self, "_stash_cards_by_path", {})
        old_info:  dict[str, dict]      = getattr(self, "_stash_info_by_path",  {})
        new_paths = {f["path"] for f in files}

        for path, card in list(old_cards.items()):
            if path not in new_paths:
                _fade_out_and_remove(card, self._stash_files_layout)
                del old_cards[path]
                old_info.pop(path, None)

        for info in files:
            path = info["path"]
            prev = old_info.get(path)
            stats_changed = (prev is None or
                             prev.get("insertions") != info.get("insertions") or
                             prev.get("deletions")  != info.get("deletions")  or
                             prev.get("status")     != info.get("status"))
            if path not in old_cards:
                card = _FileCard(info, selectable=True)
                card.include_changed.connect(self._on_include_changed)
                if info["path"] in self._excluded_files:
                    card._check.setChecked(False)
                card.file_clicked.connect(self._on_stash_card_clicked)
                self._stash_files_layout.addWidget(card)
                _fade_in(card)
                old_cards[path] = card
                old_info[path]  = info
            elif stats_changed:
                old_card = old_cards[path]
                idx = self._stash_files_layout.indexOf(old_card)
                old_card.hide()
                old_card.setParent(None)
                old_card.deleteLater()

                card = _FileCard(info, selectable=True)
                card.include_changed.connect(self._on_include_changed)
                if info["path"] in self._excluded_files:
                    card._check.setChecked(False)
                card.file_clicked.connect(self._on_stash_card_clicked)
                if idx >= 0:
                    self._stash_files_layout.insertWidget(idx, card)
                else:
                    self._stash_files_layout.addWidget(card)
                old_cards[path] = card
                old_info[path]  = info

        self._stash_cards_by_path = old_cards
        self._stash_info_by_path  = old_info
        self._stash_data = files
        self._excluded_files &= {f["path"] for f in files}

        n = len(files)
        self._stash_label.setText(f"Unsaved  —  {n} file{'s' if n != 1 else ''}")
        self._view_stash_btn.setVisible(n > 0)
        if not getattr(self, "_is_remote_head", False):
            self._clear_stash_btn.setVisible(n > 0)
            self._clear_stash_btn.setEnabled(n > 0)
            self._save_stash_btn.setVisible(n > 0)
            self._save_stash_btn.setEnabled(n > 0)
            self._refresh_save_btn_label()
        if files:
            self._stash_section.show()
        else:
            QTimer.singleShot(260, lambda: self._stash_section.hide() if not self._stash_data else None)

    def refresh_stash_section(self, stash_ref=None, stash_files=None, dirty=None,
                              working_files=None):
        """
        Redraw the unsaved-changes section.

        The keyword arguments let a caller hand over data it already has. The
        2-second poll is why they exist: this ran three git subprocesses on the GUI
        thread every tick while the panel was open — about 111 ms of frozen UI, twice
        a second, indefinitely — and the poll worker had already fetched every one of
        them a moment earlier on a background thread.

        They stay optional because the other caller runs right after a save completes,
        has no worker result to hand over, and legitimately needs a fresh read.
        `None` means "not supplied", which is why `dirty` is not simply defaulted to
        `False`: False is a real answer, and defaulting to it would skip a read the
        caller actually wanted.
        """
        from core.ops import (get_stash_ref_for_commit, get_stash_diff_files,
                              has_uncommitted_changes, get_working_dir_diff_files)
        repo_path = getattr(self, "_repo_path", "")
        if not repo_path or not self._current_sha:
            return

        if stash_ref is None:
            stash_ref = get_stash_ref_for_commit(repo_path, self._current_sha)

        if stash_ref:
            files = (stash_files if stash_files is not None
                     else get_stash_diff_files(repo_path, stash_ref))
        elif (dirty if dirty is not None else has_uncommitted_changes(repo_path)):
            files = (working_files if working_files is not None
                     else get_working_dir_diff_files(repo_path))
        else:
            files = []

        old_cards: dict[str, _FileCard] = getattr(self, "_stash_cards_by_path", {})
        new_paths = {f["path"] for f in files}

        for path, card in list(old_cards.items()):
            if path not in new_paths:
                _fade_out_and_remove(card, self._stash_files_layout)
                del old_cards[path]

        for info in files:
            path = info["path"]
            if path not in old_cards:
                card = _FileCard(info, selectable=True)
                card.include_changed.connect(self._on_include_changed)
                if info["path"] in self._excluded_files:
                    card._check.setChecked(False)
                card.file_clicked.connect(self._on_stash_card_clicked)
                self._stash_files_layout.addWidget(card)
                _fade_in(card)
                old_cards[path] = card

        self._stash_cards_by_path = old_cards
        self._stash_data = files
        self._excluded_files &= {f["path"] for f in files}

        n = len(files)
        if files:
            self._stash_label.setText(f"Unsaved  —  {n} file{'s' if n != 1 else ''}")
            self._view_stash_btn.setVisible(True)
            self._clear_stash_btn.setVisible(True)
            self._clear_stash_btn.setEnabled(True)
            self._save_stash_btn.setVisible(True)
            self._save_stash_btn.setEnabled(True)
            self._stash_section.show()
        else:
            self._view_stash_btn.setVisible(False)
            self._clear_stash_btn.setVisible(False)
            self._save_stash_btn.setVisible(False)
            QTimer.singleShot(260, lambda: self._stash_section.hide() if not self._stash_data else None)

    def _open_stash_view(self):
        files = getattr(self, "_stash_data", [])
        if not files:
            return
        popup = AllChangesPopup(files, f"Unsaved at {self._current_sha[:7]}", self.parent())
        popup.show()

    def hide_panel(self):
        if self._visible:
            self.deselect_files()
            self._place(visible=False, animate=True)

    def reposition(self):
        self._place(visible=self._visible, animate=False)

    def mousePressEvent(self, event):
        self._swipe_start: QPoint = event.pos()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if hasattr(self, "_swipe_start"):
            if event.pos().x() - self._swipe_start.x() > SWIPE_THRESHOLD:
                self.hide_panel()
        super().mouseReleaseEvent(event)

    def _place(self, visible: bool, animate: bool):
        prev = self._visible
        self._visible = visible
        if visible != prev:
            self.panel_toggled.emit(visible)
        p = self.parent()
        if p is None:
            return

        h = p.height()
        x_shown  = p.width() - PANEL_W
        x_hidden = p.width()

        target = QRect(x_shown if visible else x_hidden, 0, PANEL_W, h)

        if animate:
            self._anim.stop()
            self._anim.setStartValue(self.geometry())
            self._anim.setEndValue(target)
            self._anim.start()
        else:
            self.setGeometry(target)
