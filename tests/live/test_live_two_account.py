"""
The three paths a single GitHub account physically cannot exercise.

GitHub refuses to let one account approve its own pull request, fork its own repo, or
invite itself as a collaborator. So `_latest_reviews` has never seen a real APPROVED
payload, `fork_repo` has never forked anything, and `invite_collaborator` has never
sent an invitation — not because those paths are hard to test, but because testing
them needs a second identity.

These tests **skip** when `GITDUMMY_LIVE_TOKEN_2` is unset. That is the point: an
untested path must show up as untested. Deleting this file, or weakening it into
something a single account can satisfy, would convert "we have never checked this"
into "this passes", which is the failure mode the whole verification pass exists to
remove.

To enable: create a PAT on the second account with `repo` + `read:user` scope (plus
`delete_repo` so the fork tests can clean up after themselves) and export it as
GITDUMMY_LIVE_TOKEN_2. It must not be the account that owns the test repo.
"""
from __future__ import annotations

import os

import pytest

from core.ops import github_api as gh
from core.ops import push_branch
from conftest import run_git          # tests/conftest.py
from live.helpers import wait_for

pytestmark = pytest.mark.live


@pytest.fixture
def second_login(live_token_2) -> str:
    """Whoever the second token belongs to — asked, not assumed."""
    ok, err, user = gh.get("/user", live_token_2)
    assert ok, f"the second token does not work: {err}"
    return user["login"]


def _push_pr(live_clone, live_token, owner, clone_url, api_base,
             artifacts, branch_name, purpose, filename):
    """Base branch off main, head branch off that, PR between them."""
    base = artifacts.branch(branch_name(f"{purpose}-base"))
    head = artifacts.branch(branch_name(f"{purpose}-head"))

    run_git(live_clone, "checkout", "-q", "-b", base, "origin/main")
    ok, err = push_branch(live_clone, base, owner, live_token, clone_url)
    assert ok, err

    run_git(live_clone, "checkout", "-q", "-b", head)
    with open(os.path.join(live_clone, filename), "w", newline="") as f:
        f.write("review me\n")
    run_git(live_clone, "add", filename)
    run_git(live_clone, "commit", "-qm", f"live-verify {purpose}")
    ok, err = push_branch(live_clone, head, owner, live_token, clone_url)
    assert ok, err

    ok, err, pr = gh.post(f"{api_base}/pulls", live_token,
                          json={"title": f"live-verify {purpose}", "body": "",
                                "head": head, "base": base})
    assert ok, err
    return artifacts.pr(pr["number"])


# ── 13: real verdict payloads ─────────────────────────────────────────────────

def test_an_approval_from_another_account_reads_as_a_verdict(
    live_token, live_token_2, second_login, api_base, live_clone, live_repo,
    clone_url, branch_name, artifacts
):
    """
    The gap the offline suite cannot close.

    Every APPROVED payload `_latest_reviews` has ever seen was written by hand. This
    is the first one from GitHub. If the reviewer is not where the app looks for it,
    or the state is spelled differently, the inbox silently shows an approved request
    as still waiting.
    """
    from ui.panels.pr_panel import _latest_reviews

    owner, _repo = live_repo
    num = _push_pr(live_clone, live_token, owner, clone_url, api_base,
                   artifacts, branch_name, "approve", "approve.txt")

    ok, err, _ = gh.post(f"{api_base}/pulls/{num}/reviews", live_token_2,
                         json={"event": "APPROVE", "body": "looks good"})
    assert ok, (
        f"the second account could not approve: {err}. It needs at least read "
        f"access to the repo."
    )

    ok, err, reviews = gh.get(f"{api_base}/pulls/{num}/reviews", live_token)
    assert ok, err

    verdicts = _latest_reviews(reviews)
    assert len(verdicts) == 1, f"expected one verdict, got {verdicts}"
    assert verdicts[0]["state"] == "APPROVED"
    assert verdicts[0]["login"] == second_login
    assert verdicts[0]["submitted_at"], "no timestamp — ordering would be arbitrary"


