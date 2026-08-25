"""
The closing celebration.

When the tour reaches the end the screen darkens the rest of the way, a badge
draws its own tick, confetti scatters, and the sign-off fades up with a button
back to the real app.

Clicking while it is still playing skips to the end; clicking once it has
settled leaves the tour.
"""
from __future__ import annotations

import math
import random

from PyQt5.QtCore import (
    Qt, QRect, QRectF, QPointF, pyqtSignal, pyqtProperty,
    QPropertyAnimation, QEasingCurve, QParallelAnimationGroup,
    QSequentialAnimationGroup,
)
from PyQt5.QtGui import QPainter, QColor, QPen, QPainterPath, QFont, QFontMetrics
from PyQt5.QtWidgets import QWidget, QPushButton, QGraphicsOpacityEffect

from styles.theme import COLORS, DISPLAY_FONT, FONT_FAMILY
from .spotlight import SCRIM_OPEN

TITLE = "You're ready!"
BODY = ("That is the whole app. Save often, back up when you can, and branch "
        "whenever you are trying something new.")
HINT = "You can run this tour again any time from the ? button."
CTA = "Start using Git Dummy"

R = 46                   # badge radius
BTN_H = 44
BTN_W = 220
BLOCK_W = 520
DEEP_SCRIM = 238         # how dark the screen goes behind the celebration

VEIL_MS = 380
POP_MS = 520             # badge springing in
RING_MS = 560            # ring drawing itself round
TICK_MS = 300
RISE_DELAY = 120
RISE_MS = 380
BURST_MS = 1300
OUT_MS = 320

FS_TITLE = 22
FS_BODY = 12
FS_HINT = 9

GAP_BADGE = 26
GAP_TITLE = 12
GAP_BODY = 26
GAP_BTN = 16

N_BITS = 34
SPREAD_MIN, SPREAD_MAX = 90, 300
GRAVITY = 150            # px the confetti sags by the end of its flight

PALETTE = [
    COLORS["accent"], COLORS["accent_hover"], COLORS["warning"],
    COLORS["info"], COLORS["text_primary"],
]


