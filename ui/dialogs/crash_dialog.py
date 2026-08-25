"""Dialog shown when an unexpected error escapes to the top level."""
from __future__ import annotations

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QWidget, QPlainTextEdit,
)

from styles.theme import COLORS, card_shadow, scrollbar_style


class CrashDialog(QDialog):
    """
    Non-blocking "something went wrong" report.

    Deliberately not a QMessageBox: the details need to stay on screen while the
    user copies them, and QMessageBox closes on any button press.
    """

    def __init__(self, parent=None, summary: str = "", details: str = "",
                 log_path: str = ""):
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedWidth(560)
        self._details = details
        self._setup_ui(summary, details, log_path)

    def _setup_ui(self, summary: str, details: str, log_path: str):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        card = QWidget()
        card.setStyleSheet(f"background: {COLORS['bg_card']}; border-radius: 12px;")
        card_shadow(card)
        vl = QVBoxLayout(card)
        vl.setContentsMargins(24, 24, 24, 24)
        vl.setSpacing(12)

        title = QLabel("Something went wrong")
        title.setStyleSheet(
            f"font-size: 16px; font-weight: 700; color: {COLORS['text_primary']};"
            f" background: transparent;"
        )
        vl.addWidget(title)

        body = QLabel(
            "Git Dummy hit a problem it wasn't expecting. Your repository and your "
            "files were not changed by this — you can keep working.\n\n"
            "If it keeps happening, copy the details below and send them along with "
            "what you were doing at the time."
        )
        body.setWordWrap(True)
        body.setStyleSheet(
            f"font-size: 14px; color: {COLORS['text_muted']}; background: transparent;"
        )
        vl.addWidget(body)

        if summary:
            head = QLabel(summary)
            head.setWordWrap(True)
            head.setStyleSheet(f"""
                background: {COLORS['danger_dim']};
                border: 1px solid {COLORS['danger_border']};
                border-radius: 8px; padding: 8px 10px;
                font-size: 13px; color: {COLORS['danger']};
            """)
            vl.addWidget(head)

        self._detail_box = QPlainTextEdit(details)
        self._detail_box.setReadOnly(True)
        self._detail_box.setFixedHeight(180)
        self._detail_box.setLineWrapMode(QPlainTextEdit.NoWrap)
        self._detail_box.setStyleSheet(f"""
            QPlainTextEdit {{
                background: {COLORS['bg_secondary']};
                border: 1px solid {COLORS['border']};
                border-radius: 8px; padding: 8px;
                color: {COLORS['text_secondary']};
                font-family: Consolas, monospace; font-size: 12px;
            }}
        """ + scrollbar_style())
        vl.addWidget(self._detail_box)

        if log_path:
            path_lbl = QLabel(f"Saved to {log_path}")
            path_lbl.setWordWrap(True)
            path_lbl.setStyleSheet(
                f"font-size: 12px; color: {COLORS['text_muted']}; background: transparent;"
            )
            vl.addWidget(path_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()

        self._copy_btn = QPushButton("Copy details")
        self._copy_btn.setFixedHeight(38)
        self._copy_btn.setMinimumWidth(110)
        self._copy_btn.setCursor(Qt.PointingHandCursor)
        self._copy_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: 1px solid {COLORS['border']};
                border-radius: 8px; color: {COLORS['text_secondary']};
                font-size: 14px; font-weight: 600; padding: 0 16px;
            }}
            QPushButton:hover {{ border-color: {COLORS['text_secondary']}; }}
        """)
        self._copy_btn.clicked.connect(self._copy)
        btn_row.addWidget(self._copy_btn)

        close_btn = QPushButton("Close")
        close_btn.setFixedHeight(38)
        close_btn.setMinimumWidth(90)
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: {COLORS['accent']}; border: none;
                border-radius: 8px; color: {COLORS['text_on_accent']};
                font-size: 14px; font-weight: 700; padding: 0 16px;
            }}
            QPushButton:hover {{ background: {COLORS['accent_hover']}; }}
        """)
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)

        vl.addLayout(btn_row)
        root.addWidget(card)

    def _copy(self):
        clip = QApplication.clipboard()
        if clip is not None:
            clip.setText(self._details)
        self._copy_btn.setText("Copied")
