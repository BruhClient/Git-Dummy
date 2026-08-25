"""
SimulationPage — the guided walk-through that replaces the help dialogs.

It takes over the whole window, shows a simulated copy of the app, and walks
the user through it one click at a time. Everything on screen is fake: see
stages.py for how the real widgets are neutralised.
"""
from __future__ import annotations

from PyQt5.QtCore import Qt, QPoint, QRect, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QStackedWidget,
)

from styles.theme import COLORS
from .finale import Finale
from .intro import Intro
from .spotlight import Spotlight
from .stages import ProjectsStage, ProjectStage, TargetRect
from .script import build_steps, CHAPTERS, PROJECTS

FOOTER_H = 62


class SimulationPage(QWidget):
    """Full-screen guided simulation. Emits `exited` when the user is done."""

    exited = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(f"background: {COLORS['bg_primary']};")
        self.setFocusPolicy(Qt.StrongFocus)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._stage_host = QWidget()
        self._stage_host.setStyleSheet(f"background: {COLORS['bg_primary']};")
        host_layout = QVBoxLayout(self._stage_host)
        host_layout.setContentsMargins(0, 0, 0, 0)
        host_layout.setSpacing(0)
        self._stack = QStackedWidget()
        host_layout.addWidget(self._stack)
        root.addWidget(self._stage_host, 1)

        root.addWidget(self._build_footer())

        self.projects: ProjectsStage | None = None
        self.project:  ProjectStage  | None = None
        self._steps: list = []
        self._idx = 0
        self._last_rect = QRect()
        self._step_dirty = False
        self._exiting = False
        self._finale_active = False
        self._intro_active = False

        self.spotlight = Spotlight(self._stage_host)
        self.spotlight.hide()
        self.spotlight.advanced.connect(self._on_advanced)

        # Both curtains are parented to the page rather than the stage host, so
        # they cover the tour footer too.
        self.intro = Intro(self)
        self.intro.hide()
        self.intro.proceed.connect(self._on_intro_done)
        self.intro.dismissed.connect(self._on_intro_skipped)

        self.finale = Finale(self)
        self.finale.hide()
        self.finale.finished.connect(self._finish_exit)

        # The spotlight hole has to track widgets that slide, animate, or move
        # when the window is resized, so it is recomputed continuously rather
        # than only when the step changes.
        self._track = QTimer(self)
        self._track.setInterval(80)
        self._track.timeout.connect(self._position_spotlight)

    # ── Footer ───────────────────────────────────────────────────────────────

    def _build_footer(self) -> QWidget:
        bar = QWidget()
        bar.setAttribute(Qt.WA_StyledBackground, True)
        bar.setObjectName("simFooter")
        bar.setFixedHeight(FOOTER_H)
        bar.setStyleSheet(f"""
            QWidget#simFooter {{
                background: {COLORS['bg_secondary']};
                border-top: 1px solid {COLORS['border']};
            }}
        """)
        row = QHBoxLayout(bar)
        row.setContentsMargins(24, 0, 24, 0)
        row.setSpacing(12)

        self._chapter_lbl = QLabel("")
        self._chapter_lbl.setStyleSheet(
            f"background: transparent; font-size: 14px; font-weight: 600;"
            f" color: {COLORS['text_secondary']};")
        row.addWidget(self._chapter_lbl)
        row.addStretch()

        self._dots: list[QLabel] = []
        dots_row = QHBoxLayout()
        dots_row.setSpacing(6)
        for _ in CHAPTERS:
            d = QLabel()
            d.setFixedSize(9, 9)
            dots_row.addWidget(d)
            self._dots.append(d)
        row.addLayout(dots_row)
        row.addStretch()

        flat = f"""
            QPushButton {{
                background: transparent; border: none; padding: 0 12px;
                font-size: 14px; color: {COLORS['text_muted']};
            }}
            QPushButton:hover {{ color: {COLORS['text_primary']}; }}
            QPushButton:disabled {{ color: {COLORS['border']}; }}
        """

        self._back_btn = QPushButton("Back")
        self._back_btn.setCursor(Qt.PointingHandCursor)
        self._back_btn.setFixedHeight(34)
        self._back_btn.setStyleSheet(flat)
        self._back_btn.clicked.connect(self._back)
        row.addWidget(self._back_btn)

        self._next_btn = QPushButton("Next")
        self._next_btn.setCursor(Qt.PointingHandCursor)
        self._next_btn.setFixedHeight(34)
        self._next_btn.setStyleSheet(flat)
        self._next_btn.clicked.connect(self._skip)
        row.addWidget(self._next_btn)

        leave = QPushButton("Exit tour")
        leave.setCursor(Qt.PointingHandCursor)
        leave.setFixedHeight(34)
        leave.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: 1px solid {COLORS['border']};
                border-radius: 8px; padding: 0 16px;
                font-size: 14px; font-weight: 600; color: {COLORS['text_secondary']};
            }}
            QPushButton:hover {{ border-color: {COLORS['accent']}; color: {COLORS['accent']}; }}
        """)
        leave.clicked.connect(self.exit_tour)
        row.addWidget(leave)
        return bar

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self, chapter: str = "getting_started"):
        """Build a fresh simulation and begin at the given chapter."""
        self._teardown()

        self.projects = ProjectsStage()
        self.project  = ProjectStage()
        self._stack.addWidget(self.projects)
        self._stack.addWidget(self.project)

        self._steps = build_steps(self)
        self._idx = self._first_index_of(chapter)
        self._last_rect = QRect()
        self._exiting = False
        self._finale_active = False
        self.finale.hide()
        self.intro.hide()
        self._next_btn.setEnabled(True)
        self.spotlight.show()
        self.spotlight.raise_()
        # Put the opening stage up directly: go_to_stage would dip through
        # black, and the way in is already doing that job.
        first = self._steps[self._idx] if self._steps else None
        if first is not None:
            self._stack.setCurrentWidget(
                self.projects if first.stage == PROJECTS else self.project)
        self._track.start()
        self._apply_step()

        # The opening card explains what the app is for before anything is
        # pointed at. The other entry points are someone asking about one
        # particular screen, so they go straight to it.
        if chapter == "getting_started":
            # Focus stays with the intro until it hands over, so Enter and Esc
            # reach the card rather than the tour behind it.
            self._show_intro()
        else:
            self.spotlight.play_intro()
            self.setFocus()

    # ── The opening card ─────────────────────────────────────────────────────

    def _show_intro(self):
        """
        Hold the first step ready underneath, then lift the curtain off it —
        the spotlight is already dimming the screen, so the intro fading away
        is the whole transition.
        """
        self._intro_active = True
        self.intro.setGeometry(self.rect())
        self.intro.show()
        self.intro.raise_()
        self.intro.setFocus()
        self.intro.play()

    def _on_intro_done(self):
        self._intro_active = False
        self.intro.hide()
        self.setFocus()

    def _on_intro_skipped(self):
        """"Skip for now" — leave without the tour, which matters most on a
        first run, where it opened without being asked for."""
        self._intro_active = False
        self.intro.hide()
        self._finish_exit()

    def _first_index_of(self, chapter: str) -> int:
        for i, s in enumerate(self._steps):
            if s.chapter == chapter:
                return i
        return 0

    def _teardown(self):
        self._track.stop()
        # reset(), not clear_step(): the page is reused for every tour, so the
        # spotlight has to be handed on dimmed and unlocked however this one
        # ended — leaving early ends it mid-fade, holding both.
        self.spotlight.reset()
        self.spotlight.hide()
        self.finale.hide()
        self.intro.hide()
        for stage in (self.projects, self.project):
            if stage is not None:
                self._stack.removeWidget(stage)
                stage.hide()
                stage.setParent(None)
                stage.deleteLater()
        self.projects = None
        self.project = None
        self._steps = []

    def exit_tour(self):
        """Fade down to black, then hand the window back to the real app."""
        if self._exiting or self._finale_active or self._intro_active:
            return
        self._exiting = True
        self._track.stop()
        if self._steps:
            self.spotlight.play_outro(self._finish_exit)
        else:
            self._finish_exit()

    def play_finale(self):
        """
        The reward for reaching the end. Only for finishing the tour — leaving
        early goes straight out, since the user has said they are done.
        """
        if self._finale_active:
            return
        self._finale_active = True
        self._track.stop()
        self.spotlight.clear_step()
        self.spotlight.hide()
        self._back_btn.setEnabled(False)
        self._next_btn.setEnabled(False)
        self.finale.setGeometry(self.rect())
        self.finale.show()
        self.finale.raise_()
        self.finale.setFocus()
        self.finale.play()

    def _finish_exit(self):
        self.finale.hide()
        self.intro.hide()
        self._finale_active = False
        self._intro_active = False
        self._teardown()
        self._exiting = False
        self.exited.emit()

    # ── Stepping ─────────────────────────────────────────────────────────────

    def go_to_stage(self, key: str):
        """
        Swapping the whole screen mid-tour is jarring, so the scrim dips through
        black and the swap happens behind it.
        """
        target = self.projects if key == PROJECTS else self.project
        if target is None or self._stack.currentWidget() is target:
            return
        if self._stack.currentWidget() is None or not self.spotlight.isVisible():
            self._stack.setCurrentWidget(target)
            return
        self.spotlight.play_blink(lambda: self._stack.setCurrentWidget(target))

    def _apply_step(self):
        if not self._steps:
            return
        step = self._steps[self._idx]
        self.go_to_stage(step.stage)
        # setup() is complete and idempotent, so it lands the same whether the
        # step was reached going forwards or backwards.
        if step.setup:
            step.setup()

        self._chapter_lbl.setText(dict(CHAPTERS).get(step.chapter, ""))
        self._paint_dots(step.chapter)
        self._back_btn.setEnabled(self._idx > 0)
        self._last_rect = QRect()
        self._step_dirty = True
        self._position_spotlight()

    def _paint_dots(self, chapter: str):
        active = [k for k, _ in CHAPTERS].index(chapter) if chapter in dict(CHAPTERS) else 0
        for i, dot in enumerate(self._dots):
            color = COLORS["accent"] if i <= active else COLORS["border"]
            dot.setStyleSheet(f"background: {color}; border-radius: 5px;")

    def _resolve_target(self, step):
        """Returns (hole rect in stage-host coords, widget to forward clicks to)."""
        if step.target is None:
            return QRect(), None
        try:
            t = step.target()
        except Exception:
            return QRect(), None
        if t is None:
            return QRect(), None

        # A step may point at several controls at once (the tools along the
        # bottom, say); the hole then covers all of them.
        parts = t if isinstance(t, (list, tuple)) and not isinstance(t, TargetRect) else [t]

        rect = QRect()
        forward = None
        for part in parts:
            if part is None:
                continue
            if isinstance(part, TargetRect):
                rect_global, fwd = part.rect, part.forward
            else:
                if not part.isVisible():
                    continue
                rect_global = QRect(part.mapToGlobal(QPoint(0, 0)), part.size())
                fwd = part
            top_left = self._stage_host.mapFromGlobal(rect_global.topLeft())
            piece = QRect(top_left, rect_global.size())
            rect = piece if rect.isNull() else rect.united(piece)
            forward = forward or fwd

        # A target scrolled or animated out of view is no target at all.
        if rect.isNull() or not rect.intersects(self._stage_host.rect()):
            return QRect(), None
        return rect, forward

    def _position_spotlight(self, force: bool = False):
        """
        Called on every step change and by the tracking timer. A new step glides
        the hole across and fades the caption in; the timer only ever nudges the
        hole to follow a control that is still moving.
        """
        if not self._steps:
            return
        step = self._steps[self._idx]
        rect, forward = self._resolve_target(step)
        if not self._step_dirty and rect == self._last_rect:
            return
        self._last_rect = rect

        if not self._step_dirty:
            self.spotlight.track_hole(rect, forward)
            return

        self._step_dirty = False
        n_ch = len(CHAPTERS)
        idx_ch = [k for k, _ in CHAPTERS].index(step.chapter) + 1
        self.spotlight.set_step(
            rect, step.title, step.body, forward,
            step_text=f"Step {self._idx + 1} of {len(self._steps)}  ·  "
                      f"Part {idx_ch} of {n_ch}",
        )

    def _on_advanced(self):
        step = self._steps[self._idx]
        if step.after:
            step.after()
            if not self._steps:      # after() may have exited the tour
                return
        self._next()

    def _skip(self):
        """
        The footer button. It does exactly what clicking the screen does,
        including running the step action, so the simulated app cannot end
        up in a state a later step does not expect.
        """
        if self._steps and not self._finale_active and not self._intro_active:
            self._on_advanced()

    def _next(self):
        if self._idx + 1 >= len(self._steps):
            self.play_finale()
            return
        self._idx += 1
        self._apply_step()

    def _back(self):
        """
        Step back one. No `after` to undo — every step's setup() states the
        whole world it needs, so simply re-applying the previous one is enough.
        """
        if not self._steps or self._finale_active or self._intro_active or self._idx == 0:
            return
        self._idx -= 1
        self._apply_step()

    # ── Events ───────────────────────────────────────────────────────────────

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._reposition_overlays()

    def showEvent(self, ev):
        super().showEvent(ev)
        self._reposition_overlays()

    def _reposition_overlays(self):
        self.spotlight.setGeometry(self._stage_host.rect())
        self.spotlight.raise_()
        if self._finale_active:
            self.finale.setGeometry(self.rect())
            self.finale.raise_()
        if self._intro_active:
            self.intro.setGeometry(self.rect())
            self.intro.raise_()

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Escape:
            self.exit_tour()
        elif ev.key() in (Qt.Key_Right, Qt.Key_Space):
            self._skip()
        elif ev.key() in (Qt.Key_Left, Qt.Key_Backspace):
            self._back()
        else:
            super().keyPressEvent(ev)
