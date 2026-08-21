"""
Conflict parsing and resolution — the highest-stakes pure logic in the project.

A parser that mis-reads a conflict doesn't fail loudly; it writes a file that looks
plausible and quietly drops one side of someone's work.
"""
from __future__ import annotations

import os

from core.ops import (
    parse_conflict_hunks, rebuild_resolved, write_resolved_file,
    parse_conflict_markers, get_conflict_hunks, get_conflict_files,
    merge_branch,
)

from conftest import run_git, commit_file


def _lines(text: str) -> list:
    return text.splitlines(keepends=True)


LF_CONFLICT = (
    "top\n"
    "<<<<<<< HEAD\n"
    "mine one\n"
    "mine two\n"
    "=======\n"
    "theirs one\n"
    ">>>>>>> feature\n"
    "bottom\n"
)

CRLF_CONFLICT = LF_CONFLICT.replace("\n", "\r\n")


# ── Parsing ───────────────────────────────────────────────────────────────────

def test_parses_lf_conflict():
    hunks, full = parse_conflict_hunks(_lines(LF_CONFLICT))
    assert len(hunks) == 1
    assert hunks[0]["ours"] == ["mine one", "mine two"]
    assert hunks[0]["theirs"] == ["theirs one"]
    assert full[0] == "top"
    assert full[hunks[0]["marker_start"]].startswith("<<<<<<<")
    assert full[hunks[0]["marker_end"]].startswith(">>>>>>>")


def test_parses_crlf_conflict_identically():
    """
    Regression: a `\\n`-only strip leaves "=======\\r", which never matches the
    separator, so the parser never switches to the "theirs" side and swallows the
    entire rest of the file into "ours". The resolution then silently deletes the
    incoming half of a merge.
    """
    hunks, full = parse_conflict_hunks(_lines(CRLF_CONFLICT))
    assert len(hunks) == 1
    assert hunks[0]["ours"] == ["mine one", "mine two"]
    assert hunks[0]["theirs"] == ["theirs one"]
    assert not any(line.endswith("\r") for line in full)


def test_crlf_and_lf_produce_the_same_hunks():
    lf, _ = parse_conflict_hunks(_lines(LF_CONFLICT))
    crlf, _ = parse_conflict_hunks(_lines(CRLF_CONFLICT))
    assert lf == crlf


def test_parses_multiple_hunks():
    text = LF_CONFLICT + "middle\n" + LF_CONFLICT
    hunks, _full = parse_conflict_hunks(_lines(text))
    assert len(hunks) == 2
    assert hunks[1]["marker_start"] > hunks[0]["marker_end"]


def test_drops_diff3_base_section():
    text = (
        "<<<<<<< HEAD\n" "mine\n"
        "||||||| base\n" "original\n"
        "=======\n" "theirs\n"
        ">>>>>>> feature\n"
    )
    hunks, _ = parse_conflict_hunks(_lines(text))
    assert hunks[0]["ours"] == ["mine"]
    assert hunks[0]["theirs"] == ["theirs"]
    assert "original" not in hunks[0]["ours"] + hunks[0]["theirs"]


def test_unterminated_hunk_is_still_reported():
    """A truncated file must not read as "no conflicts here"."""
    text = "<<<<<<< HEAD\n" "mine\n" "=======\n" "theirs\n"
    hunks, _ = parse_conflict_hunks(_lines(text))
    assert len(hunks) == 1
    assert hunks[0]["theirs"] == ["theirs"]


def test_clean_file_has_no_hunks():
    hunks, full = parse_conflict_hunks(_lines("just\nsome\nlines\n"))
    assert hunks == []
    assert full == ["just", "some", "lines"]


def test_line_numbers_point_at_the_content():
    hunks, full = parse_conflict_hunks(_lines(LF_CONFLICT))
    h = hunks[0]
    # ours_start / theirs_start are 1-based line numbers in the file
    assert full[h["ours_start"] - 1] == "mine one"
    assert full[h["theirs_start"] - 1] == "theirs one"


def test_parse_conflict_markers_returns_first_hunk():
    ours, ours_start, theirs, theirs_start = parse_conflict_markers(_lines(LF_CONFLICT))
    assert ours == ["mine one", "mine two"]
    assert theirs == ["theirs one"]
    assert ours_start >= 1 and theirs_start >= 1


# ── Rebuilding ────────────────────────────────────────────────────────────────

def test_rebuild_defaults_to_ours():
    hunks, full = parse_conflict_hunks(_lines(LF_CONFLICT))
    out = rebuild_resolved(full, hunks, {})
    assert out == "top\nmine one\nmine two\nbottom\n"


def test_rebuild_takes_theirs():
    hunks, full = parse_conflict_hunks(_lines(LF_CONFLICT))
    out = rebuild_resolved(full, hunks, {0: "theirs one"})
    assert out == "top\ntheirs one\nbottom\n"


def test_rebuild_can_keep_both():
    hunks, full = parse_conflict_hunks(_lines(LF_CONFLICT))
    out = rebuild_resolved(full, hunks, {0: "mine one\nmine two\ntheirs one"})
    assert out == "top\nmine one\nmine two\ntheirs one\nbottom\n"


