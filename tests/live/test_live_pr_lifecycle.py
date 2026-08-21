"""
Pull requests, end to end, against the real GitHub API.

`tests/test_pr_review_logic.py` exercises `_latest_reviews` and `_pr_state` with 17
dictionaries I typed by hand. Those tests pass whether or not GitHub's payloads look
anything like them — the mock is both the input and the oracle. Everything here exists
to answer the one question they cannot: does the real response carry the fields the
app reads, under the names it reads them by?

**Nothing here touches `main`.** Each test builds a throwaway `live-verify/*` base
branch off main and opens its pull request against *that*, so even a merge only ever
alters a branch the teardown deletes. Merging into main would be self-cleaning in name
only — you cannot un-append a commit from a shared branch.
"""
from __future__ import annotations

import os

import pytest

from core.ops import github_api as gh
from core.ops import push_branch
from conftest import run_git          # tests/conftest.py
from live.helpers import scrub_pr, scrub_review, scrub_file, scrub_comment, wait_for

pytestmark = pytest.mark.live


# ── helpers ───────────────────────────────────────────────────────────────────

def _commit(path: str, name: str, body: str, msg: str) -> None:
    # newline="" keeps Python from turning \n into \r\n on Windows. Without it the
    # recorded patches come back as "+alpha\r" here and "+alpha" on Linux, so the
    # committed fixtures would differ by the platform that recorded them.
    #
    # That CRLF is not merely cosmetic, though — see the note in README.md: the
    # renderer splits patches on "\n" alone and keeps the \r, so a Windows user's
    # diffs carry a stray glyph on every line. Recorded separately as crlf_patch.
    with open(os.path.join(path, name), "w", encoding="utf-8", newline="") as f:
        f.write(body)
    run_git(path, "add", name)
    run_git(path, "commit", "-qm", msg)


def _open_pr(api_base: str, token: str, head: str, base: str, title: str) -> dict:
    ok, err, pr = gh.post(f"{api_base}/pulls", token,
                          json={"title": title, "body": "opened by the live suite",
                                "head": head, "base": base})
    assert ok, f"could not open PR {head} -> {base}: {err}"
    return pr


@pytest.fixture
def pr_factory(live_clone, live_token, live_repo, clone_url, api_base,
               branch_name, artifacts):
    """
    Build a real PR: a throwaway base branch off main, and a head branch off that.

    Returns (pr_dict, head_branch, base_branch, clone_path) so a test can keep
    committing to the clone afterwards.
    """
    owner, _repo = live_repo

    def _make(purpose: str, files: dict, base_files: dict | None = None) -> tuple:
        base = artifacts.branch(branch_name(f"{purpose}-base"))
        head = artifacts.branch(branch_name(f"{purpose}-head"))

        # Both branches fork from main, and `base_files` land *after* head has
        # already branched. Committing them first would make head a descendant of
        # base, so the "conflict" case would fast-forward cleanly and the test would
        # pass while proving nothing.
        run_git(live_clone, "checkout", "-q", "-b", base, "origin/main")
        ok, err = push_branch(live_clone, base, owner, live_token, clone_url)
        assert ok, f"pushing base branch failed: {err}"

        run_git(live_clone, "checkout", "-q", "-b", head)
        for name, body in files.items():
            _commit(live_clone, name, body, f"head: {name}")
        ok, err = push_branch(live_clone, head, owner, live_token, clone_url)
        assert ok, f"pushing head branch failed: {err}"

        if base_files:
            run_git(live_clone, "checkout", "-q", base)
            for name, body in base_files.items():
                _commit(live_clone, name, body, f"base: {name}")
            ok, err = push_branch(live_clone, base, owner, live_token, clone_url)
            assert ok, f"pushing the diverged base failed: {err}"

        pr = _open_pr(api_base, live_token, head, base, f"live-verify {purpose}")
        artifacts.pr(pr["number"])
        return pr, head, base, live_clone

    return _make


# ── 3: state classification over the real backlog ─────────────────────────────

