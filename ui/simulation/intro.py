"""
The opening card.

Before the tour points at anything it says what the app is for, so a beginner
arrives with some idea of what they are looking at. A miniature commit graph
draws itself alongside — the same picture the app is built around.

Bookends finale.py: same curtain, same click-to-skip, opposite direction.
"""
from __future__ import annotations

import math

from PyQt5.QtCore import (
    Qt, QRect, QRectF, QPointF, pyqtSignal, pyqtProperty,
    QPropertyAnimation, QEasingCurve, QParallelAnimationGroup,
    QSequentialAnimationGroup,
)
from PyQt5.QtGui import QPainter, QColor, QPen, QPainterPath, QFont, QFontMetrics
from PyQt5.QtWidgets import QWidget, QPushButton, QGraphicsOpacityEffect

from styles.theme import COLORS, DISPLAY_FONT, FONT_FAMILY
from .finale import DEEP_SCRIM, OUT_MS
from .spotlight import SCRIM_SHUT

TITLE = "This is Git Dummy"
BODY = ("It keeps a copy of your work every time you save it — so you can go "
        "back to any version, try things out safely, and share the result "
        "with your team.")
NOTE = ("No commands to learn. What follows is a practice run; your own files "
        "cannot be touched.")
CTA = "Show me around"
SKIP = "Skip for now"

MARK_W, MARK_H = 250, 86
DOT_R = 7
BRANCH_RISE = 34
SPINE_AT = [0.06, 0.34, 0.66, 0.94]     # dots along the main line
BRANCH_AT = 0.50                        # where the side-track sits

BTN_H = 44
BTN_W = 200
SKIP_H = 32
BLOCK_W = 520

VEIL_MS = 420
DRAW_MS = 900            # the little graph drawing itself
RISE_DELAY = 160
RISE_MS = 420

FS_TITLE = 22
FS_BODY = 12
FS_NOTE = 9

GAP_MARK = 30
GAP_TITLE = 12
GAP_BODY = 12
GAP_NOTE = 26
GAP_BTN = 10


