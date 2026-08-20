"""Banner shown when the graph is only displaying part of the history."""
from __future__ import annotations

import qtawesome as qta

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QLabel, QPushButton

from styles.theme import COLORS


class _TruncationBanner(QWidget):
    """
    Says out loud that the graph is capped.

    Without it the drawing just stops at the limit with nothing to explain why,
    which reads as "my history is gone" rather than "there's more below".
    """
    show_more_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            background: {COLORS['bg_secondary']};
            border-bottom: 1px solid {COLORS['border']};
        """)
        self.setFixedHeight(44)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(20, 0, 20, 0)
        layout.setSpacing(10)

        icon = QLabel()
        icon.setPixmap(qta.icon("fa5s.history", color=COLORS["text_muted"]).pixmap(14, 14))
        icon.setStyleSheet("background: transparent;")
        layout.addWidget(icon)

        self._msg = QLabel()
        self._msg.setStyleSheet(
            f"background: transparent; font-size: 12px; color: {COLORS['text_secondary']};"
        )
        layout.addWidget(self._msg)
        layout.addStretch()

        self._btn = QPushButton("Show more")
        self._btn.setCursor(Qt.PointingHandCursor)
        self._btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: 1px solid {COLORS['border']};
                border-radius: 6px; color: {COLORS['text_secondary']};
                font-size: 12px; font-weight: 600; padding: 5px 14px;
            }}
            QPushButton:hover {{
                border-color: {COLORS['accent']}; color: {COLORS['accent']};
            }}
            QPushButton:disabled {{ color: {COLORS['text_muted']}; border-color: {COLORS['border']}; }}
        """)
        self._btn.clicked.connect(self.show_more_requested)
        layout.addWidget(self._btn)

    def update_counts(self, shown: int, total: int) -> bool:
        """
        Show the banner when history is being held back; hide it otherwise.
        Returns whether it ended up visible.
        """
        if total <= shown or shown <= 0:
            self.hide()
            return False

        remaining = total - shown
        self._msg.setText(
            f"Showing the {shown:,} most recent changes — {remaining:,} older "
            f"{'change is' if remaining == 1 else 'changes are'} hidden."
        )
        self._btn.setEnabled(True)
        self._btn.setText("Show more")
        self.show()
        return True

    def set_loading(self):
        """Feedback for the click — the reload runs on a background thread."""
        self._btn.setEnabled(False)
        self._btn.setText("Loading…")
