"""Pull Requests inbox — lives in the Collaboration tab."""
from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import qtawesome as qta

from PyQt5.QtCore import Qt, QSize, QTimer, pyqtSignal

from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QFrame, QSizePolicy, QPlainTextEdit,
)
from styles.theme import COLORS, scrollbar_style
from ui.panels.diff_renderer import _DiffLine, _MiniBar
from core.ops import github_api as gh
from core.ops import parse_github_owner_repo


# ── Helpers ───────────────────────────────────────────────────────────────────

_STATE_COLORS = {
    "open":   "#3ecf8e",
    "closed": COLORS["text_muted"],
    "merged": "#8b5cf6",
}

def _relative_date(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        delta = datetime.now(timezone.utc) - dt
        s = delta.total_seconds()
        if s < 3600:  return f"{int(s // 60)}m ago"
        if s < 86400: return f"{int(s // 3600)}h ago"
        return f"{int(s // 86400)}d ago"
    except Exception:
        return ""


def _pr_state(pr: dict) -> str:
    """Return 'open', 'merged', or 'closed'."""
    if pr.get("merged_at"):
        return "merged"
    return pr.get("state", "open")


def _latest_reviews(raw: list) -> list[dict]:
    """
    Collapse a PR's review history to the current verdict per reviewer.

    GitHub keeps every review ever submitted, but only each person's *latest* one
    counts — someone who requested changes and later approved is not still blocking.
    Reviews with no verdict (plain COMMENTED, or a dismissed one) don't replace an
    earlier verdict, which is also how github.com decides whether a PR is blocked.
    """
    verdicts = ("APPROVED", "CHANGES_REQUESTED")
    latest: dict[str, dict] = {}
    for rev in raw or []:
        if not isinstance(rev, dict):
            continue
        # A review by a since-deleted account has user: null — reading ["login"]
        # off that raised TypeError and wedged the whole row on "Loading…".
        login = (rev.get("user") or {}).get("login", "")
        state = rev.get("state", "")
        if not login or state not in verdicts:
            continue
        prev = latest.get(login)
        if prev is None or (rev.get("submitted_at") or "") >= (prev.get("submitted_at") or ""):
            latest[login] = {
                "login": login,
                "state": state,
                "body": rev.get("body") or "",
                "submitted_at": rev.get("submitted_at") or "",
            }
    return sorted(latest.values(), key=lambda r: r["submitted_at"])


def _pr_branch_shas(commits, head_ref: str, head_sha: str) -> set[str]:
    """Return SHAs that belong to this PR's branch (for canvas dimming)."""
    by_branch = {c.sha for c in commits if c.branch == head_ref}
    if by_branch:
        return by_branch
    sha_map = {c.sha: c for c in commits}
    result: set[str] = set()
    queue = [head_sha]
    while queue:
        sha = queue.pop()
        if sha in result or sha not in sha_map:
            continue
        result.add(sha)
        queue.extend(sha_map[sha].parents[:1])
    return result




# ── PR Row ────────────────────────────────────────────────────────────────────

def _pill_style(color: str, fill: bool = False) -> str:
    _disabled = f"""
        QPushButton:disabled {{
            background: transparent; border: 1px solid {COLORS['border']};
            color: {COLORS['text_muted']};
        }}
    """
    if fill:
        return f"""
            QPushButton {{
                background: {color}; border: none; border-radius: 12px;
                font-size: 12px; font-weight: 600;
                color: {COLORS['text_on_accent']}; padding: 0 14px;
            }}
            QPushButton:hover {{ opacity: 0.85; }}
        """ + _disabled
    return f"""
        QPushButton {{
            background: transparent; border: 1px solid {color}; border-radius: 12px;
            font-size: 12px; font-weight: 600;
            color: {color}; padding: 0 14px;
        }}
        QPushButton:hover {{ background: {color}; color: {COLORS['text_on_accent']}; }}
    """ + _disabled


_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _patch_lines(patch: str) -> list[tuple[str, str, int | None]]:
    """
    Turn a unified diff into (kind, text, line_number) tuples.

    GitHub hands back the raw patch per file; line numbers come from the @@ header
    so the rendered diff matches what the reviewer sees on github.com.
    """
    if not (patch or "").strip():
        return []                         # binary file, or GitHub omitted the patch
    out: list[tuple[str, str, int | None]] = []
    new_no = 0
    for raw in patch.split("\n"):
        # GitHub passes the file's own line endings through untouched, so a CRLF
        # file arrives with a trailing \r on every line — the default case on
        # Windows, which is most of this app's audience, not an edge case. Left in,
        # it reaches a QLabel and Qt draws it as a stray glyph.
        #
        # Not `splitlines()`: that also breaks on form feeds and U+2028, which would
        # split one diff line into two and throw the line numbering out.
        line = raw[:-1] if raw.endswith("\r") else raw

        m = _HUNK_RE.match(line)
        if m:
            new_no = int(m.group(1))
            out.append(("context", line, None))
            continue
        if line.startswith("+"):
            out.append(("added", line[1:], new_no))
            new_no += 1
        elif line.startswith("-"):
            out.append(("removed", line[1:], None))
        elif line.startswith("\\"):
            continue                      # "\ No newline at end of file"
        else:
            out.append(("context", line[1:] if line.startswith(" ") else line, new_no))
            new_no += 1
    return out


_STATUS_WORD = {
    "added": "new file",
    "removed": "deleted",
    "renamed": "renamed",
    "modified": "",
}

_MAX_DIFF_LINES = 80
_MAX_DIFF_FILES = 20


def _file_widget(f: dict) -> QWidget:
    """One changed file: name, +/− counts, and its diff."""
    w = QWidget()
    w.setStyleSheet("background: transparent; border: none;")
    lay = QVBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(2)

    head = QWidget()
    head.setStyleSheet("background: transparent; border: none;")
    hl = QHBoxLayout(head)
    hl.setContentsMargins(0, 2, 0, 2)
    hl.setSpacing(8)

    name = f.get("filename", "?")
    status = _STATUS_WORD.get(f.get("status", ""), "")
    name_lbl = QLabel(name + (f"  ({status})" if status else ""))
    name_lbl.setStyleSheet(
        "background: transparent; border: none; font-family: Consolas, monospace;"
        f" font-size: 12px; color: {COLORS['text_primary']};"
    )
    hl.addWidget(name_lbl)

    adds, dels = f.get("additions", 0), f.get("deletions", 0)
    hl.addWidget(_MiniBar(adds, dels))
    counts = QLabel(f"+{adds} −{dels}")
    counts.setStyleSheet(
        f"background: transparent; border: none; font-size: 11px; color: {COLORS['text_muted']};"
    )
    hl.addWidget(counts)
    hl.addStretch()
    lay.addWidget(head)

    lines = _patch_lines(f.get("patch", ""))
    if not lines:
        note = QLabel("   Binary file or too large to show.")
        note.setStyleSheet(
            f"background: transparent; border: none; font-size: 12px;"
            f" color: {COLORS['text_muted']}; font-style: italic;"
        )
        lay.addWidget(note)
        return w

    for kind, text, num in lines[:_MAX_DIFF_LINES]:
        lay.addWidget(_DiffLine(kind, text, num))
    if len(lines) > _MAX_DIFF_LINES:
        more = QLabel(f"  … {len(lines) - _MAX_DIFF_LINES} more lines")
        more.setStyleSheet(
            f"background: transparent; border: none; font-size: 12px;"
            f" color: {COLORS['text_muted']}; padding: 4px 12px;"
        )
        lay.addWidget(more)
    return w


_KIND_LABEL = {
    "review": "reviewed",
    "inline": "commented on a file",
    "comment": "",
}


def _comment_widget(entry: dict) -> QWidget:
    """One entry in a PR conversation — a review verdict or a comment."""
    w = QWidget()
    w.setStyleSheet("background: transparent; border: none;")
    lay = QVBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(2)

    state = entry.get("state", "")
    if state == "CHANGES_REQUESTED":
        accent, verdict = COLORS["danger"], " asked for changes"
    elif state == "APPROVED":
        accent, verdict = "#3ecf8e", " approved"
    else:
        accent, verdict = COLORS["text_muted"], ""
        if entry.get("kind") == "inline" and entry.get("file"):
            verdict = f" on {entry['file']}"
        elif _KIND_LABEL.get(entry.get("kind", "")):
            verdict = f" {_KIND_LABEL[entry['kind']]}"

    when = _relative_date(entry.get("at", ""))
    head = QLabel(f"@{entry.get('login', 'someone')}{verdict}" + (f"  ·  {when}" if when else ""))
    head.setStyleSheet(
        f"background: transparent; border: none; font-size: 12px;"
        f" font-weight: 600; color: {accent};"
    )
    lay.addWidget(head)

    body = (entry.get("body") or "").strip()
    if body:
        # Long review write-ups shouldn't push the whole inbox off-screen.
        if len(body) > 1200:
            body = body[:1200] + "\n\n… (open on GitHub to read the rest)"
        b = QLabel(body)
        b.setWordWrap(True)
        b.setTextInteractionFlags(Qt.TextSelectableByMouse)
        b.setStyleSheet(
            "background: transparent; border: none; font-size: 13px;"
            f" color: {COLORS['text_secondary']};"
        )
        lay.addWidget(b)
    return w


class _PRRow(QWidget):
    hovered          = pyqtSignal(set)   # SHAs to keep bright
    unhovered        = pyqtSignal()
    approve_clicked  = pyqtSignal(int)   # pr number
    merge_clicked    = pyqtSignal(dict)  # full PR dict
    close_clicked    = pyqtSignal(int)   # pr number
    toast_requested  = pyqtSignal(str, str)    # (message, kind)
    _detail_ready    = pyqtSignal(dict)  # thread → main
    _convo_ready     = pyqtSignal(list)  # thread → main: comment entries
    _files_ready     = pyqtSignal(list)  # thread → main: changed files
    _post_done       = pyqtSignal(bool, str)   # thread → main: ok, error

    def __init__(self, pr: dict, commits: list, token: str = "", owner: str = "", repo: str = "",
                 required_approvals: int = 0, parent=None):
        super().__init__(parent)
        self._pr      = pr
        self._commits = commits
        self._number  = pr.get("number", 0)
        self._token   = token
        self._owner   = owner
        self._repo    = repo
        self._required_approvals = required_approvals
        self._expanded = False
        self._detail_fetched = False
        self._detail_data: dict = {}
        self._convo_loaded = False
        self._files_loaded = False
        state         = _pr_state(pr)

        self.setObjectName("prRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self._set_bg(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 10, 16, 10)
        root.setSpacing(4)

        _lbl_base = "background: transparent; border: none;"

        # ── Row 1: title + #number · date ────────────────────────────────────
        top = QHBoxLayout()
        top.setSpacing(8)
        top.setContentsMargins(0, 0, 0, 0)

        title = QLabel(pr.get("title", "(untitled)"))
        title.setStyleSheet(
            f"{_lbl_base} font-size: 14px; font-weight: 600;"
            f" color: {COLORS['text_primary']};"
        )
        title.setWordWrap(True)
        title.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        top.addWidget(title)

        date_str = pr.get("updated_at") or pr.get("created_at", "")
        meta_lbl = QLabel(f"#{self._number}  ·  {_relative_date(date_str)}")
        meta_lbl.setStyleSheet(f"{_lbl_base} font-size: 12px; color: {COLORS['text_muted']};")
        top.addWidget(meta_lbl)
        root.addLayout(top)

        # ── Row 2: author + branch + conflict badge + action buttons ─────────
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        bottom.setContentsMargins(0, 0, 0, 0)

        author = (pr.get("user") or {}).get("login", "?")
        author_lbl = QLabel(f"@{author}")
        author_lbl.setStyleSheet(f"{_lbl_base} font-size: 12px; color: {COLORS['text_muted']};")
        bottom.addWidget(author_lbl)

        base_ref = (pr.get("base") or {}).get("ref", "main")
        head_ref = (pr.get("head") or {}).get("ref", "")
        branch_text = f"{head_ref} → {base_ref}"
        if len(branch_text) > 36:
            branch_text = branch_text[:35] + "…"
        branch_lbl = QLabel(branch_text)
        branch_lbl.setStyleSheet(
            f"{_lbl_base} font-size: 12px; color: {COLORS['accent']}; font-family: monospace;"
        )
        bottom.addWidget(branch_lbl)

        _loading_style = f"{_lbl_base} font-size: 12px; color: {COLORS['text_muted']}; font-style: italic;"

        self._conflict_badge = QLabel()
        self._conflict_badge.setStyleSheet(f"{_lbl_base} font-size: 12px;")
        bottom.addWidget(self._conflict_badge)

        self._meta_lbl = QLabel()
        self._meta_lbl.setStyleSheet(f"{_lbl_base} font-size: 12px;")
        bottom.addWidget(self._meta_lbl)

        if state == "open":
            self._conflict_badge.setText("Loading…")
            self._conflict_badge.setStyleSheet(_loading_style)
        else:
            self._meta_lbl.setText("Loading…")
            self._meta_lbl.setStyleSheet(_loading_style)

        self._approval_status_lbl = QLabel()
        self._approval_status_lbl.setStyleSheet(f"{_lbl_base} font-size: 12px; color: {COLORS['text_muted']};")
        bottom.addWidget(self._approval_status_lbl)

        bottom.addStretch()

        self._approve_btn = None
        self._changes_btn = None
        self._merge_btn = None
        self._close_btn = None
        if state == "open":
            self._approve_btn = QPushButton("Approve")
            self._approve_btn.setFixedHeight(24)
            self._approve_btn.setCursor(Qt.PointingHandCursor)
            self._approve_btn.setStyleSheet(_pill_style(COLORS['accent']))
            self._approve_btn.clicked.connect(lambda: self.approve_clicked.emit(self._number))
            bottom.addWidget(self._approve_btn)

            self._changes_btn = QPushButton("Request changes")
            self._changes_btn.setFixedHeight(24)
            self._changes_btn.setCursor(Qt.PointingHandCursor)
            self._changes_btn.setStyleSheet(_pill_style(COLORS['danger']))
            self._changes_btn.setToolTip(
                "Ask for changes before this can be merged. Open the row to say what needs changing."
            )
            self._changes_btn.clicked.connect(self._request_changes)
            bottom.addWidget(self._changes_btn)

            self._merge_btn = QPushButton("Merge")
            self._merge_btn.setFixedHeight(24)
            self._merge_btn.setCursor(Qt.PointingHandCursor)
            self._merge_btn.setStyleSheet(_pill_style("#3ecf8e", fill=True))
            self._merge_btn.clicked.connect(lambda: self.merge_clicked.emit(self._pr))
            bottom.addWidget(self._merge_btn)

            self._close_btn = QPushButton("Close")
            self._close_btn.setFixedHeight(24)
            self._close_btn.setCursor(Qt.PointingHandCursor)
            self._close_btn.setStyleSheet(_pill_style(COLORS['text_muted']))
            self._close_btn.clicked.connect(lambda: self.close_clicked.emit(self._number))
            bottom.addWidget(self._close_btn)

            if self._required_approvals > 0:
                self._merge_btn.hide()
            else:
                self._approve_btn.hide()

        root.addLayout(bottom)

        # ── Expandable detail section (hidden by default) ────────────────────
        self._detail_widget = QWidget()
        self._detail_widget.setStyleSheet(f"{_lbl_base}")
        self._detail_widget.hide()
        dl = QVBoxLayout(self._detail_widget)
        dl.setContentsMargins(0, 8, 0, 2)
        dl.setSpacing(6)

        sep = QWidget()
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background: {COLORS['border']}; border: none;")
        dl.addWidget(sep)

        self._desc_lbl = QLabel()
        self._desc_lbl.setWordWrap(True)
        self._desc_lbl.setStyleSheet(
            f"{_lbl_base} font-size: 13px; color: {COLORS['text_secondary']}; padding: 2px 0;"
        )
        dl.addWidget(self._desc_lbl)

        self._status_row = QHBoxLayout()
        self._status_row.setSpacing(12)
        self._status_row.setContentsMargins(0, 0, 0, 0)

        self._files_lbl = QLabel()
        self._files_lbl.setStyleSheet(f"{_lbl_base} font-size: 12px; color: {COLORS['text_muted']};")
        self._status_row.addWidget(self._files_lbl)

        self._reviewers_lbl = QLabel()
        self._reviewers_lbl.setStyleSheet(f"{_lbl_base} font-size: 12px; color: {COLORS['text_muted']};")
        self._status_row.addWidget(self._reviewers_lbl)
        self._status_row.addStretch()
        dl.addLayout(self._status_row)

        # ── Files changed ────────────────────────────────────────────────────
        self._files_hdr = QLabel("Files changed")
        self._files_hdr.setStyleSheet(
            f"{_lbl_base} font-size: 12px; font-weight: 600; color: {COLORS['text_muted']};"
        )
        self._files_hdr.hide()
        dl.addWidget(self._files_hdr)

        self._files_box = QWidget()
        self._files_box.setStyleSheet(_lbl_base)
        self._files_layout = QVBoxLayout(self._files_box)
        self._files_layout.setContentsMargins(0, 0, 0, 0)
        self._files_layout.setSpacing(4)
        dl.addWidget(self._files_box)

        # ── Conversation ─────────────────────────────────────────────────────
        # Reviews and comments used to be readable only on github.com, which meant
        # a beginner could see "changes requested" here with no way to find out what
        # the reviewer actually wanted changed.
        self._convo_lbl = QLabel("Conversation")
        self._convo_lbl.setStyleSheet(
            f"{_lbl_base} font-size: 12px; font-weight: 600; color: {COLORS['text_muted']};"
        )
        self._convo_lbl.hide()
        dl.addWidget(self._convo_lbl)

        self._convo_box = QWidget()
        self._convo_box.setStyleSheet(_lbl_base)
        self._convo_layout = QVBoxLayout(self._convo_box)
        self._convo_layout.setContentsMargins(0, 0, 0, 0)
        self._convo_layout.setSpacing(8)
        dl.addWidget(self._convo_box)

        self._comment_input = QPlainTextEdit()
        self._comment_input.setPlaceholderText("Write a reply…")
        self._comment_input.setFixedHeight(56)
        self._comment_input.setStyleSheet(f"""
            QPlainTextEdit {{
                background: {COLORS['bg_primary']};
                border: 1px solid {COLORS['border']};
                border-radius: 6px; padding: 6px 8px;
                font-size: 13px; color: {COLORS['text_primary']};
            }}
            QPlainTextEdit:focus {{ border: 1px solid {COLORS['accent']}; }}
        """)
        self._comment_input.hide()
        dl.addWidget(self._comment_input)

        self._comment_row = QHBoxLayout()
        self._comment_row.setContentsMargins(0, 0, 0, 0)
        self._comment_row.addStretch()
        self._send_btn = QPushButton("Send")
        self._send_btn.setFixedHeight(24)
        self._send_btn.setCursor(Qt.PointingHandCursor)
        self._send_btn.setStyleSheet(_pill_style(COLORS['accent'], fill=True))
        self._send_btn.clicked.connect(self._send_comment)
        self._send_btn.hide()
        self._comment_row.addWidget(self._send_btn)
        dl.addLayout(self._comment_row)

        root.addWidget(self._detail_widget)

        head_sha = (pr.get("head") or {}).get("sha", "")
        self._branch_shas = _pr_branch_shas(commits, head_ref, head_sha)

        self._detail_ready.connect(self._apply_detail)
        self._convo_ready.connect(self._render_convo)
        self._files_ready.connect(self._render_files)
        self._post_done.connect(self._on_post_done)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and not self._is_interactive(event.pos()):
            self._toggle_expand()
        super().mouseReleaseEvent(event)

    def _is_interactive(self, pos) -> bool:
        """
        True when the click landed on something the user meant to operate.

        A plain isinstance(child, QPushButton) check isn't enough once the row
        contains a text box: childAt() returns the *viewport*, not the editor, so
        clicking into the reply field would collapse the row out from under it.
        """
        w = self.childAt(pos)
        while w is not None and w is not self:
            if isinstance(w, (QPushButton, QPlainTextEdit, QScrollArea)):
                return True
            w = w.parentWidget()
        return False

    def _toggle_expand(self):
        self._expanded = not self._expanded
        self._detail_widget.setVisible(self._expanded)
        if not self._expanded:
            return
        if not self._desc_lbl.text():
            body = self._pr.get("body") or ""
            self._desc_lbl.setText(body if body else "No description.")
        self._load_files()
        self._load_convo()

    def _fetch_detail(self):
        try:
            base = f"/repos/{self._owner}/{self._repo}"
            ok, _err, data = gh.get(f"{base}/pulls/{self._number}", self._token, timeout=10)
            if not ok or not isinstance(data, dict):
                self._detail_ready.emit({})
                return
            state = _pr_state(self._pr)
            if state in ("merged", "open"):
                ok_rv, _e, raw = gh.get(
                    f"{base}/pulls/{self._number}/reviews", self._token, timeout=10)
                if ok_rv:
                    reviews = _latest_reviews(raw if isinstance(raw, list) else [])
                    data["_reviews"] = reviews
                    data["_approvers"] = [r["login"] for r in reviews if r["state"] == "APPROVED"]
                    data["_blockers"] = [r for r in reviews if r["state"] == "CHANGES_REQUESTED"]
            if state == "closed":
                ok_ev, _e, events = gh.get(
                    f"{base}/issues/{self._number}/events", self._token, timeout=10)
                if ok_ev and isinstance(events, list):
                    for e in reversed(events):
                        if isinstance(e, dict) and e.get("event") == "closed":
                            data["_closed_by"] = (e.get("actor") or {}).get("login", "")
                            break
            self._detail_ready.emit(data)
        except Exception:
            self._detail_ready.emit({})

    def set_required_approvals(self, count: int):
        """The branch-ruleset fetch can land after the rows are built and painted."""
        if count == self._required_approvals:
            return
        self._required_approvals = count
        if self._detail_data:
            self._apply_detail(self._detail_data)
        elif self._merge_btn and self._approve_btn:
            # Detail hasn't landed yet — mirror the initial visibility rule so the
            # row doesn't sit there offering Merge on a PR that now needs approvals.
            self._merge_btn.setVisible(count == 0)
            self._approve_btn.setVisible(count > 0)

    def _apply_detail(self, data: dict):
        self._detail_fetched = True
        self._detail_data = data
        _base = "background: transparent; border: none; font-size: 12px;"
        mergeable = data.get("mergeable")
        if mergeable is True:
            self._conflict_badge.setText("No conflicts")
            self._conflict_badge.setStyleSheet(f"{_base} color: #3ecf8e;")
        elif mergeable is False:
            self._conflict_badge.setText("Has conflicts")
            self._conflict_badge.setStyleSheet(f"{_base} color: #ef4444;")
        else:
            self._conflict_badge.setText("Checking…")
            self._conflict_badge.setStyleSheet(f"{_base} color: {COLORS['text_muted']};")

        body = data.get("body") or ""
        self._desc_lbl.setText(body if body else "No description.")

        changed = data.get("changed_files", 0)
        adds = data.get("additions", 0)
        dels = data.get("deletions", 0)
        self._files_lbl.setText(f"{changed} file{'s' if changed != 1 else ''}  +{adds} −{dels}")

        reviewers = data.get("requested_reviewers") or []
        if reviewers:
            names = ", ".join(r.get("login", "?") for r in reviewers[:3])
            self._reviewers_lbl.setText(f"Reviewers: {names}")

        approvers = data.get("_approvers", [])
        blockers  = data.get("_blockers", [])
        merged_by = (data.get("merged_by") or {}).get("login", "")
        closed_by = data.get("_closed_by", "")
        state = _pr_state(self._pr)

        if state == "open" and not data:
            # The detail fetch failed outright. Saying "Ready to merge" here would be
            # asserting something we never actually checked.
            self._approval_status_lbl.setText("Couldn't check status")
            self._approval_status_lbl.setStyleSheet(f"{_base} color: {COLORS['text_muted']};")
            self._approval_status_lbl.setToolTip("Refresh to try again.")
            if self._merge_btn:
                self._merge_btn.hide()
        elif state == "open":
            got = len(approvers)
            need = self._required_approvals
            if blockers:
                # Someone asked for changes.  This blocks the PR on github.com, so
                # it must not read as mergeable here — the old code dropped every
                # non-APPROVED review and showed "Ready to merge".
                who = ", @".join(b["login"] for b in blockers[:2])
                more = f" +{len(blockers) - 2}" if len(blockers) > 2 else ""
                self._approval_status_lbl.setText(f"Changes requested by @{who}{more}")
                self._approval_status_lbl.setStyleSheet(
                    f"{_base} color: {COLORS['danger']}; font-weight: 600;")
                self._approval_status_lbl.setToolTip(
                    "A reviewer asked for changes. Push an update to this branch, "
                    "then ask them to review it again."
                )
                if self._merge_btn:
                    self._merge_btn.hide()
                if self._approve_btn:
                    self._approve_btn.show()
            elif need > 0 and got < need:
                remaining = need - got
                s = "s" if remaining != 1 else ""
                self._approval_status_lbl.setText(f"{remaining} approval{s} required")
                self._approval_status_lbl.setStyleSheet(f"{_base} color: #f59e0b; font-weight: 600;")
                if self._merge_btn:
                    self._merge_btn.hide()
                if self._approve_btn:
                    self._approve_btn.show()
            elif mergeable is False:
                self._approval_status_lbl.setText("Needs a conflict fixed")
                self._approval_status_lbl.setStyleSheet(f"{_base} color: #f59e0b; font-weight: 600;")
                self._approval_status_lbl.setToolTip(
                    "This branch and the target branch changed the same lines, "
                    "so it can't be combined automatically yet."
                )
                if self._approve_btn:
                    self._approve_btn.hide()
                if self._merge_btn:
                    self._merge_btn.show()
            else:
                self._approval_status_lbl.setText("Ready to merge")
                self._approval_status_lbl.setStyleSheet(f"{_base} color: #22d3ee; font-weight: 600;")
                self._approval_status_lbl.setToolTip("")
                if self._approve_btn:
                    self._approve_btn.hide()
                if self._merge_btn:
                    self._merge_btn.show()

            # A PR with conflicts can't be merged from here — leaving the button
            # live just produced a failed API call and a confusing toast.
            if self._merge_btn and mergeable is False:
                self._merge_btn.setEnabled(False)
                self._merge_btn.setCursor(Qt.ArrowCursor)
                self._merge_btn.setToolTip(
                    "This branch and the target branch changed the same lines. "
                    "Open it below to sort out the conflict first."
                )
            elif self._merge_btn:
                self._merge_btn.setEnabled(True)
                self._merge_btn.setCursor(Qt.PointingHandCursor)
                self._merge_btn.setToolTip("")

        # The user can expand a row before its detail fetch lands, in which case the
        # conversation was built without any review verdicts. Rebuild it now.
        if self._expanded and self._convo_loaded and data.get("_reviews"):
            self._load_convo(force=True)

        if approvers:
            self._meta_lbl.setText(f"Approved by @{', @'.join(approvers[:2])}")
            self._meta_lbl.setStyleSheet(f"{_base} color: #3ecf8e;")
            if merged_by:
                self._reviewers_lbl.setText(f"Approved by @{', @'.join(approvers)}  ·  Merged by @{merged_by}")
        elif merged_by:
            self._meta_lbl.setText(f"Merged by @{merged_by}")
            self._meta_lbl.setStyleSheet(f"{_base} color: #8b5cf6;")
        elif closed_by:
            self._meta_lbl.setText(f"Closed by @{closed_by}")
            self._meta_lbl.setStyleSheet(f"{_base} color: {COLORS['text_muted']};")

    # ── Files changed ─────────────────────────────────────────────────────────

    def _load_files(self):
        if self._files_loaded or not (self._token and self._owner and self._repo):
            return
        self._files_loaded = True
        self._files_hdr.show()
        self._set_files_placeholder("Loading changes…")
        threading.Thread(target=self._fetch_files, daemon=True).start()

    def _fetch_files(self):
        ok, err, files = gh.get(
            f"/repos/{self._owner}/{self._repo}/pulls/{self._number}/files",
            self._token, params={"per_page": _MAX_DIFF_FILES}, timeout=15,
        )
        if not ok or not isinstance(files, list):
            self._files_ready.emit([{"_error": err or "Couldn't load the changes."}])
            return
        self._files_ready.emit(files)

    def _clear_files(self):
        while self._files_layout.count():
            item = self._files_layout.takeAt(0)
            w = item.widget()
            if w:
                w.hide()
                w.setParent(None)
                w.deleteLater()


    def _set_files_placeholder(self, text: str):
        self._clear_files()
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setStyleSheet(
            "background: transparent; border: none; font-size: 13px;"
            f" color: {COLORS['text_muted']}; font-style: italic;"
        )
        self._files_layout.addWidget(lbl)

    def _render_files(self, files: list):
        if files and isinstance(files[0], dict) and files[0].get("_error"):
            self._set_files_placeholder(files[0]["_error"])
            return
        if not files:
            self._set_files_placeholder("No file changes in this request.")
            return

        self._clear_files()
        for f in files[:_MAX_DIFF_FILES]:
            if isinstance(f, dict):
                self._files_layout.addWidget(_file_widget(f))
        total = self._detail_data.get("changed_files", len(files))
        if total > _MAX_DIFF_FILES:
            more = QLabel(f"  … and {total - _MAX_DIFF_FILES} more files")
            more.setStyleSheet(
                f"background: transparent; border: none; font-size: 12px;"
                f" color: {COLORS['text_muted']}; padding: 4px 0;"
            )
            self._files_layout.addWidget(more)

    # ── Conversation ──────────────────────────────────────────────────────────

    def _load_convo(self, force: bool = False):
        if not (self._token and self._owner and self._repo):
            return
        if self._convo_loaded and not force:
            return
        self._convo_loaded = True
        self._convo_lbl.setText("Conversation")
        self._convo_lbl.show()
        self._set_convo_placeholder("Loading conversation…")
        threading.Thread(target=self._fetch_convo, daemon=True).start()

    def _fetch_convo(self):
        """Collect reviews, issue comments and inline code comments into one thread."""
        base = f"/repos/{self._owner}/{self._repo}"
        entries: list = []

        for r in (self._detail_data.get("_reviews") or []):
            if r.get("body") or r.get("state") == "CHANGES_REQUESTED":
                entries.append({
                    "login": r["login"],
                    "body": r.get("body") or "",
                    "at": r.get("submitted_at", ""),
                    "kind": "review",
                    "state": r.get("state", ""),
                })

        ok, _e, issue_comments = gh.get(
            f"{base}/issues/{self._number}/comments", self._token, timeout=10)
        if ok and isinstance(issue_comments, list):
            for c in issue_comments:
                if not isinstance(c, dict):
                    continue
                entries.append({
                    "login": (c.get("user") or {}).get("login", "someone"),
                    "body": c.get("body") or "",
                    "at": c.get("created_at", ""),
                    "kind": "comment",
                    "state": "",
                })

        ok2, _e2, inline = gh.get(
            f"{base}/pulls/{self._number}/comments", self._token, timeout=10)
        if ok2 and isinstance(inline, list):
            for c in inline:
                if not isinstance(c, dict):
                    continue
                entries.append({
                    "login": (c.get("user") or {}).get("login", "someone"),
                    "body": c.get("body") or "",
                    "at": c.get("created_at", ""),
                    "kind": "inline",
                    "state": "",
                    "file": c.get("path") or "",
                })

        entries.sort(key=lambda e: e.get("at") or "")
        self._convo_ready.emit(entries)

    def _clear_convo(self):
        while self._convo_layout.count():
            item = self._convo_layout.takeAt(0)
            w = item.widget()
            if w:
                w.hide()
                w.setParent(None)
                w.deleteLater()


    def _set_convo_placeholder(self, text: str):
        self._clear_convo()
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setStyleSheet(
            "background: transparent; border: none; font-size: 13px;"
            f" color: {COLORS['text_muted']}; font-style: italic;"
        )
        self._convo_layout.addWidget(lbl)

    def _render_convo(self, entries: list):
        self._clear_convo()
        self._comment_input.show()
        self._send_btn.show()

        if not entries:
            self._set_convo_placeholder("No comments yet — be the first to say something.")
            return

        for e in entries:
            self._convo_layout.addWidget(_comment_widget(e))

    def _send_comment(self):
        text = self._comment_input.toPlainText().strip()
        if not text:
            self.toast_requested.emit("Write something first.", "error")
            return
        self._send_btn.setEnabled(False)
        self._send_btn.setText("Sending…")
        threading.Thread(
            target=self._post_comment, args=(text,), daemon=True).start()

    def _post_comment(self, text: str):
        ok, err, _ = gh.post(
            f"/repos/{self._owner}/{self._repo}/issues/{self._number}/comments",
            self._token, json={"body": text},
        )
        self._post_done.emit(ok, err)

    def _request_changes(self):
        if not self._expanded:
            self._toggle_expand()
        text = self._comment_input.toPlainText().strip()
        if not text:
            self._comment_input.setFocus()
            self.toast_requested.emit(
                "Say what needs changing in the box below, then press Request changes.",
                "error",
            )
            return
        self._changes_btn.setEnabled(False)
        self._changes_btn.setText("Sending…")
        threading.Thread(
            target=self._post_review, args=(text,), daemon=True).start()

    def _post_review(self, text: str):
        ok, err, _ = gh.post(
            f"/repos/{self._owner}/{self._repo}/pulls/{self._number}/reviews",
            self._token, json={"event": "REQUEST_CHANGES", "body": text},
        )
        self._post_done.emit(ok, err)

    def _on_post_done(self, ok: bool, err: str):
        self._send_btn.setEnabled(True)
        self._send_btn.setText("Send")
        if self._changes_btn:
            self._changes_btn.setEnabled(True)
            self._changes_btn.setText("Request changes")
        if not ok:
            self.toast_requested.emit(err or "Couldn't send that — try again.", "error")
            return
        self._comment_input.clear()
        self.toast_requested.emit("Sent.", "success")
        # Re-read both the review verdicts and the thread so the row reflects it.
        self._detail_fetched = False
        threading.Thread(target=self._fetch_detail, daemon=True).start()
        self._load_convo(force=True)

    def fetch_detail(self):
        if self._token and self._owner and self._repo and not self._detail_fetched:
            threading.Thread(target=self._fetch_detail, daemon=True).start()

    def _set_bg(self, hovered: bool):
        bg = COLORS["bg_hover"] if hovered else COLORS["bg_card"]
        self.setStyleSheet(
            f"#prRow {{ background: {bg}; border: 1px solid {COLORS['border']}; border-radius: 8px; }}"
        )

    def enterEvent(self, _):
        self._set_bg(True)
        self.hovered.emit(self._branch_shas)

    def leaveEvent(self, _):
        self._set_bg(False)
        self.unhovered.emit()


# ── Scroll area ───────────────────────────────────────────────────────────────

class _VScrollArea(QScrollArea):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        w = self.widget()
        if w:
            w.setMaximumWidth(self.viewport().width())

    def scrollContentsBy(self, dx: int, dy: int):
        super().scrollContentsBy(0, dy)

    def wheelEvent(self, event):
        if abs(event.angleDelta().x()) > abs(event.angleDelta().y()):
            event.ignore()
        else:
            super().wheelEvent(event)


# ── PR Inbox ──────────────────────────────────────────────────────────────────

class PullRequestsPanel(QWidget):
    """Full-page PR inbox shown in the Collaboration tab."""

    pr_hovered       = pyqtSignal(set)    # canvas: keep these SHAs bright
    pr_cleared       = pyqtSignal()       # canvas: clear highlight
    merge_requested  = pyqtSignal(dict)   # → commit_view: handle merge + conflict check
    toast_requested  = pyqtSignal(str, str)  # → commit_view: (message, kind)
    graph_reload_requested = pyqtSignal()  # → commit_view: refresh graph after PR action
    help_requested   = pyqtSignal()
    _prs_ready       = pyqtSignal(list)   # thread → main
    _fetch_error     = pyqtSignal()       # thread → main
    _action_done     = pyqtSignal(bool, str)   # thread → main: ok, message

    def __init__(self, parent=None):
        super().__init__(parent)
        self._commits:  list = []
        self._token:    str  = ""
        self._owner:     str   = ""
        self._repo:      str   = ""
        self._filter:    str   = "open"
        self._all_prs:   list  = []
        self._required_approvals: int = 0
        self._detail_pool = ThreadPoolExecutor(max_workers=3)

        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(f"background: {COLORS['bg_primary']};")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Filter tabs: Open / Closed / Merged + refresh icon ─────────────────
        filter_bar = QWidget()
        filter_bar.setAttribute(Qt.WA_StyledBackground, True)
        filter_bar.setFixedHeight(40)
        filter_bar.setStyleSheet(f"""
            background: {COLORS['bg_primary']};
            border-bottom: 1px solid {COLORS['border']};
        """)
        fl = QHBoxLayout(filter_bar)
        fl.setContentsMargins(20, 0, 20, 0)
        fl.setSpacing(4)
        self._filter_btns: dict[str, QPushButton] = {}
        for key, label in [("open", "Open"), ("closed", "Closed"), ("merged", "Merged")]:
            btn = QPushButton(f"  {label}")
            btn.setFixedHeight(28)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setCheckable(True)
            btn.setChecked(key == "open")
            dot_color = _STATE_COLORS.get(key, COLORS['text_muted'])
            btn.setIcon(qta.icon("fa5s.circle", color=dot_color, scale_factor=0.4))
            btn.setIconSize(QSize(8, 8))
            btn.setStyleSheet(self._filter_style(key == "open"))
            btn.clicked.connect(lambda _, k=key: self._set_filter(k))
            fl.addWidget(btn)
            self._filter_btns[key] = btn
        fl.addStretch()

        self._refresh_btn = QPushButton()
        self._refresh_btn.setFixedSize(28, 28)
        self._refresh_btn.setCursor(Qt.PointingHandCursor)
        self._refresh_btn.setIcon(qta.icon("ph.arrow-clockwise", color=COLORS['text_muted']))
        self._refresh_btn.setIconSize(QSize(14, 14))
        self._refresh_btn.setToolTip("Refresh")
        self._refresh_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none; border-radius: 6px;
            }}
            QPushButton:hover {{
                background: {COLORS['bg_hover']};
            }}
        """)
        self._refresh_btn.clicked.connect(self._do_refresh)
        fl.addWidget(self._refresh_btn)

        help_btn = QPushButton()
        help_btn.setIcon(qta.icon("mdi.help-circle-outline", color=COLORS["text_muted"]))
        help_btn.setIconSize(QSize(14, 14))
        help_btn.setFixedSize(28, 28)
        help_btn.setCursor(Qt.PointingHandCursor)
        help_btn.setToolTip("Guide")
        help_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none; border-radius: 6px;
            }}
            QPushButton:hover {{
                background: {COLORS['bg_hover']};
            }}
        """)
        help_btn.clicked.connect(self.help_requested)
        fl.addWidget(help_btn)

        root.addWidget(filter_bar)

        # ── Approval requirement banner ───────────────────────────────────────
        self._approval_row = QWidget()
        self._approval_row.setStyleSheet(f"background: transparent; border-bottom: 1px solid {COLORS['border']};")
        self._approval_row.setFixedHeight(28)
        ahl = QHBoxLayout(self._approval_row)
        ahl.setContentsMargins(20, 0, 20, 0)
        ahl.setSpacing(6)
        self._approval_icon = QLabel()
        self._approval_icon.setStyleSheet("background: transparent; border: none;")
        ahl.addWidget(self._approval_icon)
        self._approval_lbl = QLabel()
        self._approval_lbl.setStyleSheet(f"background: transparent; border: none; font-size: 12px; color: {COLORS['text_muted']};")
        ahl.addWidget(self._approval_lbl, 1)
        self._approval_row.hide()
        root.addWidget(self._approval_row)

        # ── Status label ──────────────────────────────────────────────────────
        self._status_lbl = QLabel("Loading…")
        self._status_lbl.setAlignment(Qt.AlignCenter)
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._status_lbl.setStyleSheet(
            f"background: transparent; font-size: 14px; color: {COLORS['text_muted']};"
        )
        root.addWidget(self._status_lbl)

        # ── Scroll list ───────────────────────────────────────────────────────
        scroll = _VScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }\n" + scrollbar_style())
        self._list_container = QWidget()
        self._list_container.setStyleSheet("background: transparent;")
        self._list_layout = QVBoxLayout(self._list_container)
        self._list_layout.setContentsMargins(20, 16, 20, 16)
        self._list_layout.setSpacing(8)
        self._list_layout.addStretch()
        scroll.setWidget(self._list_container)
        scroll.viewport().setStyleSheet("background: transparent;")
        self._scroll = scroll
        self._scroll.hide()
        root.addWidget(self._scroll)

        self._prs_ready.connect(self._on_prs_loaded)
        self._fetch_error.connect(lambda: self._show_status("Could not load pull requests."))
        self._action_done.connect(self._on_action_done)

    # ── Public ────────────────────────────────────────────────────────────────

    def set_approval_count(self, count: int):
        self._required_approvals = count
        if count > 0:
            s = "s" if count != 1 else ""
            color = COLORS.get("warning", "#f59e0b")
            self._approval_icon.setPixmap(
                qta.icon("ph.git-pull-request", color=color).pixmap(11, 11))
            self._approval_lbl.setText(f"Each PR requires {count} approval{s} to merge")
            self._approval_lbl.setStyleSheet(
                f"background: transparent; font-size: 12px; font-weight: 600; color: {color};")
        else:
            color = COLORS["text_muted"]
            self._approval_icon.setPixmap(
                qta.icon("ph.git-pull-request", color=color).pixmap(11, 11))
            self._approval_lbl.setText("No approval required to merge")
            self._approval_lbl.setStyleSheet(
                f"background: transparent; font-size: 12px; color: {color};")
        self._approval_row.show()

        # Rows may already be on screen holding the old count — push it into them
        # rather than leaving them showing a stale "N approvals required".
        for row in self._rows():
            row.set_required_approvals(count)

    def _rows(self) -> list:
        out = []
        for i in range(self._list_layout.count()):
            w = self._list_layout.itemAt(i).widget()
            if isinstance(w, _PRRow):
                out.append(w)
        return out

    def load(self, tracker, user: dict, token: str, commits: list):
        """Load the PR inbox for a repo."""
        self._commits = commits
        self._token   = token
        self._all_prs   = []

        url = tracker.remote_url() if tracker else ""
        parsed = parse_github_owner_repo(url)
        if parsed:
            self._owner, self._repo = parsed

        self._clear_rows()
        self._scroll.hide()
        self._show_status("Loading…")

        if self._owner and self._repo and token:
            threading.Thread(target=self._fetch_prs, daemon=True).start()
        else:
            self._show_status("No GitHub remote found.")

    def update_commits(self, commits: list):
        """Refresh commits for hover highlighting without re-fetching PRs."""
        self._commits = commits

    # ── Internal ──────────────────────────────────────────────────────────────

    def _do_refresh(self):
        self._clear_rows()
        self._scroll.hide()
        self._show_status("Loading…")
        if self._owner and self._repo and self._token:
            threading.Thread(target=self._fetch_prs, daemon=True).start()

    def _show_status(self, msg: str):
        self._status_lbl.setText(msg)
        self._status_lbl.show()

    def _filter_style(self, active: bool) -> str:
        if active:
            return f"""
                QPushButton {{
                    background: {COLORS['accent_dim']}; border: 1px solid {COLORS['accent']};
                    border-radius: 5px; font-size: 12px; font-weight: 600;
                    color: {COLORS['accent']}; padding: 0 12px;
                }}
            """
        return f"""
            QPushButton {{
                background: transparent; border: none;
                border-radius: 5px; font-size: 12px;
                color: {COLORS['text_muted']}; padding: 0 12px;
            }}
            QPushButton:hover {{ color: {COLORS['text_primary']}; }}
        """

    def _set_filter(self, key: str):
        self._filter = key
        for k, btn in self._filter_btns.items():
            btn.setChecked(k == key)
            btn.setStyleSheet(self._filter_style(k == key))
        self._render_prs()

    def _fetch_prs(self):
        ok, _err, prs = gh.get(
            f"/repos/{self._owner}/{self._repo}/pulls", self._token,
            params={"state": "all", "per_page": 50},
        )
        if ok and isinstance(prs, list):
            self._prs_ready.emit(prs)
        else:
            self._fetch_error.emit()

    def _on_prs_loaded(self, prs: list):
        self._all_prs = prs
        self._update_filter_counts()
        self._render_prs()

    def _update_filter_counts(self):
        counts = {"open": 0, "closed": 0, "merged": 0}
        for pr in self._all_prs:
            counts[_pr_state(pr)] = counts.get(_pr_state(pr), 0) + 1
        labels = {"open": "Open", "closed": "Closed", "merged": "Merged"}
        for key, btn in self._filter_btns.items():
            btn.setText(f"  {labels[key]}  {counts.get(key, 0)}")

    def _render_prs(self):
        self._clear_rows()
        filtered = [pr for pr in self._all_prs if _pr_state(pr) == self._filter]

        if not filtered:
            labels = {"open": "open", "closed": "closed", "merged": "merged"}
            self._show_status(f"No {labels.get(self._filter, '')} pull requests.")
            self._scroll.hide()
            return

        self._status_lbl.hide()
        self._scroll.show()
        rows: list[_PRRow] = []
        for pr in filtered:
            row = _PRRow(pr, self._commits, self._token, self._owner, self._repo,
                         self._required_approvals)
            row.hovered.connect(self.pr_hovered)
            row.unhovered.connect(self.pr_cleared)
            row.approve_clicked.connect(self._on_approve)
            row.merge_clicked.connect(self.merge_requested)   # commit_view handles this
            row.close_clicked.connect(self._on_close)
            row.toast_requested.connect(self.toast_requested)
            self._list_layout.insertWidget(self._list_layout.count() - 1, row)
            rows.append(row)
        for row in rows:
            self._detail_pool.submit(row._fetch_detail)

    def _clear_rows(self):
        while self._list_layout.count() > 1:
            item = self._list_layout.takeAt(0)
            w = item.widget()
            if w:
                w.hide()
                w.setParent(None)
                w.deleteLater()


    # ── GitHub actions ────────────────────────────────────────────────────────

    def _on_approve(self, pr_number: int):
        threading.Thread(target=self._submit_approve, args=(pr_number,), daemon=True).start()

    def _submit_approve(self, pr_number: int):
        ok, err, _ = gh.post(
            f"/repos/{self._owner}/{self._repo}/pulls/{pr_number}/reviews",
            self._token, json={"event": "APPROVE"},
        )
        self._action_done.emit(ok, "Approved." if ok else (err or "Couldn't approve this request."))

    def _on_close(self, pr_number: int):
        threading.Thread(target=self._submit_close, args=(pr_number,), daemon=True).start()

    def _submit_close(self, pr_number: int):
        ok, err, _ = gh.patch(
            f"/repos/{self._owner}/{self._repo}/pulls/{pr_number}",
            self._token, json={"state": "closed"},
        )
        self._action_done.emit(ok, "Request closed." if ok else (err or "Couldn't close this request."))

    def merge_via_api(self, pr: dict):
        """Called by commit_view after conflict check passes (no conflicts)."""
        pr_number = pr.get("number", 0)
        threading.Thread(target=self._submit_merge, args=(pr_number,), daemon=True).start()

    def _submit_merge(self, pr_number: int):
        ok, err, _ = gh.put(
            f"/repos/{self._owner}/{self._repo}/pulls/{pr_number}/merge",
            self._token, json={"merge_method": "merge"}, ok_codes=(200, 201),
        )
        self._action_done.emit(ok, "Merged." if ok else (err or "Couldn't merge this request."))

    def _on_action_done(self, ok: bool, msg: str):
        self.toast_requested.emit(msg, "success" if ok else "error")
        if ok:
            self._do_refresh()
            self.graph_reload_requested.emit()

