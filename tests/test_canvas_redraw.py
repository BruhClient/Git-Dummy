"""
What the canvas draws after an action, and what "dimmed" is allowed to mean.

Two things are pinned here.

**Rotating the graph.** `_set_orientation` passed `remote_tip_shas=` to
`SpatialCanvas.load_graph`, which has no such parameter. Every rotate raised
TypeError inside the slot: PyQt prints the traceback and carries on, so there was no
crash dialog and no toast — the graph simply stayed in the old orientation while the
new one was written to settings and applied on the next project load. A silent
no-op with a delayed side effect is close to unreportable, so it gets a test.

**Dimming.** Dimming has exactly one meaning in this app: GitHub has snapshots this
copy does not. It is the "behind" signal, and the panel pairs it with Pull. Any
other reason for a commit to go faint is a bug, because the user is being told to
pull something that is already here. Restore Previous Snapshot commits *forward* —
it adds a snapshot whose content matches an older one — so nothing it does can leave
the branch behind, and nothing it touches may fade.
"""
from __future__ import annotations

import time

import pytest

from conftest import commit_file, run_git
from ui.canvas import ORIENT_LR, ORIENT_TB
from ui.commit_view import CommitViewPage


@pytest.fixture
def page(qapp, monkeypatch):
    p = CommitViewPage()
    # The network and the 30-second poll are not what these tests are about; the
    # repo fixtures use a local bare remote, so nothing here needs either.
    monkeypatch.setattr(p, "_load_collaborators", lambda *a, **k: None)
    monkeypatch.setattr(p, "_start_visibility_check", lambda *a, **k: None)
    monkeypatch.setattr(p, "_poll_remote", lambda *a, **k: None)
    yield p
    # `reset()` and not `_stop_all_threads()`: these tests drive the real
    # `load_repo`, which starts the 30-second poll, the 2-second uncommitted
    # poll and a filesystem watcher on .git. `_stop_all_threads` stops none of
    # those, and they go on firing against a tmp repo pytest has already
    # deleted. Left running they take the whole suite down at around the
    # hundredth test with no traceback.
    p.reset()
    for thread, _worker in list(p._inflight):
        thread.wait(5000)
    qapp.processEvents()
    p.deleteLater()
    qapp.processEvents()


def _pump(qapp, cond, timeout_s: float = 25.0) -> bool:
    """Drive the event loop until `cond` holds. The graph load is a real QThread."""
    deadline = time.monotonic() + timeout_s
    while not cond() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    return bool(cond())


@pytest.fixture
def loaded(page, qapp, repo_with_remote):
    """A page showing a four-snapshot project that is level with its remote."""
    local, _bare = repo_with_remote
    for i in range(2, 5):
        commit_file(local, "f%d.txt" % i, "v%d" % i, "add f%d" % i)
    run_git(local, "push", "-q", "origin", "main")
    page.load_repo(local)
    assert _pump(qapp, lambda: bool(page._commits)), "the graph never finished loading"
    return page, local


# -- Rotating the graph -------------------------------------------------------

def test_rotating_the_graph_redraws_it(loaded, qapp):
    """
    The assertion is on the *canvas*, not on `page._orientation`. The page attribute
    was set before the failing call and stayed correct throughout the bug, which is
    precisely why the bug was invisible: every piece of state agreed on the new
    orientation except the one thing the user can see.
    """
    page, _local = loaded
    assert page._canvas._orientation == ORIENT_LR

    page._set_orientation(ORIENT_TB)

    assert page._canvas._orientation == ORIENT_TB
    assert page._canvas._nodes, "the rotate left the scene empty"


def test_rotating_keeps_the_markers_the_last_load_worked_out(loaded, qapp):
    """
    The broken call also omitted `local_tip_shas` and `stash_shas`. Fixing the
    TypeError by deleting the bad keyword would have swapped a visible no-op for a
    subtler one — the hollow ring marking the branch tip, and the stash markers,
    would have quietly gone missing on rotate and come back on the next reload.
    """
    page, _local = loaded
    tips_before = set(page._canvas._local_tip_shas_c)
    assert tips_before, "fixture is not exercising anything"

    page._set_orientation(ORIENT_TB)

    assert set(page._canvas._local_tip_shas_c) == tips_before


# -- What dimming is allowed to mean ------------------------------------------

def test_restoring_the_previous_snapshot_dims_nothing(loaded, qapp):
    page, local = loaded
    assert page._canvas._future_shas == set(), "fixture is not level with its remote"
    tip = run_git(local, "rev-parse", "HEAD").stdout.strip()
    parent = run_git(local, "rev-parse", "HEAD~1").stdout.strip()
    before = len(page._commits)

    page._on_soft_revert("main", tip, parent)
    assert _pump(qapp, lambda: len(page._commits or []) != before), "no reload"

    faded = [c.message.splitlines()[0] for c in page._commits
             if c.sha in page._canvas._future_shas]
    assert faded == [], (
        "Restore Previous Snapshot faded %s. Dimming says GitHub has snapshots you "
        "do not, and the restore just added one that GitHub has not seen yet — the "
        "branch is ahead, not behind." % faded)


def test_a_branch_that_is_actually_behind_still_dims(page, qapp, repo_with_remote,
                                                     teammate):
    """
    The control for the test above. Without it, deleting the dimming code outright
    would pass, and the app would lose the only signal that says "there is something
    here to pull".
    """
    local, bare = repo_with_remote
    mate = teammate(bare)
    commit_file(mate, "theirs.txt", "from riley", "riley's snapshot")
    run_git(mate, "push", "-q")
    run_git(local, "fetch", "-q", "origin")

    page.load_repo(local)
    assert _pump(qapp, lambda: bool(page._commits)), "the graph never finished loading"

    faded = [c.message.splitlines()[0] for c in page._commits
             if c.sha in page._canvas._future_shas]
    assert faded == ["riley's snapshot"], faded
