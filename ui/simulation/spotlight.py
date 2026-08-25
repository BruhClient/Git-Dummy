"""
The spotlight overlay — dims the simulated screen, cuts a hole around the
control the tour is pointing at, and reads out the caption beside it.

A click anywhere continues; landing on the highlighted control also replays the
click on the real widget so it reacts the way it would in the app.

Motion: the hole glides from one control to the next, the caption fades and
lifts into place, and the scrim fades up on the way in and down on the way out.
"""
from __future__ import annotations

from PyQt5.QtCore import (
    Qt, QRect, QRectF, QPoint, QPointF, QEvent,
    pyqtSignal, pyqtProperty, QPropertyAnimation, QEasingCurve,
    QSequentialAnimationGroup,
)
from PyQt5.QtGui import (
    QPainter, QColor, QPen, QPainterPath, QFont, QFontMetrics, QMouseEvent,
)
from PyQt5.QtWidgets import QWidget, QApplication

from styles.theme import COLORS, FONT_FAMILY

BUBBLE_W   = 390
BUBBLE_PAD = 22
HOLE_PAD   = 8
GAP        = 14          # between hole edge and bubble
FOOTER_H   = 74          # keep the bubble clear of the tour footer
HINT_TEXT  = "Click anywhere to continue"

# Caption type sizes, in points. The bubble measures itself from these, so it
# is safe to change them here alone.
FS_STEP  = 9
FS_TITLE = 14
FS_BODY  = 12
FS_HINT  = 9

STEP_GAP  = 8            # under the step counter
TITLE_GAP = 9            # between title and body
HINT_GAP  = 12           # above the hint line

SCRIM_OPEN  = 165        # resting dim level
SCRIM_SHUT  = 255        # fully black, used for the way in and the way out

MOVE_MS   = 340          # hole glide
FADE_MS   = 220          # caption fade
INTRO_MS  = 520
OUTRO_MS  = 300
BLINK_MS  = 420          # dip through black when the whole screen changes