class Intro(QWidget):
    """
    The curtain the tour opens with.

    `proceed` — start the walk-through. `dismissed` — leave without it, which
    matters most on the first run, where the tour opens uninvited.
    """

    proceed = pyqtSignal()
    dismissed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet("background: transparent;")
        self.setFocusPolicy(Qt.StrongFocus)

        self._veil = float(SCRIM_SHUT)
        self._draw = 0.0
        self._rise = 0.0
        self._out = 0.0

        self._settled = False
        self._closing = False
        self._leaving = False        # True when the exit is "skip", not "start"
        self._seq: QSequentialAnimationGroup | None = None
        self._out_anim: QPropertyAnimation | None = None

        self.button = QPushButton(CTA, self)
        self.button.setCursor(Qt.PointingHandCursor)
        self.button.setFixedHeight(BTN_H)
        self.button.setStyleSheet(f"""
            QPushButton {{
                background: {COLORS['accent']};
                border: none; border-radius: 10px;
                color: {COLORS['text_on_accent']};
                font-size: 15px; font-weight: 700; padding: 0 26px;
            }}
            QPushButton:hover {{ background: {COLORS['accent_hover']}; }}
        """)
        self.button.clicked.connect(self._on_cta)

        self.skip_button = QPushButton(SKIP, self)
        self.skip_button.setCursor(Qt.PointingHandCursor)
        self.skip_button.setFixedHeight(SKIP_H)
        self.skip_button.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                font-size: 13px; color: {COLORS['text_muted']};
            }}
            QPushButton:hover {{ color: {COLORS['text_secondary']}; }}
        """)
        self.skip_button.clicked.connect(self._on_skip)

        self._fades = {}
        for btn in (self.button, self.skip_button):
            effect = QGraphicsOpacityEffect(btn)
            effect.setOpacity(0.0)
            btn.setGraphicsEffect(effect)
            self._fades[btn] = effect
            btn.hide()

    # ── Animated properties ──────────────────────────────────────────────────

    def _get_veil(self) -> float:
        return self._veil

    def _set_veil(self, v: float):
        self._veil = v
        self.update()

    veil = pyqtProperty(float, _get_veil, _set_veil)

    def _get_draw(self) -> float:
        return self._draw

    def _set_draw(self, v: float):
        self._draw = v
        self.update()

    draw = pyqtProperty(float, _get_draw, _set_draw)

    def _get_rise(self) -> float:
        return self._rise

    def _set_rise(self, v: float):
        self._rise = v
        self._apply_button_fade()
        self.update()

    rise = pyqtProperty(float, _get_rise, _set_rise)

    def _get_out(self) -> float:
        return self._out

    def _set_out(self, v: float):
        self._out = v
        self._apply_button_fade()
        self.update()

    out = pyqtProperty(float, _get_out, _set_out)

    def _apply_button_fade(self):
        alpha = max(0.0, min(1.0, self._rise * (1.0 - self._out)))
        for effect in self._fades.values():
            effect.setOpacity(alpha)

    # ── Playing ──────────────────────────────────────────────────────────────

    def play(self):
        """Reset and run from black."""
        self._veil = float(SCRIM_SHUT)
        self._draw = self._rise = self._out = 0.0
        self._settled = False
        self._closing = False
        self._leaving = False
        self._apply_button_fade()
        for btn in (self.button, self.skip_button):
            btn.setEnabled(True)
            btn.hide()
        self._relayout()

        opening = QParallelAnimationGroup()
        opening.addAnimation(self._anim("veil", VEIL_MS, SCRIM_SHUT, DEEP_SCRIM,
                                        QEasingCurve.OutCubic))
        opening.addAnimation(self._anim("draw", DRAW_MS, 0.0, 1.0,
                                        QEasingCurve.InOutCubic))

        rise = QSequentialAnimationGroup()
        rise.addPause(RISE_DELAY)
        rise_anim = self._anim("rise", RISE_MS, 0.0, 1.0, QEasingCurve.OutCubic)
        rise_anim.finished.connect(self._show_buttons)
        rise.addAnimation(rise_anim)

        self._seq = QSequentialAnimationGroup(self)
        self._seq.addAnimation(opening)
        self._seq.addAnimation(rise)
        self._seq.finished.connect(self._settle)
        self._seq.start()

    def _anim(self, prop: str, ms: int, start: float, end: float,
              curve) -> QPropertyAnimation:
        a = QPropertyAnimation(self, prop.encode())
        a.setDuration(ms)
        a.setEasingCurve(curve)
        a.setStartValue(float(start))
        a.setEndValue(float(end))
        return a

    def _show_buttons(self):
        self.button.show()
        self.skip_button.show()

    def _settle(self):
        self._settled = True
        self._show_buttons()

    def _skip_to_end(self):
        """A click while it is still playing lands on the finished state."""
        if self._seq is not None:
            self._seq.stop()
        self._veil = float(DEEP_SCRIM)
        self._draw = 1.0
        self._set_rise(1.0)
        self._settle()
        self.update()

    def _on_cta(self):
        if not self._settled:
            self._skip_to_end()
        self._leave(skip=False)

    def _on_skip(self):
        self._leave(skip=True)

    def _leave(self, skip: bool):
        """
        Dissolve away. The veil goes with it: the spotlight underneath is
        already dimming the first step, so the tour develops out of the dark
        rather than fading up from a second layer of black.
        """
        if self._closing:
            return
        self._closing = True
        self._leaving = skip
        for btn in (self.button, self.skip_button):
            btn.setEnabled(False)
        self._out_anim = self._anim("out", OUT_MS, 0.0, 1.0, QEasingCurve.InCubic)
        self._out_anim.setParent(self)
        self._out_anim.finished.connect(self._done)
        self._out_anim.start()

    def _done(self):
        (self.dismissed if self._leaving else self.proceed).emit()

    # ── Layout ───────────────────────────────────────────────────────────────

    def _fonts(self):
        title = QFont(DISPLAY_FONT.split(",")[0].strip("'\" "), FS_TITLE)
        title.setBold(True)
        fam = FONT_FAMILY.split(",")[0]
        return title, QFont(fam, FS_BODY), QFont(fam, FS_NOTE)

    def _geometry(self) -> dict:
        title_f, body_f, note_f = self._fonts()
        w = max(280, min(BLOCK_W, self.width() - 80))

        title_h = QFontMetrics(title_f).height()
        body_h = QFontMetrics(body_f).boundingRect(
            QRect(0, 0, w, 10000), Qt.TextWordWrap | Qt.AlignHCenter, BODY
        ).height()
        note_h = QFontMetrics(note_f).boundingRect(
            QRect(0, 0, w, 10000), Qt.TextWordWrap | Qt.AlignHCenter, NOTE
        ).height()

        total = (MARK_H + GAP_MARK + title_h + GAP_TITLE + body_h + GAP_BODY
                 + note_h + GAP_NOTE + BTN_H + GAP_BTN + SKIP_H)
        x = (self.width() - w) // 2
        y = max(20, (self.height() - total) // 2)

        mark = QRect(self.width() // 2 - MARK_W // 2, y, MARK_W, MARK_H)
        y += MARK_H + GAP_MARK
        title = QRect(x, y, w, title_h)
        y += title_h + GAP_TITLE
        body = QRect(x, y, w, body_h)
        y += body_h + GAP_BODY
        note = QRect(x, y, w, note_h)
        y += note_h + GAP_NOTE
        button = QRect(self.width() // 2 - BTN_W // 2, y, BTN_W, BTN_H)
        y += BTN_H + GAP_BTN
        skip = QRect(self.width() // 2 - BTN_W // 2, y, BTN_W, SKIP_H)
        return {"mark": mark, "title": title, "body": body, "note": note,
                "button": button, "skip": skip}

    def _relayout(self):
        geo = self._geometry()
        self.button.setGeometry(geo["button"])
        self.skip_button.setGeometry(geo["skip"])

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._relayout()

    def showEvent(self, ev):
        super().showEvent(ev)
        self._relayout()

    # ── Painting ─────────────────────────────────────────────────────────────

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)

        # Unlike the finale, the veil fades *out* on the way out: the spotlight
        # is already lit underneath and this is what uncovers it.
        alpha = self._veil * (1.0 - self._out)
        p.fillRect(self.rect(), QColor(0, 0, 0, max(0, min(255, int(alpha)))))

        content = 1.0 - self._out
        if content <= 0.01:
            p.end()
            return

        geo = self._geometry()
        self._paint_mark(p, geo["mark"], content)
        self._paint_words(p, geo, content)
        p.end()

    def _paint_mark(self, p: QPainter, box: QRect, content: float):
        """
        A miniature of the app's own picture: a main line of save points with
        one side-track branching off and folding back in.
        """
        if self._draw <= 0.0:
            return
        p.setOpacity(content)

        left = box.left() + DOT_R
        right = box.right() - DOT_R
        span = max(1, right - left)
        spine_y = box.bottom() - DOT_R - 2
        branch_y = spine_y - BRANCH_RISE

        def at(fraction: float) -> QPointF:
            return QPointF(left + span * fraction, spine_y)

        branch_pt = QPointF(left + span * BRANCH_AT, branch_y)
        dots = [at(f) for f in SPINE_AT]

        # Everything is revealed by one wipe travelling left to right.
        sweep = left + span * self._draw
        p.save()
        p.setClipRect(QRectF(box.left() - 4, box.top() - 4,
                             sweep - box.left() + 8, box.height() + 8))

        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(COLORS["commit_line"]), 2))
        p.drawLine(dots[0], dots[-1])

        # Dashed on the way out, solid on the way back — the app's convention
        # for a branch being created and then merged.
        out_pen = QPen(QColor(COLORS["accent"]), 2)
        out_pen.setStyle(Qt.DashLine)
        p.setPen(out_pen)
        p.drawPath(self._curve(dots[1], branch_pt))

        p.setPen(QPen(QColor(COLORS["accent"]), 2))
        p.drawPath(self._curve(branch_pt, dots[2]))
        p.restore()

        # Dots pop as the wipe reaches them, rather than being sliced in half.
        marks = [(pt, f) for pt, f in zip(dots, SPINE_AT)]
        marks.append((branch_pt, BRANCH_AT))
        for i, (pt, fraction) in enumerate(marks):
            t = (self._draw - fraction) * 6.0
            if t <= 0.0:
                continue
            t = min(1.0, t)
            ease = 1.0 - (1.0 - t) ** 3
            r = DOT_R * ease * (1.0 + 0.25 * math.sin(math.pi * t))
            hollow = i == len(SPINE_AT) - 1      # the newest, not backed up yet
            if hollow:
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(QColor(COLORS["accent"]), 2))
            else:
                p.setBrush(QColor(COLORS["accent"]))
                p.setPen(Qt.NoPen)
            p.drawEllipse(pt, r, r)
        p.setOpacity(1.0)

    @staticmethod
    def _curve(a: QPointF, b: QPointF) -> QPainterPath:
        """The same soft S the canvas draws between lanes."""
        mid = (a.x() + b.x()) / 2.0
        path = QPainterPath(a)
        path.cubicTo(QPointF(mid, a.y()), QPointF(mid, b.y()), b)
        return path

    def _paint_words(self, p: QPainter, geo: dict, content: float):
        if self._rise <= 0.0:
            return
        p.setOpacity(content * max(0.0, min(1.0, self._rise)))
        lift = int(14 * (1.0 - self._rise))
        title_f, body_f, note_f = self._fonts()

        p.setFont(title_f)
        p.setPen(QColor(COLORS["text_primary"]))
        p.drawText(geo["title"].translated(0, lift),
                   Qt.AlignHCenter | Qt.AlignVCenter, TITLE)

        p.setFont(body_f)
        p.setPen(QColor(COLORS["text_secondary"]))
        p.drawText(geo["body"].translated(0, lift),
                   Qt.TextWordWrap | Qt.AlignHCenter | Qt.AlignTop, BODY)

        p.setFont(note_f)
        p.setPen(QColor(COLORS["text_muted"]))
        p.drawText(geo["note"].translated(0, lift),
                   Qt.TextWordWrap | Qt.AlignHCenter | Qt.AlignTop, NOTE)
        p.setOpacity(1.0)

    # ── Input ────────────────────────────────────────────────────────────────

    def mousePressEvent(self, ev):
        """Skip the animation on the first click, start the tour on the second."""
        if self._settled:
            self._leave(skip=False)
        else:
            self._skip_to_end()
        ev.accept()

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Escape:
            self._leave(skip=True)
        elif ev.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            if not self._settled:
                self._skip_to_end()
            self._leave(skip=False)
        else:
            super().keyPressEvent(ev)
