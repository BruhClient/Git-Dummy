"""
Every action button explains itself before it is pressed.

The detail panel is where an irreversible thing happens: the two buttons that
undo your last snapshot sit one above the other, share a shape, and differ only
in that one of them deletes history. They used to be "Hard Revert" and "Soft
Revert" — git vocabulary, and inverted: in git, revert is the *safe*
operation. Nine of these buttons also shipped with no help text at all.

These tests are about the copy, not the widget. They check the three things that
would actually hurt someone: a button with nothing to say, a destructive button
that does not admit it, and a tip that git wrote.

Offscreen, so no display is needed.
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from PyQt5.QtWidgets import QWidget  # noqa: E402


@pytest.fixture
def panel(qapp):
    from ui.panels.detail_panel import DetailPanel

    host = QWidget()
    host.resize(1200, 800)
    p = DetailPanel(host)
    yield p
    host.deleteLater()


# Attribute name -> the label the user reads on it.
_ACTION_BUTTONS = [
    ("_goto_btn",          "Go to this snapshot"),
    ("_branch_btn",        "Create new branch"),
    ("_push_btn",          "Upload"),
    ("_pull_btn",          "Pull latest"),
    ("_sync_btn",          "Sync with remote"),
    ("_save_stash_btn",    "Save Changes"),
    ("_clear_stash_btn",   "Clear Changes"),
    ("_hard_revert_btn",   "Delete Snapshot"),
    ("_soft_revert_btn",   "Restore Previous Snapshot"),
    ("_merge_btn",         "Merge into…"),
    ("_delete_branch_btn", "Delete Branch"),
    ("_work_branch_btn",   "Work on This Branch"),
]


# — 1. Nothing is unexplained -----------------------------------------------

@pytest.mark.parametrize("attr, label", _ACTION_BUTTONS)
def test_the_table_above_still_matches_the_buttons(panel, attr, label):
    """
    Keeps the rest of this file honest. Every message here names a control by
    the label a user reads, so once a button is renamed and the table is not,
    the failures all start pointing at a control that no longer exists —
    which is exactly what Hard/Soft Revert becoming Delete Snapshot and
    Restore Previous Snapshot would have done.
    """
    assert getattr(panel, attr).text() == label


@pytest.mark.parametrize("attr, label", _ACTION_BUTTONS)
def test_every_action_button_has_help_text(panel, attr, label):
    # set_push_state drives the Upload/Open Pull Request pair, which chooses its
    # tip from the label; the rest are set once.
    panel.set_push_state(True, "main")

    tip = getattr(panel, attr).toolTip()

    assert tip, f"{label!r} has no tooltip"
    assert len(tip) > 25, f"{label!r} has a tooltip that only restates it: {tip!r}"
    assert tip[0].isupper() and tip.rstrip()[-1] in ".!?", (
        f"{label!r} tooltip is not a finished sentence: {tip!r}")


@pytest.mark.parametrize("attr, label", _ACTION_BUTTONS)
def test_no_tooltip_speaks_git(panel, attr, label):
    """
    The audience for this app is people who do not know these words. A tip that
    explains "Sync with remote" as "merge remote into local and create a merge
    commit" — which is what this one used to say — has explained nothing.
    """
    panel.set_push_state(True, "main")
    jargon = ("commit", "merge commit", "remote", "HEAD", "origin",
              "stash", "checkout", "diverge", "repo", "push", "fetch")
    tip = getattr(panel, attr).toolTip().lower()

    leaked = [w for w in jargon if w in tip]
    assert not leaked, f"{label!r} tooltip still says {leaked}: {tip!r}"


# — 2. Destructive buttons admit it -----------------------------------------

@pytest.mark.parametrize("attr, label", [
    ("_clear_stash_btn",   "Clear Changes"),
    ("_hard_revert_btn",   "Delete Snapshot"),
    ("_delete_branch_btn", "Delete Branch"),
])
def test_a_button_that_destroys_work_says_so_before_it_is_pressed(panel, attr, label):
    """
    There is a confirm dialog behind each of these, but a dialog is read after
    the decision to click. The warning has to be available before it.
    """
    tip = getattr(panel, attr).toolTip().lower()

    assert ("cannot be undone" in tip or "lost" in tip or "throw away" in tip), (
        f"{label!r} destroys work without warning: {tip!r}")


def test_the_two_reverts_do_not_read_alike(panel):
    """
    The pair this whole file exists for: same shape, adjacent, one word apart,
    and only one of them is recoverable.
    """
    hard = panel._hard_revert_btn.toolTip()
    soft = panel._soft_revert_btn.toolTip()

    assert hard != soft
    assert "cannot be undone" in hard.lower()
    assert "cannot be undone" not in soft.lower(), (
        "Restore keeps the history — saying otherwise scares people off the "
        "safe option and towards the destructive one")


# — 3. Tips that have to track a changing button ----------------------------

def test_the_hard_revert_tip_survives_the_protection_check(panel):
    """
    The regression this guards: _apply_hard_revert_protection rewrote this
    tooltip on every refresh and cleared it to "" whenever the branch was not
    protected — which is the ordinary case. A tip set once in the constructor
    would be wiped by the first state update, silently, on the single most
    dangerous button in the panel.
    """
    panel._apply_hard_revert_protection()

    assert panel._hard_revert_btn.toolTip(), "the protection check wiped the tooltip"
    assert "cannot be undone" in panel._hard_revert_btn.toolTip().lower()


def test_a_protected_branch_explains_why_hard_revert_is_off(panel, qapp):
    # _apply_hard_revert_protection only acts on a *visible* button, so the panel
    # has to be on screen for this path to run at all.
    panel.parent().show()
    panel.show()
    qapp.processEvents()
    panel._current_action_branch = "main"
    panel._hard_revert_btn.show()
    panel.set_branch_protection("main")

    assert not panel._hard_revert_btn.isEnabled()
    assert "protected" in panel._hard_revert_btn.toolTip().lower()


def test_the_upload_button_retips_when_it_becomes_a_pull_request(panel):
    """The label changes on a protected branch, so the explanation has to."""
    panel.set_push_state(True, "main")
    plain = panel._push_btn.toolTip()

    # set_push_state takes an is_protected argument that it drops on the floor and
    # no caller passes; set_branch_protection is the live path (commit_view.py).
    panel.set_branch_protection("main")
    protected = panel._push_btn.toolTip()

    assert panel._push_btn.text() == "Open Pull Request"
    assert protected != plain
    assert "review" in protected.lower()


def test_you_are_here_does_not_still_offer_to_take_you_there(panel):
    """
    The button flips to a disabled "You are here"; a tip left saying "put your
    files back" describes an action that is no longer on offer.
    """
    panel._current_sha = "abc123"
    panel._head_sha = "abc123"
    panel._refresh_goto_btn()
    here = panel._goto_btn.toolTip()

    panel._head_sha = "def456"
    panel._refresh_goto_btn()
    elsewhere = panel._goto_btn.toolTip()

    assert panel._goto_btn.text() == "Go to this snapshot"
    assert here != elsewhere
    assert "already" in here.lower()