class Spotlight(QWidget):
    """Covers its parent entirely and paints the scrim, the hole and the caption."""

    advanced = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet("background: transparent;")

        self._hole: QRect = QRect()        # logical target — what clicks test against
        self._draw_hole: QRect = QRect()   # animated position — what gets painted
        self._forward_to: QWidget | None = None
        self._title = ""
        self._body = ""
        self._step_text = ""

        self._pulse = 0.0
        self._fade = 1.0
        self._scrim = SCRIM_OPEN
        self._locked = False               # ignore clicks during intro/outro

        self._breathe = QPropertyAnimation(self, b"pulse", self)
        self._breathe.setDuration(1400)
        self._breathe.setStartValue(0.0)
        self._breathe.setEndValue(1.0)
        self._breathe.setEasingCurve(QEasingCurve.InOutSine)
        self._breathe.setLoopCount(-1)

        self._move = QPropertyAnimation(self, b"holeRect", self)
        self._move.setDuration(MOVE_MS)
        self._move.setEasingCurve(QEasingCurve.OutCubic)

        self._fade_anim = QPropertyAnimation(self, b"fade", self)
        self._fade_anim.setDuration(FADE_MS)
        self._fade_anim.setEasingCurve(QEasingCurve.OutCubic)

        self._scrim_anim = QPropertyAnimation(self, b"scrim", self)
        self._blink = None

    # ── Animated properties ──────────────────────────────────────────────────

    def _get_pulse(self) -> float:
        return self._pulse

    def _set_pulse(self, v: float):
        self._pulse = v
        self.update()

    pulse = pyqtProperty(float, _get_pulse, _set_pulse)

    def _get_hole_rect(self) -> QRect:
        return self._draw_hole

    def _set_hole_rect(self, r: QRect):
        self._draw_hole = r
        self.update()

    holeRect = pyqtProperty(QRect, _get_hole_rect, _set_hole_rect)

    def _get_fade(self) -> float:
        return self._fade

    def _set_fade(self, v: float):
        self._fade = v
        self.update()

    fade = pyqtProperty(float, _get_fade, _set_fade)

    def _get_scrim(self) -> float:
        return self._scrim

    def _set_scrim(self, v: float):
        self._scrim = v
        self.update()

    scrim = pyqtProperty(float, _get_scrim, _set_scrim)

    # ── Public ───────────────────────────────────────────────────────────────

    def set_step(self, hole: QRect, title: str, body: str,
                 forward_to: QWidget | None = None, step_text: str = ""):
        """Move to a new step: glide the hole across and fade the caption in."""
        new_hole = self._padded(hole)
        was = QRect(self._draw_hole)

        self._hole = new_hole
        self._forward_to = forward_to
        self._title = title
        self._body = body
        self._step_text = step_text

        self._move.stop()
        if new_hole.isNull():
            self._draw_hole = QRect()
            self._breathe.stop()
        else:
            # Coming from nowhere, drop in from slightly wider so the hole
            # reads as closing onto the control rather than blinking on.
            start = was if not was.isNull() else new_hole.adjusted(-26, -26, 26, 26)
            self._move.setStartValue(start)
            self._move.setEndValue(new_hole)
            self._move.start()
            if self._breathe.state() != QPropertyAnimation.Running:
                self._breathe.start()

        self._fade_anim.stop()
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(1.0)
        self._fade_anim.start()
        self.update()

    def track_hole(self, hole: QRect, forward_to: QWidget | None = None):
        """
        Same step, moved target — a panel sliding in, or the window resizing.
        Follows it directly so the hole stays glued to the control.

        The click target is re-taken as well. set_step runs once, and a control
        that was not on screen at that instant — a card just created, a panel
        mid-slide, a row still being laid out — resolves to a widget only now.
        Without this the hole would land correctly on a control that a click
        never actually reaches.
        """
        if forward_to is not None:
            self._forward_to = forward_to
        padded = self._padded(hole)
        if padded == self._hole:
            return
        self._hole = padded
        if self._move.state() == QPropertyAnimation.Running:
            self._move.setEndValue(padded)     # redirect the glide in flight
        else:
            self._draw_hole = padded
            self.update()
        # The target may only have appeared now (a stage swap, a panel
        # sliding in), so the ring may still need starting.
        if not padded.isNull() and self._breathe.state() != QPropertyAnimation.Running:
            self._breathe.start()

    def clear_step(self):
        self._breathe.stop()
        self._move.stop()
        self._hole = QRect()
        self._draw_hole = QRect()
        self._forward_to = None
        self.update()

    def reset(self):
        """
        Back to the resting state: dimmed, unlocked, nothing in flight.

        play_outro leaves the scrim fully black and clicks locked, and only
        play_intro undoes either. The getting_started entry opens behind the
        intro card instead of playing an intro, so without this a tour left
        early would hand the next one a black screen that ignores every click.
        """
        self._stop_scrim()
        self.clear_step()
        self._scrim = SCRIM_OPEN
        self._locked = False
        self.update()

    @staticmethod
    def _padded(hole: QRect) -> QRect:
        if hole is None or hole.isNull():
            return QRect()
        return QRect(hole).adjusted(-HOLE_PAD, -HOLE_PAD, HOLE_PAD, HOLE_PAD)

    # ── Entrances and exits ──────────────────────────────────────────────────

    def _stop_scrim(self):
        """Only one thing may drive the scrim at a time."""
        self._scrim_anim.stop()
        if self._blink is not None:
            self._blink.stop()
            self._blink = None

    def play_intro(self):
        """Fade up from black as the practice app appears."""
        self._locked = True
        self._scrim = SCRIM_SHUT
        self._stop_scrim()
        self._scrim_anim.setDuration(INTRO_MS)
        self._scrim_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._scrim_anim.setStartValue(float(SCRIM_SHUT))
        self._scrim_anim.setEndValue(float(SCRIM_OPEN))
        try:
            self._scrim_anim.finished.disconnect()
        except TypeError:
            pass
        self._scrim_anim.finished.connect(self._unlock)
        self._scrim_anim.start()

    def play_outro(self, done):
        """Fade down to black on the way out, then hand back."""
        self._locked = True
        self._breathe.stop()
        self._stop_scrim()
        self._scrim_anim.setDuration(OUTRO_MS)
        self._scrim_anim.setEasingCurve(QEasingCurve.InCubic)
        self._scrim_anim.setStartValue(float(self._scrim))
        self._scrim_anim.setEndValue(float(SCRIM_SHUT))
        try:
            self._scrim_anim.finished.disconnect()
        except TypeError:
            pass
        self._scrim_anim.finished.connect(done)
        self._scrim_anim.start()

    def play_blink(self, midpoint=None):
        """
        Dip through near-black and back — used when the whole screen changes
        underneath, so the swap does not read as a glitch.
        """
        self._stop_scrim()
        self._blink = QSequentialAnimationGroup(self)

        down = QPropertyAnimation(self, b"scrim", self._blink)
        down.setDuration(BLINK_MS // 2)
        down.setEasingCurve(QEasingCurve.InCubic)
        down.setStartValue(float(self._scrim))
        down.setEndValue(float(SCRIM_SHUT))

        up = QPropertyAnimation(self, b"scrim", self._blink)
        up.setDuration(BLINK_MS // 2)
        up.setEasingCurve(QEasingCurve.OutCubic)
        up.setStartValue(float(SCRIM_SHUT))
        up.setEndValue(float(SCRIM_OPEN))

        if midpoint:
            down.finished.connect(midpoint)
        self._blink.addAnimation(down)
        self._blink.addAnimation(up)
        self._blink.start()

    def _unlock(self):
        self._locked = False

    # ── Painting ─────────────────────────────────────────────────────────────

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)

        scrim = QColor(0, 0, 0, max(0, min(255, int(self._scrim))))
        hole = self._draw_hole
        # Near-black means the screen is mid-transition; no point cutting a hole.
        show_hole = not hole.isNull() and self._scrim < SCRIM_SHUT - 12

        if not show_hole:
            p.fillRect(self.rect(), scrim)
        else:
            # Odd-even fill leaves the doubly-covered hole unpainted.
            path = QPainterPath()
            path.setFillRule(Qt.OddEvenFill)
            path.addRect(QRectF(self.rect()))
            path.addRoundedRect(QRectF(hole), 10, 10)
            p.fillPath(path, scrim)

            ring = QColor(COLORS["accent"])
            ring.setAlpha(min(255, int((120 + 105 * self._pulse) * self._fade)))
            p.setPen(QPen(ring, 2.0 + 1.2 * self._pulse))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(hole).adjusted(1, 1, -1, -1), 10, 10)

        self._paint_bubble(p)
        p.end()

    def _fonts(self):
        fam = FONT_FAMILY.split(",")[0]
        step = QFont(fam, FS_STEP)
        step.setBold(True)
        title = QFont(fam, FS_TITLE)
        title.setBold(True)
        return step, title, QFont(fam, FS_BODY), QFont(fam, FS_HINT)

    def _measure(self):
        """
        Height of each block, so the box and the painting always agree — change
        a type size above and everything still lines up.
        """
        step_f, title_f, body_f, hint_f = self._fonts()
        inner = BUBBLE_W - BUBBLE_PAD * 2

        step_h = (QFontMetrics(step_f).height() + STEP_GAP) if self._step_text else 0
        title_h = QFontMetrics(title_f).height()
        body_h = QFontMetrics(body_f).boundingRect(
            QRect(0, 0, inner, 10000), Qt.TextWordWrap, self._body
        ).height()
        hint_h = QFontMetrics(hint_f).height() + HINT_GAP

        total = BUBBLE_PAD + step_h + title_h + TITLE_GAP + body_h + hint_h + BUBBLE_PAD
        return step_h, title_h, body_h, hint_h, total

    def _bubble_rect(self) -> QRect:
        _, _, _, _, h = self._measure()
        hole = self._draw_hole
        if hole.isNull():
            return QRect((self.width() - BUBBLE_W) // 2,
                         (self.height() - h) // 2, BUBBLE_W, h)

        # Prefer below the hole, then above, then right, then left.
        x = hole.center().x() - BUBBLE_W // 2
        if hole.bottom() + GAP + h <= self.height() - FOOTER_H:
            y = hole.bottom() + GAP
        elif hole.top() - GAP - h >= 0:
            y = hole.top() - GAP - h
        elif hole.right() + GAP + BUBBLE_W <= self.width():
            x, y = hole.right() + GAP, hole.center().y() - h // 2
        else:
            x, y = hole.left() - GAP - BUBBLE_W, hole.center().y() - h // 2

        x = max(16, min(x, self.width() - BUBBLE_W - 16))
        y = max(16, min(y, self.height() - h - FOOTER_H))
        return QRect(x, y, BUBBLE_W, h)

    def _paint_bubble(self, p: QPainter):
        if not self._title and not self._body:
            return
        if self._scrim >= SCRIM_SHUT - 12:      # mid-transition, stay out of the way
            return

        r = self._bubble_rect()
        # Lift into place as it fades in.
        r.translate(0, int(10 * (1.0 - self._fade)))
        p.setOpacity(max(0.0, min(1.0, self._fade)))

        p.setPen(QPen(QColor(COLORS["border"]), 1))
        p.setBrush(QColor(COLORS["bg_card"]))
        p.drawRoundedRect(QRectF(r).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)

        step_f, title_f, body_f, hint_f = self._fonts()
        step_h, title_h, body_h, hint_h, _ = self._measure()

        x = r.left() + BUBBLE_PAD
        w = r.width() - BUBBLE_PAD * 2
        y = r.top() + BUBBLE_PAD

        if self._step_text:
            p.setFont(step_f)
            p.setPen(QColor(COLORS["accent"]))
            p.drawText(QRect(x, y, w, step_h - STEP_GAP),
                       Qt.AlignLeft | Qt.AlignVCenter, self._step_text.upper())
            y += step_h

        p.setFont(title_f)
        p.setPen(QColor(COLORS["text_primary"]))
        p.drawText(QRect(x, y, w, title_h), Qt.AlignLeft | Qt.AlignVCenter, self._title)
        y += title_h + TITLE_GAP

        p.setFont(body_f)
        p.setPen(QColor(COLORS["text_secondary"]))
        p.drawText(QRect(x, y, w, body_h),
                   Qt.TextWordWrap | Qt.AlignLeft | Qt.AlignTop, self._body)

        # Nobody can get stuck, so say so.
        p.setFont(hint_f)
        p.setPen(QColor(COLORS["text_muted"]))
        p.drawText(QRect(x, r.bottom() - BUBBLE_PAD - (hint_h - HINT_GAP), w,
                         hint_h - HINT_GAP),
                   Qt.AlignLeft | Qt.AlignVCenter, HINT_TEXT)
        p.setOpacity(1.0)

    # ── Clicking ─────────────────────────────────────────────────────────────

    def mousePressEvent(self, ev):
        """
        A click anywhere continues. Landing inside the hole also replays the
        click on the real control, so the highlighted button reacts the way it
        would in the app — but nobody can get stuck hunting for the target.
        """
        if self._locked:
            return
        if not self._hole.isNull() and self._hole.contains(ev.pos()):
            self._forward(ev)
        self.advanced.emit()

    def mouseReleaseEvent(self, ev):
        ev.accept()

    def _forward(self, ev):
        """Replay the click on the real widget so it gives its real feedback."""
        target = self._forward_to
        if target is None:
            return
        local = target.mapFromGlobal(self.mapToGlobal(ev.pos()))
        if not target.rect().contains(local):
            local = QPoint(target.width() // 2, target.height() // 2)
        for kind in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease):
            QApplication.sendEvent(
                target,
                QMouseEvent(kind, QPointF(local), ev.button(),
                            ev.buttons(), ev.modifiers()),
            )
