"""
Pull-request review state and diff rendering.

The bug behind these: the panel kept only reviewers whose state was APPROVED and threw
the rest away, so a PR that had been blocked with "changes requested" displayed as
"Ready to merge" with a live Merge button. Getting this wrong doesn't look like a bug
to the user — it looks like permission to merge.
"""
from __future__ import annotations

from ui.panels.pr_panel import _latest_reviews, _patch_lines


def _review(login, state, when, body=""):
    return {
        "user": {"login": login} if login else None,
        "state": state,
        "submitted_at": when,
        "body": body,
    }


# ── Review state ──────────────────────────────────────────────────────────────

def test_keeps_changes_requested():
    """The whole point: a blocking review must survive into the result."""
    out = _latest_reviews([_review("riley", "CHANGES_REQUESTED", "2026-01-01T00:00:00Z")])
    assert [r["state"] for r in out] == ["CHANGES_REQUESTED"]


def test_only_the_latest_review_per_person_counts():
    out = _latest_reviews([
        _review("riley", "CHANGES_REQUESTED", "2026-01-01T00:00:00Z"),
        _review("riley", "APPROVED", "2026-01-02T00:00:00Z"),
    ])
    assert len(out) == 1
    assert out[0]["state"] == "APPROVED", "the later approval supersedes the block"


def test_a_later_block_supersedes_an_earlier_approval():
    out = _latest_reviews([
        _review("riley", "APPROVED", "2026-01-01T00:00:00Z"),
        _review("riley", "CHANGES_REQUESTED", "2026-01-02T00:00:00Z"),
    ])
    assert out[0]["state"] == "CHANGES_REQUESTED"


def test_a_plain_comment_does_not_clear_a_verdict():
    """
    COMMENTED isn't a verdict — GitHub keeps the prior approval in force, and so
    must we, or a chatty reviewer would silently un-approve themselves.
    """
    out = _latest_reviews([
        _review("riley", "APPROVED", "2026-01-01T00:00:00Z"),
        _review("riley", "COMMENTED", "2026-01-02T00:00:00Z"),
    ])
    assert [r["state"] for r in out] == ["APPROVED"]


def test_reviews_from_deleted_accounts_are_skipped():
    """
    GitHub sends "user": null for a review by a since-deleted account. Reading
    ["login"] off that raised TypeError inside the handler and left the whole row
    stuck on "Loading…" forever.
    """
    out = _latest_reviews([
        _review(None, "APPROVED", "2026-01-01T00:00:00Z"),
        _review("riley", "APPROVED", "2026-01-02T00:00:00Z"),
    ])
    assert [r["login"] for r in out] == ["riley"]


def test_several_reviewers_are_all_kept():
    out = _latest_reviews([
        _review("ana", "APPROVED", "2026-01-01T00:00:00Z"),
        _review("riley", "CHANGES_REQUESTED", "2026-01-02T00:00:00Z"),
        _review("sam", "APPROVED", "2026-01-03T00:00:00Z"),
    ])
    assert {r["login"] for r in out} == {"ana", "riley", "sam"}
    assert [r["login"] for r in out] == ["ana", "riley", "sam"], "sorted oldest first"


def test_pending_and_dismissed_states_are_ignored():
    out = _latest_reviews([
        _review("riley", "PENDING", "2026-01-01T00:00:00Z"),
        _review("ana", "DISMISSED", "2026-01-02T00:00:00Z"),
    ])
    assert out == []


def test_survives_malformed_input():
    assert _latest_reviews([]) == []
    assert _latest_reviews(None) == []
    assert _latest_reviews(["not a dict", None, 42]) == []
    assert _latest_reviews([{"state": "APPROVED"}]) == [], "no user, no vote"


def test_missing_timestamps_do_not_crash_the_ordering():
    out = _latest_reviews([
        _review("riley", "APPROVED", None),
        _review("ana", "APPROVED", "2026-01-01T00:00:00Z"),
    ])
    assert len(out) == 2


def test_review_body_is_carried_through():
    out = _latest_reviews([
        _review("riley", "CHANGES_REQUESTED", "2026-01-01T00:00:00Z", "please rename this"),
    ])
    assert out[0]["body"] == "please rename this"


# ── Diff rendering ────────────────────────────────────────────────────────────

# Shaped like GitHub's `files[].patch`, which has no trailing newline — a trailing
# newline would split into one extra empty row.
PATCH = (
    "@@ -1,3 +1,4 @@\n"
    " context line\n"
    "-removed line\n"
    "+added line\n"
    "+another added\n"
    " trailing context"
)


def test_splits_a_patch_into_kinds():
    kinds = [kind for kind, _text, _no in _patch_lines(PATCH)]
    assert kinds == ["context", "context", "removed", "added", "added", "context"]


def test_strips_the_leading_diff_marker():
    rows = _patch_lines(PATCH)
    assert rows[2][1] == "removed line"
    assert rows[3][1] == "added line"
    assert rows[1][1] == "context line"


def test_numbers_lines_against_the_new_file():
    rows = _patch_lines(PATCH)
    numbered = [(kind, no) for kind, _t, no in rows]
    assert numbered[0] == ("context", None), "the @@ header itself has no line number"
    assert numbered[1] == ("context", 1)
    assert numbered[2] == ("removed", None), "removed lines don't exist in the new file"
    assert numbered[3] == ("added", 2)
    assert numbered[4] == ("added", 3)
    assert numbered[5] == ("context", 4)


def test_second_hunk_restarts_numbering_from_its_header():
    rows = _patch_lines(PATCH + "\n@@ -40,2 +50,2 @@\n later")
    assert rows[-1] == ("context", "later", 50)


def test_no_newline_marker_is_dropped():
    rows = _patch_lines("@@ -1 +1 @@\n-old\n+new\n\\ No newline at end of file")
    assert all("No newline" not in text for _k, text, _n in rows)


def test_binary_or_missing_patch_renders_nothing():
    """
    GitHub omits `patch` for binary and very large files. Returning a single blank
    row instead of nothing put an empty line where the "binary file" note belongs.
    """
    assert _patch_lines("") == []
    assert _patch_lines(None) == []
    assert _patch_lines("   \n  ") == []


def test_hunk_header_without_a_count_is_understood():
    rows = _patch_lines("@@ -1 +7 @@\n+solo")
    assert rows[1] == ("added", "solo", 7)