def test_changes_requested_then_approved_leaves_only_the_approval(
    live_token, live_token_2, second_login, api_base, live_clone, live_repo,
    clone_url, branch_name, artifacts
):
    """
    `_latest_reviews` keeps only each reviewer's newest verdict, on the stated
    grounds that this is how github.com decides whether a PR is blocked. Two real
    reviews from one account are the only way to confirm that.
    """
    from ui.panels.pr_panel import _latest_reviews

    owner, _repo = live_repo
    num = _push_pr(live_clone, live_token, owner, clone_url, api_base,
                   artifacts, branch_name, "supersede", "supersede.txt")

    ok, err, _ = gh.post(f"{api_base}/pulls/{num}/reviews", live_token_2,
                         json={"event": "REQUEST_CHANGES", "body": "not yet"})
    assert ok, err
    ok, err, _ = gh.post(f"{api_base}/pulls/{num}/reviews", live_token_2,
                         json={"event": "APPROVE", "body": "now it's fine"})
    assert ok, err

    ok, err, reviews = gh.get(f"{api_base}/pulls/{num}/reviews", live_token)
    assert ok, err
    assert len(reviews) == 2, "both reviews should still exist in the history"

    verdicts = _latest_reviews(reviews)
    assert len(verdicts) == 1, "one reviewer must collapse to one verdict"
    assert verdicts[0]["state"] == "APPROVED", (
        "a superseded 'changes requested' is still blocking the request"
    )


# ── 14: a real collaborator invitation ────────────────────────────────────────

def test_inviting_a_real_person_returns_a_usable_result(
    live_token, second_login, live_clone, api_base
):
    """
    `invite_collaborator` treats 201 as "invited" and 204 as "already has access",
    and reports the message to the user either way. Both branches need a real second
    person; neither has ever run.

    This sends a genuine invitation to the second account, then withdraws it, so the
    repo's collaborator list is left as it was found.
    """
    from core.ops import invite_collaborator

    ok, msg = invite_collaborator(live_clone, second_login, live_token)
    try:
        assert ok, f"inviting {second_login} failed: {msg}"
        assert msg and "Enter a GitHub username" not in msg
    finally:
        gh.request("DELETE", f"{api_base}/collaborators/{second_login}",
                   live_token, ok_codes=(204,), timeout=30)


def test_inviting_a_nonexistent_user_fails_readably(live_clone, live_token):
    """The common typo. A 404 must not surface as a bare status code."""
    from core.ops import invite_collaborator

    ok, msg = invite_collaborator(
        live_clone, "this-account-should-not-exist-000111222", live_token)

    assert ok is False
    assert msg and not msg.startswith("HTTP "), (
        f"a mistyped username shows the user {msg!r}"
    )


# ── 15: fork and upstream ─────────────────────────────────────────────────────

def test_forking_keeps_the_original_as_upstream(
    live_token_2, second_login, live_clone, live_repo
):
    """
    `fork_repo` repoints `origin` at the fork and keeps the original as `upstream`,
    which is what makes "pull changes from the project this came from" possible. The
    docstring says an earlier version severed that link — this is the check that it
    stays attached.

    The fork is deleted afterwards. That needs `delete_repo` scope on the second
    token; without it the fork is left behind and the test says so plainly rather
    than passing quietly.
    """
    from core.ops import fork_repo, upstream_url

    owner, repo = live_repo
    ok, err = fork_repo(live_clone, live_token_2, second_login)
    try:
        assert ok, f"fork failed: {err}"

        up = upstream_url(live_clone)
        assert up, "no upstream remote after forking — the link to the original is gone"
        assert f"{owner}/{repo}" in up, f"upstream points at {up!r}, not the original"

        origin = run_git(live_clone, "remote", "get-url", "origin").stdout.strip()
        assert second_login.lower() in origin.lower(), (
            f"origin still points at {origin!r} rather than the fork"
        )
    finally:
        deleted, _e, _b = gh.request(
            "DELETE", f"/repos/{second_login}/{repo}", live_token_2,
            ok_codes=(204,), timeout=30)
        if not deleted:
            pytest.fail(
                f"could not delete the fork {second_login}/{repo} — delete it by "
                f"hand, and give the second token delete_repo scope"
            )


def test_pulling_from_upstream_brings_in_the_originals_commits(
    live_token_2, second_login, live_clone, live_repo
):
    """
    The other half: a fork that cannot pull from upstream is a dead end for the
    contributor, which is the workflow this app is meant to make approachable.
    """
    from core.ops import fork_repo, pull_from_upstream

    _owner, repo = live_repo
    ok, err = fork_repo(live_clone, live_token_2, second_login)
    try:
        assert ok, f"fork failed: {err}"
        # GitHub creates forks asynchronously.
        wait_for(lambda: gh.get(f"/repos/{second_login}/{repo}", live_token_2)[0])

        ok, err = pull_from_upstream(live_clone, "main")
        assert ok, f"pulling from upstream failed: {err}"
    finally:
        gh.request("DELETE", f"/repos/{second_login}/{repo}", live_token_2,
                   ok_codes=(204,), timeout=30)
