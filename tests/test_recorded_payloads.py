"""
Replay real GitHub payloads through the parsers, offline.

The JSON under `tests/fixtures/github/` was captured from api.github.com by the live
suite (`tests/live/`, `-m live`) and scrubbed down to the fields the app reads. That
makes these the only tests in the offline suite whose inputs are *evidence* rather
than something someone imagined: everywhere else the same person wrote both the fake
response and the assertion about it, so the pair can be self-consistently wrong.

These run with no token and no network. Re-record with:

    GITDUMMY_LIVE_TOKEN=... GITDUMMY_RECORD=1 python -m pytest tests/live -m live
"""
from __future__ import annotations

import copy
import json
import os

import pytest

from ui.panels.pr_panel import _latest_reviews, _patch_lines, _pr_state

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "github")


def load(name: str):
    path = os.path.join(FIXTURES, f"{name}.json")
    if not os.path.isfile(path):
        pytest.skip(f"{name}.json not recorded yet — run the live suite with "
                    f"GITDUMMY_RECORD=1")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ── PR state ──────────────────────────────────────────────────────────────────

def test_every_recorded_pull_request_classifies():
    prs = load("pr_list")
    assert prs, "the recording is empty"
    for pr in prs:
        assert _pr_state(pr) in {"open", "closed", "merged"}


def test_a_real_merged_pull_request_is_not_reported_as_closed():
    """
    GitHub sends `state: "closed"` for a merged PR and distinguishes it only by
    `merged_at`. Getting this backwards would relabel every merged request in the
    inbox — exactly the sort of thing a hand-written fixture can hide.
    """
    pr = load("pr_detail_merged")
    assert pr["state"] == "closed", "the recording is not of a merged PR"
    assert pr["merged_at"]
    assert _pr_state(pr) == "merged"


# ── reviews ───────────────────────────────────────────────────────────────────

def test_a_real_review_payload_still_parses():
    reviews = load("pr_reviews")
    assert reviews
    for rev in reviews:
        assert isinstance(rev.get("user"), dict), "user is not a nested object"
        assert rev["user"].get("login")
        assert rev.get("state")
        assert rev.get("submitted_at")


def test_a_plain_comment_review_is_not_a_verdict():
    """Matches how github.com decides whether a request is blocked."""
    assert _latest_reviews(load("pr_reviews")) == []


def test_the_hand_written_mocks_match_the_real_shape():
    """
    Guards the *other* seventeen tests.

    `test_pr_review_logic.py` builds reviews as
    `{"user": {"login": ...}, "state": ..., "submitted_at": ..., "body": ...}`.
    If GitHub ever renames or re-nests one of those, this fails here — in one place —
    instead of leaving seventeen green tests asserting against a shape that no longer
    exists.
    """
    real = load("pr_reviews")[0]
    assert set(real) >= {"user", "state", "submitted_at", "body"}, (
        f"a real review no longer carries the fields the mocks use; "
        f"it has {sorted(real)}"
    )


# ── patches ───────────────────────────────────────────────────────────────────

def test_a_real_patch_parses_into_renderable_lines():
    files = load("pr_files")
    assert files
    for f in files:
        lines = _patch_lines(f["patch"])
        assert lines, f"{f['filename']} produced no diff lines"
        assert lines[0][0] == "context", "the @@ header should come through as context"
        assert any(kind == "added" for kind, _t, _n in lines)


def test_line_numbers_start_where_the_hunk_header_says():
    files = load("pr_files")
    added = [(k, t, n) for k, t, n in _patch_lines(files[0]["patch"]) if k == "added"]
    assert added and added[0][2] == 1


def test_inline_comments_keep_the_anchor_the_panel_needs():
    for c in load("pr_inline_comments"):
        assert c.get("path"), "an inline comment with no file to attach to"
        assert c.get("line") or c.get("diff_hunk")


def test_issue_comments_have_no_file_anchor():
    """The panel tells the two kinds apart by exactly this."""
    for c in load("pr_issue_comments"):
        assert c.get("path") is None


def test_a_windows_file_does_not_leave_stray_carriage_returns():
    """
    Regression for the one defect the live pass turned up.

    `_patch_lines` used to split on "\\n" alone, so every line of a CRLF file's diff
    kept its trailing "\\r" and Qt drew it as a stray glyph — a QLabel measured 102px
    against 85px for the same visible text. That is the *default* case for this app's
    Windows audience, so it was not an edge case anyone would fail to hit.

    The payload replayed here came from GitHub, which is what makes this meaningful:
    a hand-written fixture would only have contained a "\\r" if someone already
    suspected the bug.
    """
    lines = _patch_lines(load("crlf_patch")[0]["patch"])

    assert lines, "the recording produced no diff lines"
    assert not any("\r" in text for _kind, text, _n in lines), (
        "a carriage return survived into the rendered diff text"
    )
    # The content itself must still be intact — stripping too much would be a
    # different bug wearing the same green tick.
    assert [t for k, t, _n in lines if k == "added"] == ["alpha", "beta"]


def test_stripping_carriage_returns_does_not_disturb_line_numbers():
    """
    The \\r sits at the end of the line, so removing it must not shift the numbering
    that comes from the @@ header — the anchor inline comments attach to.
    """
    lines = _patch_lines(load("crlf_patch")[0]["patch"])
    added = [(t, n) for k, t, n in lines if k == "added"]
    assert added == [("alpha", 1), ("beta", 2)]


def test_a_lone_carriage_return_inside_a_line_is_left_alone():
    """
    Only the line *terminator* is an artifact. A \\r in the middle of a line is real
    content, and silently deleting it would corrupt the diff the user is reading.
    """
    lines = _patch_lines("@@ -0,0 +1 @@\n+before\rafter\r")
    assert [t for k, t, _n in lines if k == "added"] == ["before\rafter"]


# ── the recordings have to be load-bearing ────────────────────────────────────

def test_these_tests_would_notice_a_broken_payload():
    """
    Proof that the replay above is not vacuous.

    A fixture-driven test that passes no matter what the fixture contains is not a
    regression net, it is decoration. This mutates a recorded review the way a real
    API change would and checks the parser's answer actually moves.
    """
    reviews = load("pr_reviews")

    renamed = copy.deepcopy(reviews)
    for rev in renamed:
        rev["reviewer"] = rev.pop("user")          # as if GitHub renamed the field
    assert _latest_reviews(renamed) == [], "a renamed author field went unnoticed"

    approved = copy.deepcopy(reviews)
    for rev in approved:
        rev["state"] = "APPROVED"
    assert len(_latest_reviews(approved)) == len(reviews), (
        "changing the verdict changed nothing — the parser is ignoring the payload"
    )
