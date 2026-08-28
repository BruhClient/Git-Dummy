"""
The failure path is where "for people who don't know git" is actually tested.

Every one of these strings reached a user verbatim at some point in this app's
history: "repo_missing" as a toast, a rejected push reported as a wifi problem, an
expired token reported as a wifi problem. The rules that stop that now live in one
Qt-free module, so they can be checked here without a display, a repo, or a network.

The three rules each group below is defending:

1. A sentinel is never shown as itself.
2. A classified failure says what to do next, not just what went wrong.
3. An *un*classified failure is never given a cause it didn't have — git's own
   words go through instead of a confident guess.
"""

from __future__ import annotations

import pytest

from core.error_messages import (
    DETAIL_LIMIT,
    DETAIL_PREFIX,
    REPO_MISSING_MSG,
    friendly_error,
)
from core.ops import REPO_MISSING


# ── 1. Sentinels ──────────────────────────────────────────────────────────────

def test_the_missing_folder_sentinel_becomes_prose():
    msg = friendly_error(REPO_MISSING, "some fallback")

    assert msg == REPO_MISSING_MSG
    assert REPO_MISSING not in msg
    assert "_" not in msg, "a sentinel leaked into user-facing copy"
    assert "folder" in msg.lower()


def test_a_missing_folder_is_not_read_as_a_timeout():
    """
    Order-dependent, and the order is the point: folded into "timed_out" this sends
    someone to check their internet for a problem that is on their disk.
    """
    assert friendly_error(REPO_MISSING, "fb") != friendly_error("timed_out", "fb")


def test_the_timeout_sentinel_becomes_prose():
    assert friendly_error("timed_out", "some fallback") == "Timed out."


# ── 2. Classified failures ────────────────────────────────────────────────────

# (raw git text, a word the answer has to contain)
_CLASSIFIED = [
    ("! [rejected] main -> main (non-fast-forward)",              "sync"),
    ("hint: Updates were rejected because the remote contains work", "sync"),
    ("fatal: Authentication failed for 'https://github.com/a/b'",  "token"),
    ("fatal: could not read Username for 'https://github.com'",    "token"),
    ("remote: Invalid username or password.",                      "token"),
    ("refusing to allow an OAuth App to create or update workflow", "workflow"),
    ("remote: Permission to a/b.git denied to someone",            "access"),
    ("remote: error: GH006: Protected branch update failed",       "protected"),
    ("fatal: repository 'https://github.com/a/b.git/' not found",  "exist"),
    ("fatal: detected dubious ownership in repository at 'C:/x'",  "folder"),
    ("fatal: refusing to merge unrelated histories",               "history"),
    ("error: Your local changes to the following files would be overwritten by merge",
                                                                   "save"),
    ("fatal: Unable to create '.git/index.lock': File exists.",    "running"),
    ("fatal: unable to access 'https://github.com/': Could not resolve host",
                                                                   "internet"),
]


@pytest.mark.parametrize("raw, expected_word", _CLASSIFIED)
def test_a_known_failure_is_explained_in_plain_language(raw, expected_word):
    msg = friendly_error(raw, "SHOULD NOT BE USED")

    assert msg != "SHOULD NOT BE USED", "this failure fell through to the catch-all"
    assert expected_word in msg.lower(), f"{msg!r} never mentions {expected_word!r}"
    # A classified message is an answer, so it doesn't also carry the raw text.
    assert DETAIL_PREFIX not in msg


@pytest.mark.parametrize("raw, _word", _CLASSIFIED)
def test_no_classified_message_speaks_git(raw, _word):
    """
    The whole point is not to hand git's vocabulary to someone who came here to avoid
    it. These are the terms that were reaching users before this module existed.
    """
    jargon = ("non-fast-forward", "fatal:", "refspec", "HEAD", "origin/",
              "stderr", "rev-parse", "index.lock", "GH006")
    msg = friendly_error(raw, "fb")

    leaked = [term for term in jargon if term in msg]
    assert not leaked, f"{msg!r} still says {leaked}"


def test_a_rejected_push_points_at_the_button_that_fixes_it():
    """Naming the on-screen control is the difference between an explanation and an
    instruction someone can follow."""
    msg = friendly_error("! [rejected] main -> main (fetch first)", "fb")

    assert "Sync with remote" in msg


def test_the_workflow_case_wins_over_the_generic_permission_one():
    """
    A workflow rejection also contains "refusing to allow", and the generic answer
    ("tick the repo box") is one the user has already done — it would send them round
    a loop that cannot fix this.
    """
    raw = "refusing to allow an OAuth App to create or update workflow without workflow scope"

    assert "workflow" in friendly_error(raw, "fb").lower()
    assert "'repo' box" not in friendly_error(raw, "fb")


