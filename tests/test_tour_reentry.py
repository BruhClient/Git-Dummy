"""
The guided tour has to survive being left and reopened.

`?` on the Projects page is the tour's most-used entry, and it is the one that
opens behind the intro card rather than playing an intro. play_outro — what
"Exit tour" and Esc run — leaves the scrim fully black and clicks locked, and
only play_intro undid either. So leaving the tour early once handed the next
one a black rectangle that ignored every click, for good.

Offscreen, so this needs no display. The assertions are on the spotlight's own
state rather than on pixels: `_locked` is what swallows the click, and `_scrim`
at SCRIM_SHUT is what makes the screen black.

`_pump` sleeps rather than spinning on processEvents(): Qt animations advance on
elapsed wall-clock, and the intro card will not hand over without it. An earlier
version of this file span instead, so the tour was still on the intro card when
exit_tour() ran, exit_tour() returned early, and both tests passed against the
bug they exist to catch — hence `_leave`'s assertion that the way out ran at all.
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


@pytest.fixture
def tour(qapp):
    from ui.simulation import SimulationPage

    page = SimulationPage()
    page.resize(1000, 620)
    page.show()
    qapp.processEvents()
    yield page
    page._finish_exit()
    qapp.processEvents()


def _pump(qapp, seconds: float):
    end = time.time() + seconds
    while time.time() < end:
        qapp.processEvents()
        time.sleep(0.01)


def _enter(page, qapp, chapter="getting_started"):
    """Open the tour and dismiss the opening card the way its CTA does."""
    page.start(chapter)
    _pump(qapp, 0.3)
    if getattr(page, "_intro_active", False):
        page.intro._skip_to_end()
        page.intro._on_cta()
        _pump(qapp, 0.5)
    assert not page._intro_active, "the opening card never handed over"


def _leave(page, qapp):
    """Exit the way the footer button and Esc do, and wait out the fade."""
    page.exit_tour()
    assert page._exiting, "exit_tour() returned early — the tour never left"
    _pump(qapp, 1.2)
    page._finish_exit()
    _pump(qapp, 0.2)


def test_reopening_the_tour_after_leaving_it_is_not_a_black_screen(tour, qapp):
    from ui.simulation.spotlight import SCRIM_OPEN

    _enter(tour, qapp)
    _leave(tour, qapp)
    _enter(tour, qapp)

    assert not tour.spotlight._locked, "clicks are still locked from the way out"
    assert tour.spotlight._scrim == SCRIM_OPEN, "the screen is still blacked out"


def test_a_click_still_advances_the_second_time_through(tour, qapp):
    from PyQt5.QtCore import QEvent, QPointF, Qt
    from PyQt5.QtGui import QMouseEvent

    def click_middle():
        sp = tour.spotlight
        before = tour._idx
        sp.mousePressEvent(QMouseEvent(
            QEvent.MouseButtonPress, QPointF(sp.rect().center()),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        _pump(qapp, 0.2)
        return tour._idx != before

    _enter(tour, qapp)
    assert click_middle(), "the first tour does not respond to a click"

    _leave(tour, qapp)
    _enter(tour, qapp)
    assert click_middle(), "the reopened tour swallows every click"
