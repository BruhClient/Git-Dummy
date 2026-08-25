"""
When clearing a stash fails, the user has to be told why.

The reassurance — "your changes are still safe" — is the half that matters most
to a beginner, and it was the only half there was. `err` was computed inside the
drop branch and then dropped on the floor: `done()` was handed the success text
unconditionally, and the error toast ignored the message argument anyway. So
every failure, whatever caused it, read identically and gave the user nothing to
act on and nothing to report.

Offscreen, so this needs no display.
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from ui.commit_view import CommitViewPage  # noqa: E402


class _StubTracker:
    """`_on_clear_stash` only reads `_path`."""

    def __init__(self, path: str = "."):
        self._path = path


@pytest.fixture
def page(qapp):
    return CommitViewPage()


def test_a_failed_stash_drop_reports_what_went_wrong(page, qapp, monkeypatch):
    from core import ops as git_ops

    monkeypatch.setattr(git_ops, "drop_stash", lambda path, ref: False)
    # Reloading the graph is not what this is about, and a stub tracker would
    # send it at whatever repo the tests happen to be running in.
    monkeypatch.setattr(page, "_start_load", lambda *a, **k: None)

    said = []
    page._stash_done_sig.connect(lambda ok, msg, *_: said.append((ok, msg)))

    page._tracker = _StubTracker()
    page._on_clear_stash("deadbeef", "stash@{0}")

    end = time.time() + 2.0
    while time.time() < end and not said:
        qapp.processEvents()
        time.sleep(0.01)

    assert said, "the drop never reported back"
    ok, msg = said[0]
    assert ok is False
    assert msg and msg != "Stash cleared.", (
        f"a failure was reported as success text: {msg!r}")


def test_the_error_toast_carries_the_reason(page, qapp):
    page._on_clear_stash_done(False, "fatal: log for 'refs/stash' is empty", [], {})
    qapp.processEvents()

    shown = page._toast._msg.text()
    assert "still safe" in shown, "the reassurance was dropped"
    assert "refs/stash" in shown, f"the reason is missing from: {shown!r}"


def test_a_reasonless_failure_still_reads_cleanly(page, qapp):
    """Nothing to add is not a reason to show a dangling blank line."""
    page._on_clear_stash_done(False, "", [], {})
    qapp.processEvents()

    shown = page._toast._msg.text()
    assert "still safe" in shown
    assert not shown.endswith("\n")
    assert "\n" not in shown
