"""
Opening the tour twice must not strand the user inside it.

`_start_first_run_tour` opens the tour on a 500 ms timer, so a new user who
presses `?` on the Projects page inside that window reaches `_open_simulation`
twice. The second call recorded the page it was leaving — by then the tour page
itself — as the one to return to, so "Exit tour" went straight back into the
tour. A second Esc got out, but only because `_sim_return` was None by then.

`App._open_simulation` reads four attributes and nothing else, so it is exercised
here against a stand-in for the stack rather than by building the whole app,
which would construct the auth layer and touch the user's real saved accounts.
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class _FakeSim:
    def __init__(self):
        self.started = []

    def start(self, chapter):
        self.started.append(chapter)


class _FakeStack:
    """Stands in for the QStackedWidget App inherits from."""

    def __init__(self):
        self._sim_page = _FakeSim()
        self._sim_return = None
        self._current = "the projects page"

    def currentWidget(self):
        return self._current

    def setCurrentWidget(self, w):
        self._current = w


def _open(stack, chapter="getting_started"):
    from main import App

    App._open_simulation(stack, chapter)


def test_opening_the_tour_twice_still_returns_to_where_you_came_from():
    stack = _FakeStack()

    _open(stack)                       # the ? button
    _open(stack)                       # the first-run timer, 500 ms later

    assert stack._sim_return == "the projects page", (
        f"leaving the tour would go to {stack._sim_return!r}")
    assert stack._sim_return is not stack._sim_page


def test_a_second_open_still_honours_the_chapter_asked_for():
    stack = _FakeStack()

    _open(stack, "getting_started")
    _open(stack, "teamwork")

    assert stack._sim_page.started == ["getting_started", "teamwork"]