class Finale(QWidget):
    """Full-page sign-off. Emits `finished` once it has faded to black."""

    finished = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet("background: transparent;")
        self.setFocusPolicy(Qt.StrongFocus)

        self._veil = float(SCRIM_OPEN)
        self._pop = 0.0
        self._ring = 0.0
        self._tick = 0.0
        self._rise = 0.0
        self._burst = 0.0
        self._out = 0.0

        self._bits: list[dict] = []
        self._settled = False
        self._closing = False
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
        self._btn_fade = QGraphicsOpacityEffect(self.button)
        self._btn_fade.setOpacity(0.0)
        self.button.setGraphicsEffect(self._btn_fade)
        self.button.hide()

    # ── Animated properties ──────────────────────────────────────────────────

    def _get_veil(self) -> float:
        return self._veil

    def _set_veil(self, v: float):
        self._veil = v
        self.update()

    veil = pyqtProperty(float, _get_veil, _set_veil)

    def _get_pop(self) -> float:
        return self._pop

    def _set_pop(self, v: float):
        self._pop = v
        self.update()

    pop = pyqtProperty(float, _get_pop, _set_pop)

    def _get_ring(self) -> float:
        return self._ring

    def _set_ring(self, v: float):
        self._ring = v
        self.update()

    ring = pyqtProperty(float, _get_ring, _set_ring)

    def _get_tick(self) -> float:
        return self._tick

    def _set_tick(self, v: float):
        self._tick = v
        self.update()

    tick = pyqtProperty(float, _get_tick, _set_tick)

    def _get_burst(self) -> float:
        return self._burst

    def _set_burst(self, v: float):
        self._burst = v
        self.update()

    burst = pyqtProperty(float, _get_burst, _set_burst)

    def _get_rise(self) -> float:
        return self._rise

    def _set_rise(self, v: float):
        self._rise = v
        self._btn_fade.setOpacity(max(0.0, min(1.0, v)))
        self.update()

    rise = pyqtProperty(float, _get_rise, _set_rise)

    def _get_out(self) -> float:
        return self._out

    def _set_out(self, v: float):
        self._out = v
        self._btn_fade.setOpacity(max(0.0, min(1.0, self._rise * (1.0 - v))))
        self.update()

    out = pyqtProperty(float, _get_out, _set_out)

    # ── Playing ──────────────────────────────────────────────────────────────

    def play(self):
        """Reset and run the whole sequence from the start."""
        self._veil = float(SCRIM_OPEN)
        self._pop = self._ring = self._tick = self._burst = 0.0
        self._rise = self._out = 0.0
        self._settled = False
        self._closing = False
        self._btn_fade.setOpacity(0.0)
        self.button.setEnabled(True)
        self.button.hide()
        self._make_confetti()
        self._relayout()

        opening = QParallelAnimationGroup()
        opening.addAnimation(self._anim("veil", VEIL_MS, SCRIM_OPEN, DEEP_SCRIM,
                                        QEasingCurve.OutCubic))
        # OutBack overshoots, which is what gives the badge its spring.
        opening.addAnimation(self._anim("pop", POP_MS, 0.0, 1.0, QEasingCurve.OutBack))
        opening.addAnimation(self._anim("ring", RING_MS, 0.0, 1.0, QEasingCurve.OutCubic))

        closing = QParallelAnimationGroup()
        tick = self._anim("tick", TICK_MS, 0.0, 1.0, QEasingCurve.OutCubic)
        tick.finished.connect(self.button.show)
        closing.addAnimation(tick)
        closing.addAnimation(self._anim("burst", BURST_MS, 0.0, 1.0, QEasingCurve.Linear))

        # The words arrive just behind the tick, not with it.
        rise = QSequentialAnimationGroup()
        rise.addPause(RISE_DELAY)
        rise.addAnimation(self._anim("rise", RISE_MS, 0.0, 1.0, QEasingCurve.OutCubic))
        closing.addAnimation(rise)

        self._seq = QSequentialAnimationGroup(self)
        self._seq.addAnimation(opening)
        self._seq.addAnimation(closing)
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

    def _settle(self):
        self._settled = True

    def _skip_to_end(self):
        """A click mid-animation lands on the finished state rather than cutting it."""
        if self._seq is not None:
            self._seq.stop()
        self._veil = float(DEEP_SCRIM)
        self._pop = self._ring = self._tick = self._burst = 1.0
        self._set_rise(1.0)
        self.button.show()
        self._settle()
        self.update()

    def _on_cta(self):
        if not self._settled:
            self._skip_to_end()
        self._play_out()

    def _play_out(self):
        if self._closing:
            return
        self._closing = True
        self.button.setEnabled(False)
        self._out_anim = self._anim("out", OUT_MS, 0.0, 1.0, QEasingCurve.InCubic)
        self._out_anim.setParent(self)
        self._out_anim.finished.connect(self.finished.emit)
        self._out_anim.start()

    def _make_confetti(self):
        rnd = random.Random()
        self._bits = []
        for _ in range(N_BITS):
            self._bits.append({
                "angle": rnd.uniform(0.0, math.tau),
                "dist": rnd.uniform(SPREAD_MIN, SPREAD_MAX),
                "w": rnd.uniform(4.0, 9.0),
                "h": rnd.uniform(7.0, 14.0),
                "spin": rnd.uniform(-540.0, 540.0),
                "delay": rnd.uniform(0.0, 0.16),
                "color": rnd.choice(PALETTE),
                "round": rnd.random() < 0.35,
            })

    # ── Layout ───────────────────────────────────────────────────────────────

    def _fonts(self):
        title = QFont(DISPLAY_FONT.split(",")[0].strip("'\" "), FS_TITLE)
        title.setBold(True)
        fam = FONT_FAMILY.split(",")[0]
        return title, QFont(fam, FS_BODY), QFont(fam, FS_HINT)

    def _geometry(self) -> dict:
        """
        Everything is measured from the fonts, so changing a size above moves
        the whole block rather than pulling it apart.
        """
        title_f, body_f, hint_f = self._fonts()
        w = max(280, min(BLOCK_W, self.width() - 80))

        title_h = QFontMetrics(title_f).height()
        body_h = QFontMetrics(body_f).boundingRect(
            QRect(0, 0, w, 10000), Qt.TextWordWrap | Qt.AlignHCenter, BODY
        ).height()
        hint_h = QFontMetrics(hint_f).height()

        total = (R * 2 + GAP_BADGE + title_h + GAP_TITLE + body_h
                 + GAP_BODY + BTN_H + GAP_BTN + hint_h)
        x = (self.width() - w) // 2
        y = max(20, (self.height() - total) // 2)

        badge = QRect(self.width() // 2 - R, y, R * 2, R * 2)
        y += R * 2 + GAP_BADGE
        title = QRect(x, y, w, title_h)
        y += title_h + GAP_TITLE
        body = QRect(x, y, w, body_h)
        y += body_h + GAP_BODY
        button = QRect(self.width() // 2 - BTN_W // 2, y, BTN_W, BTN_H)
        y += BTN_H + GAP_BTN
        hint = QRect(x, y, w, hint_h)
        return {"badge": badge, "title": title, "body": body,
                "button": button, "hint": hint}

    def _relayout(self):
        self.button.setGeometry(self._geometry()["button"])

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

        alpha = self._veil + (255.0 - self._veil) * self._out
        p.fillRect(self.rect(), QColor(0, 0, 0, max(0, min(255, int(alpha)))))

        content = 1.0 - self._out
        if content <= 0.01:
            p.end()
            return

        geo = self._geometry()
        self._paint_confetti(p, geo, content)
        self._paint_badge(p, geo, content)
        self._paint_words(p, geo, content)
        p.end()

    def _paint_confetti(self, p: QPainter, geo: dict, content: float):
        if self._burst <= 0.0:
            return
        centre = geo["badge"].center()
        p.setPen(Qt.NoPen)
        for b in self._bits:
            t = (self._burst - b["delay"]) / max(0.001, 1.0 - b["delay"])
            if t <= 0.0:
                continue
            t = min(1.0, t)
            ease = 1.0 - (1.0 - t) ** 3
            d = b["dist"] * ease
            x = centre.x() + math.cos(b["angle"]) * d
            y = centre.y() + math.sin(b["angle"]) * d + GRAVITY * t * t
            # Hold full colour for the first half of the flight, then let go.
            fade = 1.0 if t < 0.55 else max(0.0, 1.0 - (t - 0.55) / 0.45)
            p.setOpacity(content * fade)
            p.setBrush(QColor(b["color"]))
            p.save()
            p.translate(x, y)
            p.rotate(b["spin"] * t)
            if b["round"]:
                p.drawEllipse(QPointF(0.0, 0.0), b["w"] / 2, b["w"] / 2)
            else:
                p.drawRect(QRectF(-b["w"] / 2, -b["h"] / 2, b["w"], b["h"]))
            p.restore()
        p.setOpacity(1.0)

    def _paint_badge(self, p: QPainter, geo: dict, content: float):
        scale = max(0.0, self._pop)
        radius = R * scale
        if radius < 1.0:
            return
        centre = QPointF(geo["badge"].center())
        p.setOpacity(content)

        glow = QColor(COLORS["accent"])
        glow.setAlpha(26)
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(centre, radius * 1.3, radius * 1.3)

        disc = QRectF(centre.x() - radius, centre.y() - radius,
                      radius * 2, radius * 2)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(COLORS["border"]), 3))
        p.drawEllipse(disc)

        # The ring draws itself clockwise from twelve o'clock.
        sweep = min(1.0, max(0.0, self._ring))
        if sweep > 0.0:
            pen = QPen(QColor(COLORS["accent"]), 3)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            p.drawArc(disc, 90 * 16, -int(360 * 16 * sweep))

        if self._tick > 0.0:
            pen = QPen(QColor(COLORS["accent"]), 4)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawPath(self._tick_path(centre, radius, min(1.0, self._tick)))
        p.setOpacity(1.0)

    @staticmethod
    def _tick_path(centre: QPointF, r: float, t: float) -> QPainterPath:
        """The checkmark, drawn to `t` of its own length."""
        a = QPointF(centre.x() - 0.34 * r, centre.y() + 0.02 * r)
        b = QPointF(centre.x() - 0.09 * r, centre.y() + 0.27 * r)
        c = QPointF(centre.x() + 0.36 * r, centre.y() - 0.24 * r)

        def length(u, v):
            return math.hypot(v.x() - u.x(), v.y() - u.y())

        def lerp(u, v, f):
            return QPointF(u.x() + (v.x() - u.x()) * f, u.y() + (v.y() - u.y()) * f)

        l1, l2 = length(a, b), length(b, c)
        drawn = t * (l1 + l2)

        path = QPainterPath(a)
        if drawn <= l1:
            path.lineTo(lerp(a, b, drawn / l1 if l1 else 1.0))
        else:
            path.lineTo(b)
            path.lineTo(lerp(b, c, (drawn - l1) / l2 if l2 else 1.0))
        return path

    def _paint_words(self, p: QPainter, geo: dict, content: float):
        if self._rise <= 0.0:
            return
        p.setOpacity(content * max(0.0, min(1.0, self._rise)))
        lift = int(14 * (1.0 - self._rise))     # settle down into place
        title_f, body_f, hint_f = self._fonts()

        p.setFont(title_f)
        p.setPen(QColor(COLORS["text_primary"]))
        p.drawText(geo["title"].translated(0, lift), Qt.AlignHCenter | Qt.AlignVCenter, TITLE)

        p.setFont(body_f)
        p.setPen(QColor(COLORS["text_secondary"]))
        p.drawText(geo["body"].translated(0, lift),
                   Qt.TextWordWrap | Qt.AlignHCenter | Qt.AlignTop, BODY)

        p.setFont(hint_f)
        p.setPen(QColor(COLORS["text_muted"]))
        p.drawText(geo["hint"].translated(0, lift),
                   Qt.AlignHCenter | Qt.AlignVCenter, HINT)
        p.setOpacity(1.0)

    # ── Input ────────────────────────────────────────────────────────────────

    def mousePressEvent(self, ev):
        """Skip the animation on the first click, leave on the second."""
        if self._settled:
            self._play_out()
        else:
            self._skip_to_end()
        ev.accept()

    def keyPressEvent(self, ev):
        if ev.key() in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            if not self._settled:
                self._skip_to_end()
            self._play_out()
        else:
            super().keyPressEvent(ev)