def test_real_pull_requests_classify_as_open_merged_or_closed(
    live_token, api_base, record
):
    """
    `_pr_state` decides "merged" from `merged_at` rather than `state`, because GitHub
    reports a merged PR as `state: "closed"`. That distinction is the whole function,
    and it is only meaningful if real payloads actually carry `merged_at`.
    """
    from ui.panels.pr_panel import _pr_state

    ok, err, prs = gh.get_all(f"{api_base}/pulls", live_token,
                              params={"state": "all"})
    assert ok, err
    assert prs, "the test repo has no pull requests to classify"

    for pr in prs:
        assert "merged_at" in pr, (
            "no merged_at on a real PR payload — _pr_state would call every merged "
            "pull request 'closed'"
        )
        assert _pr_state(pr) in {"open", "closed", "merged"}

    for p in prs:
        if _pr_state(p) == "merged":
            assert p["state"] == "closed", "GitHub changed how it reports merged PRs"

    record("pr_list", [scrub_pr(p) for p in prs])


# ── 4: the headline — real review payloads ────────────────────────────────────

def test_a_real_review_payload_carries_the_fields_the_app_reads(
    live_token, api_base, pr_factory, record
):
    """
    The single most load-bearing assumption in the PR panel.

    `_latest_reviews` reads `rev["user"]["login"]`, `rev["state"]` and
    `rev["submitted_at"]`. If any of those is named or nested differently, every row
    in the inbox sticks on "Loading…" — and all 17 offline tests still pass, because
    they feed it the same shape they assert on.

    GitHub forbids approving your own pull request, so this submits a COMMENT review.
    That still proves the field names, and it pins the documented rule that a plain
    comment is not a verdict.
    """
    from ui.panels.pr_panel import _latest_reviews

    pr, _head, _base, _path = pr_factory("review", {"reviewed.txt": "hello\n"})

    ok, err, _ = gh.post(f"{api_base}/pulls/{pr['number']}/reviews", live_token,
                         json={"event": "COMMENT", "body": "a live-suite review"})
    assert ok, f"could not submit a review: {err}"

    ok, err, reviews = gh.get(f"{api_base}/pulls/{pr['number']}/reviews", live_token)
    assert ok, err
    assert reviews, "the review we just submitted is not listed"

    rev = reviews[0]
    assert isinstance(rev.get("user"), dict) and rev["user"].get("login"), \
        "a real review has no user.login"
    assert rev.get("state"), "a real review has no state"
    assert rev.get("submitted_at"), "a real review has no submitted_at"
    assert rev["state"] == "COMMENTED", \
        f"unexpected state for a COMMENT event: {rev['state']}"

    # The documented rule, now checked against a real payload rather than a fake one.
    assert _latest_reviews(reviews) == [], (
        "a plain comment was treated as a verdict; the inbox would show this PR as "
        "reviewed when github.com does not"
    )

    record("pr_reviews", [scrub_review(r) for r in reviews])


# ── 5: file payloads feeding the diff renderer ────────────────────────────────

def test_pr_files_have_the_shape_the_diff_renderer_expects(
    live_token, api_base, pr_factory, record
):
    """`_fetch_files` hands these straight to the renderer as filename/status/patch."""
    pr, _head, _base, _path = pr_factory(
        "files", {"one.txt": "alpha\n", "two.txt": "beta\n"})

    ok, err, files = gh.get(f"{api_base}/pulls/{pr['number']}/files", live_token)
    assert ok, err
    assert len(files) == 2, f"expected 2 changed files, got {len(files)}"

    for f in files:
        assert f.get("filename"), "a changed file with no filename"
        assert f.get("status") in {"added", "modified", "removed", "renamed",
                                   "copied", "changed", "unchanged"}, \
            f"unknown status {f.get('status')!r}"
        assert "patch" in f, "no patch on a small text change — nothing to render"
        assert isinstance(f.get("additions"), int)

    record("pr_files", [scrub_file(f) for f in files])


def test_a_windows_style_file_records_its_real_patch(
    live_token, api_base, pr_factory, record
):
    """
    Capture what GitHub sends for a CRLF file — the normal case for this app's
    audience, who are on Windows and mostly using Notepad or VS Code defaults.

    This test asserts only what GitHub does, which is to pass the \\r through
    untouched. What the *app* then does with it is a defect, pinned as an xfail in
    `tests/test_recorded_payloads.py` rather than asserted here: a live test that
    encoded the buggy behaviour would have to be rewritten to fix the bug.
    """
    pr, _head, _base, _path = pr_factory(
        "crlf", {"windows.txt": "alpha\r\nbeta\r\n"})

    ok, err, files = gh.get(f"{api_base}/pulls/{pr['number']}/files", live_token)
    assert ok, err
    patch = files[0].get("patch") or ""
    assert "\r" in patch, (
        "GitHub normalised the line endings; the CRLF finding may no longer apply"
    )

    record("crlf_patch", [scrub_file(f) for f in files])