# ── 3. Unclassified failures ──────────────────────────────────────────────────

def test_an_unknown_failure_keeps_what_git_said():
    msg = friendly_error("fatal: bad object HEAD@{9}", "Couldn't rewind.")

    assert msg.startswith("Couldn't rewind.")
    assert DETAIL_PREFIX in msg
    assert "fatal: bad object HEAD@{9}" in msg


def test_an_unknown_failure_is_not_given_a_cause_it_never_had():
    """The bug this module exists to prevent: every unclassified failure reported as
    a connection problem, which is how a dropped auth header cost a debugging session
    instead of a glance at the toast."""
    msg = friendly_error("error: something nobody has seen before", "Couldn't do it.")

    assert "internet" not in msg.lower()
    assert "connection" not in msg.lower()


def test_a_silent_failure_reads_cleanly():
    """Nothing to add is not a reason to show a dangling label or blank line."""
    msg = friendly_error("", "Couldn't do it.")

    assert msg == "Couldn't do it."
    assert DETAIL_PREFIX not in msg
    assert not msg.endswith("\n")


def test_git_is_not_allowed_to_flood_the_toast():
    """A rejected push prints a whole table; a toast is not the place for all of it."""
    msg = friendly_error("error: " + "x" * 5000, "Couldn't do it.")

    assert len(msg) < 400
    assert msg.startswith("Couldn't do it.")


def test_detail_can_be_switched_off_for_uninvited_failures():
    """Background sync speaks without being asked, so it gets the sentence only."""
    msg = friendly_error("fatal: bad object", "Auto-pull failed.", detail=False)

    assert msg == "Auto-pull failed."


# ── Prose core/ops already wrote ──────────────────────────────────────────────

@pytest.mark.parametrize("written", [
    "You're not on a branch right now.",
    "This project isn't connected to GitHub.",
    "Nothing new to commit — changes already in branch.",
    "Could not apply all file decisions — merge aborted.",
])
def test_copy_the_ops_layer_already_wrote_reaches_the_user_as_written(written):
    """
    Several ops answer with copy already aimed at this audience. Passing it through
    the table risks trading a specific message for a generic one, and passing it
    through the catch-all attributes our own words to git.
    """
    msg = friendly_error(written, "a much vaguer fallback")

    assert msg == written
    assert DETAIL_PREFIX not in msg


def test_git_output_that_happens_to_look_like_a_sentence_is_still_git_output():
    msg = friendly_error("Fatal: Something went badly wrong.", "Couldn't do it.")

    assert msg.startswith("Couldn't do it.")
    assert DETAIL_PREFIX in msg


# ── Contract the callers rely on ──────────────────────────────────────────────

def test_no_message_is_longer_than_a_toast_can_hold():
    from core.error_messages import _PATTERNS, _SENTINELS

    for msg in list(_SENTINELS.values()) + [m for _needles, m in _PATTERNS]:
        assert len(msg) <= DETAIL_LIMIT + 100, f"too long for a toast: {msg!r}"
        assert msg[0].isupper() and msg.rstrip()[-1] in ".!?", (
            f"not a finished sentence: {msg!r}")


# -- The diverged pull -------------------------------------------------------

@pytest.mark.parametrize("err", [
    # What `git pull --ff-only` actually prints on a diverged branch. The needle
    # used to be "diverge", which is not a substring of "Diverging", so this
    # exact text — the one failure the rule exists for — reached the user as a
    # wall of git hints.
    ("From https://github.com/o/r" + chr(10) +
     " * branch            main       -> FETCH_HEAD" + chr(10) +
     "hint: Diverging branches can't be fast-forwarded, you need to either:" + chr(10) +
     "hint:	git merge --no-ff" + chr(10) +
     "fatal: Not possible to fast-forward, aborting."),
    # Older git, and any git with advice.diverging off: no hint block at all.
    "fatal: Not possible to fast-forward, aborting.",
    # The phrasing that did match before, which must keep matching.
    "error: Your local changes would be lost; branches have diverged.",
])
def test_a_pull_onto_a_branch_that_moved_on_both_sides_names_sync(err):
    """
    Pull is offered when the app believes the branch is only behind. It can be
    diverged by the time the click lands — someone pushed in between, or the
    graph was drawn before the last fetch. The answer is the Sync button that is
    already in the panel, so say so.
    """
    msg = friendly_error(err, "Couldn't pull the latest changes.")

    assert "Sync with remote" in msg
    assert DETAIL_PREFIX not in msg
    for jargon in ("fast-forward", "hint:", "rebase", "FETCH_HEAD"):
        assert jargon not in msg