def test_rebuild_empty_choice_deletes_the_region():
    hunks, full = parse_conflict_hunks(_lines(LF_CONFLICT))
    out = rebuild_resolved(full, hunks, {0: ""})
    assert out == "top\nbottom\n"


def test_rebuild_leaves_no_markers_behind():
    hunks, full = parse_conflict_hunks(_lines(CRLF_CONFLICT))
    out = rebuild_resolved(full, hunks, {0: "resolved"})
    for marker in ("<<<<<<<", "=======", ">>>>>>>"):
        assert marker not in out


def test_rebuild_applies_multiple_hunks_back_to_front():
    """Offsets from an earlier replacement must not shift the later one."""
    text = LF_CONFLICT + "middle\n" + LF_CONFLICT
    hunks, full = parse_conflict_hunks(_lines(text))
    out = rebuild_resolved(full, hunks, {0: "A", 1: "B"})
    assert out == "top\nA\nbottom\nmiddle\ntop\nB\nbottom\n"


def test_rebuild_respects_eof_newline_flag():
    hunks, full = parse_conflict_hunks(_lines(LF_CONFLICT))
    assert rebuild_resolved(full, hunks, {}, eof_newline=False).endswith("bottom")


# ── Writing back ──────────────────────────────────────────────────────────────

def test_write_resolved_preserves_crlf(tmp_repo):
    """
    Resolving one conflict must not rewrite every line in the file. A CRLF checkout
    that comes back LF shows up as a diff touching the whole file.
    """
    target = os.path.join(tmp_repo, "crlf.txt")
    with open(target, "wb") as f:
        f.write(b"alpha\r\nbeta\r\n")

    assert write_resolved_file(tmp_repo, "crlf.txt", "alpha\nresolved\n") is True

    with open(target, "rb") as f:
        data = f.read()
    assert data == b"alpha\r\nresolved\r\n"


def test_write_resolved_preserves_lf(tmp_repo):
    target = os.path.join(tmp_repo, "lf.txt")
    with open(target, "wb") as f:
        f.write(b"alpha\nbeta\n")

    assert write_resolved_file(tmp_repo, "lf.txt", "alpha\nresolved\n") is True

    with open(target, "rb") as f:
        data = f.read()
    assert data == b"alpha\nresolved\n"
    assert b"\r" not in data


def test_write_resolved_creates_missing_parent(tmp_repo):
    assert write_resolved_file(tmp_repo, "nested/deep/file.txt", "x\n") is True
    assert os.path.isfile(os.path.join(tmp_repo, "nested", "deep", "file.txt"))


# ── Against a real merge conflict ─────────────────────────────────────────────

def _make_conflict(repo: str):
    commit_file(repo, "shared.txt", "line one\nline two\n", "base")
    run_git(repo, "checkout", "-q", "-b", "feature")
    commit_file(repo, "shared.txt", "line one\nfrom feature\n", "feature edit")
    run_git(repo, "checkout", "-q", "main")
    commit_file(repo, "shared.txt", "line one\nfrom main\n", "main edit")


def test_merge_branch_captures_hunks_then_leaves_the_repo_clean(tmp_repo):
    """
    The contract that makes conflict resolution possible at all: merge_branch parses
    the markers *before* it aborts, so the caller gets the hunks and the working tree
    is left with no half-finished merge in it.
    """
    _make_conflict(tmp_repo)

    ok, err, conflicts, info = merge_branch(tmp_repo, "feature")
    assert ok is False
    assert err == "merge_conflict"
    assert conflicts == ["shared.txt"]

    # Aborted: no MERGE_HEAD and no markers left on disk.
    assert not os.path.exists(os.path.join(tmp_repo, ".git", "MERGE_HEAD"))
    with open(os.path.join(tmp_repo, "shared.txt"), encoding="utf-8") as f:
        assert "<<<<<<<" not in f.read()
    assert get_conflict_files(tmp_repo) == []

    hunks, full = info["shared.txt"]
    assert len(hunks) == 1
    assert hunks[0]["ours"] == ["from main"]
    assert hunks[0]["theirs"] == ["from feature"]
    assert full[0] == "line one"


def test_round_trip_on_a_real_git_conflict(tmp_repo):
    """
    End to end against git itself: create a genuine conflict, resolve it from what
    git actually wrote, and confirm the result is clean and committable.
    """
    _make_conflict(tmp_repo)
    _ok, _err, _conflicts, info = merge_branch(tmp_repo, "feature")
    hunks, full = info["shared.txt"]

    resolved = rebuild_resolved(full, hunks, {0: "from main\nfrom feature"})
    assert write_resolved_file(tmp_repo, "shared.txt", resolved) is True

    with open(os.path.join(tmp_repo, "shared.txt"), encoding="utf-8") as f:
        body = f.read()
    assert "<<<<<<<" not in body and ">>>>>>>" not in body
    assert body == "line one\nfrom main\nfrom feature\n"

    run_git(tmp_repo, "add", "shared.txt")
    run_git(tmp_repo, "commit", "-q", "-m", "resolved")
    assert run_git(tmp_repo, "status", "--porcelain").stdout.strip() == ""