# ── 6: both comment shapes ────────────────────────────────────────────────────

def test_issue_and_inline_comments_have_the_shapes_the_panel_reads(
    live_token, api_base, pr_factory, record
):
    """
    The conversation view merges two different endpoints. Inline comments carry
    `path`/`line`; issue comments do not, and the panel branches on that.
    """
    pr, _head, _base, _path = pr_factory("comments", {"commented.txt": "one\ntwo\n"})
    num = pr["number"]

    ok, err, _ = gh.post(f"{api_base}/issues/{num}/comments", live_token,
                         json={"body": "a top-level comment"})
    assert ok, err

    ok, err, files = gh.get(f"{api_base}/pulls/{num}/files", live_token)
    assert ok, err
    ok, err, _ = gh.post(
        f"{api_base}/pulls/{num}/comments", live_token,
        json={"body": "an inline comment", "commit_id": pr["head"]["sha"],
              "path": files[0]["filename"], "line": 1, "side": "RIGHT"},
    )
    assert ok, f"could not leave an inline comment: {err}"

    ok, err, issue_comments = gh.get(f"{api_base}/issues/{num}/comments", live_token)
    assert ok, err
    ok, err, inline = gh.get(f"{api_base}/pulls/{num}/comments", live_token)
    assert ok, err

    assert issue_comments and inline

    for c in issue_comments:
        assert (c.get("user") or {}).get("login"), "issue comment with no author"
        assert c.get("body") and c.get("created_at")
        assert c.get("path") is None, \
            "an issue comment reported a path — the panel would render it as inline"

    for c in inline:
        assert (c.get("user") or {}).get("login"), "inline comment with no author"
        assert c.get("path"), "inline comment with no path"
        assert c.get("line") or c.get("original_line"), "inline comment with no line"

    record("pr_issue_comments", [scrub_comment(c) for c in issue_comments])
    record("pr_inline_comments", [scrub_comment(c) for c in inline])


# ── 7: the full lifecycle, including a real merge ─────────────────────────────

def test_a_pull_request_can_be_opened_commented_and_merged(
    live_token, api_base, pr_factory, record
):
    """
    The path with the least prior coverage. `_submit_merge` PUTs to `/merge` with
    `ok_codes=(200, 201)`; nothing offline has ever confirmed GitHub answers with one
    of those, or that the PR really ends up merged afterwards.
    """
    pr, _head, _base, _path = pr_factory("merge", {"merged.txt": "content\n"})
    num = pr["number"]

    mergeable = wait_for(lambda: (gh.get(f"{api_base}/pulls/{num}", live_token)[2]
                                  or {}).get("mergeable") is True)
    assert mergeable, "GitHub never reported this clean PR as mergeable"

    ok, err, _ = gh.put(f"{api_base}/pulls/{num}/merge", live_token,
                        json={"merge_method": "merge"}, ok_codes=(200, 201))
    assert ok, f"the merge the app performs was refused: {err}"

    ok, err, after = gh.get(f"{api_base}/pulls/{num}", live_token)
    assert ok, err
    assert after["merged"] is True
    assert after["merged_at"], \
        "merged with no merged_at — _pr_state would report this as 'closed'"

    from ui.panels.pr_panel import _pr_state
    assert _pr_state(after) == "merged"

    record("pr_detail_merged", scrub_pr(after))


# ── 8: a conflicting PR is refused, not crashed ───────────────────────────────

def test_a_conflicting_pull_request_is_refused_with_a_message(
    live_token, api_base, pr_factory
):
    """
    A PR GitHub cannot merge must come back through `(ok, err, _)` as a readable
    message. `_submit_merge` shows `err` directly to the user, so a raw "HTTP 405"
    here would be what a beginner reads.
    """
    pr, _head, _base, _path = pr_factory(
        "conflict",
        files={"shared.txt": "the head version\n"},
        base_files={"shared.txt": "the base version\n"},
    )
    num = pr["number"]

    unmergeable = wait_for(lambda: (gh.get(f"{api_base}/pulls/{num}", live_token)[2]
                                    or {}).get("mergeable") is False)
    assert unmergeable, "GitHub never reported this conflicting PR as unmergeable"

    ok, err, _ = gh.put(f"{api_base}/pulls/{num}/merge", live_token,
                        json={"merge_method": "merge"}, ok_codes=(200, 201))
    assert ok is False, "a conflicting PR was merged"
    assert err and not err.startswith("HTTP "), (
        f"the user would be shown {err!r} — GitHub sent a message and it was dropped"
    )
