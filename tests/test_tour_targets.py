"""
Every highlighted control in the tour has to be clickable.

The whole premise is "click the real thing and watch it react", so a step whose
hole lands on a control that a click never reaches is broken even though it
looks right — no hover, no press, no response.

`_forward_to` was only ever set by set_step, which runs once per step. A target
that was not on screen at that instant — a card just created, a panel mid-slide,
a row still being laid out — resolved to nothing, and the tracking timer that
found it afterwards moved the hole without ever re-taking the click target.

So the assertion is: wherever there is a hole, there is something to click.
Offscreen, so this needs no display. `_pump` sleeps rather than spinning on
processEvents(): the hole glides and the panels slide on elapsed wall-clock, and
the late-resolving targets this test exists for are exactly the ones that are
still moving when the step begins.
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


def test_every_highlighted_control_can_be_clicked(tour, qapp):
    tour.start("getting_started")
    _pump(qapp, 0.3)
    if tour._intro_active:
        tour.intro._skip_to_end()
        tour.intro._on_cta()
        _pump(qapp, 0.5)
    assert not tour._intro_active, "the opening card never handed over"

    total = len(tour._steps)
    assert total > 10, f"the tour is unexpectedly short ({total} steps)"

    dead = []
    seen = 0
    while tour._steps and not tour._finale_active:
        # A human pace: long enough for a panel to finish sliding and for the
        # tracking timer (80 ms) to run several times.
        _pump(qapp, 0.35)
        idx, sp = tour._idx, tour.spotlight
        if not sp._hole.isNull() and sp._forward_to is None:
            dead.append(f"step {idx + 1}/{total} — {tour._steps[idx].title!r}")
        seen += 1
        if seen > total + 2:
            pytest.fail("the tour never reached its end")
        tour._skip()

    assert seen >= total, f"only walked {seen} of {total} steps"
    assert not dead, "highlighted but not clickable:\n  " + "\n  ".join(dead)
