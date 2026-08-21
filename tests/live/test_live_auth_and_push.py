"""
Auth, push and the private-file gate, against the real GitHub.

The offline suite covers all of this with hand-written fakes. What it cannot cover is
whether GitHub agrees: whether the scopes header is really called `X-OAuth-Scopes`,
whether a real rejected push really writes "rejected" to stdout rather than stderr,
and whether the private-file gate really keeps a key off the remote. Those are the
claims being checked here.
"""
from __future__ import annotations

import os

import pytest

from core.ops import github_api as gh
from conftest import run_git  # tests/conftest.py — the shared offline helper

pytestmark = pytest.mark.live


# ── 1 & 2: token validation ───────────────────────────────────────────────────

def test_a_real_token_validates_and_its_scopes_are_accepted(qapp, live_token):
    """
    `_validate_token` reads `resp.headers["X-OAuth-Scopes"]` and `resp.json()["login"]`.
    Both names are assumptions until a real response confirms them.
    """
    from auth.github_auth import GitHubAuth

    user, scopes, err = GitHubAuth()._validate_token(live_token)

    assert err == "", f"a valid token was rejected: {err}"
    assert user and user.get("login"), "GET /user returned no login"
    # scopes is None for fine-grained PATs — a legitimate answer, not a failure.
    assert scopes is None or isinstance(scopes, set)
    assert GitHubAuth._scope_error(scopes) == "", (
        f"a working token was refused by the scope check; scopes={scopes}"
    )


def test_a_bad_token_gets_the_friendly_message_not_a_traceback(qapp):
    """A real 401 from GitHub, not a simulated one."""
    from auth.github_auth import GitHubAuth

    user, scopes, err = GitHubAuth()._validate_token("ghp_" + "0" * 36)

    assert user is None and scopes is None
    assert err == GitHubAuth._BAD_TOKEN_MSG, f"unexpected error text: {err!r}"


def test_the_expiry_header_is_read_under_its_real_name(qapp, live_token):
    """
    The app stores `GitHub-Authentication-Token-Expiration` and drives an expiry
    warning off it. A classic PAT with no expiry sends no header, which must come
    back as "" rather than blowing up.
    """
    from auth.github_auth import GitHubAuth

    user, _scopes, err = GitHubAuth()._validate_token(live_token)
    assert err == ""
    assert "token_expires" in user
    assert isinstance(user["token_expires"], str)


# ── 12: pagination ────────────────────────────────────────────────────────────

def test_get_all_pages_through_a_real_collection(live_token, api_base):
    """
    `get_all` stops when a page comes back shorter than `per_page`. That rule is only
    correct if GitHub really fills every page but the last — worth confirming against
    a collection big enough to need several.
    """
    ok, err, big = gh.get_all(f"{api_base}/pulls", live_token,
                              per_page=100, params={"state": "all"})
    assert ok, err
    assert len(big) > 5, "need >1 page at per_page=5 for this to test anything"

    # max_pages raised past what the repo holds, so this measures paging rather than
    # the page cap. An earlier version left it at the default and passed until the
    # test repo grew beyond 5 x 10 items, then failed for a reason that had nothing
    # to do with what it was checking.
    pages_needed = (len(big) + 4) // 5
    ok, err, small = gh.get_all(f"{api_base}/pulls", live_token, per_page=5,
                                max_pages=pages_needed + 2,
                                params={"state": "all"})
    assert ok, err
    assert [p["number"] for p in small] == [p["number"] for p in big], (
        "paging through in 5s gave a different set than fetching in one go"
    )


def test_hitting_the_page_cap_is_reported_not_swallowed(live_token, api_base):
    """
    Found by the test above failing once the repo outgrew the default cap.

    `get_all` used to return ok=True with a short list, so a truncated answer looked
    exactly like a complete one. Nothing in the app calls it yet, which is the only
    reason this had not already shown someone a partial list presented as the whole.
    """
    ok, err, partial = gh.get_all(f"{api_base}/pulls", live_token,
                                  per_page=1, max_pages=2, params={"state": "all"})

    assert ok is False, "a truncated collection was reported as complete"
    assert len(partial) == 2, "the partial results should still come back"
    assert "more" in err.lower(), f"the message should say why: {err!r}"


# ── 11: rulesets ──────────────────────────────────────────────────────────────

def test_the_rulesets_parser_survives_a_real_response(live_token, api_base):
    """
    `settings_panel._fetch_rulesets` indexes `rs["id"]` while only `.get()`-ing the
    other fields. On a repo with no rulesets GitHub answers `[]`, which is fine — but
    the shape is worth pinning, because a dict response would raise on iteration.
    """
    ok, err, rulesets = gh.get(f"{api_base}/rulesets", live_token,
                               params={"includes_parents": "true"})
    assert ok, err
    assert isinstance(rulesets, list), f"expected a list, got {type(rulesets).__name__}"

    # Exactly the comprehension the panel runs.
    active = [rs["id"] for rs in rulesets
              if rs.get("enforcement") == "active" and rs.get("target") == "branch"]
    assert isinstance(active, list)


# ── 9: a real rejected push ───────────────────────────────────────────────────

def test_a_non_fast_forward_push_is_reported_as_behind_remote(
    live_clone, live_token, live_repo, clone_url, branch_name, artifacts
):
    """
    `push_branch` classifies a rejection by scanning `stdout + stderr` for "rejected",
    with a comment saying git writes the table to stdout. Real GitHub is the only
    thing that can confirm that — a local bare remote produces different wording.
    """
    from core.ops import push_branch

    owner, _repo = live_repo
    branch = artifacts.branch(branch_name("reject"))

    run_git(live_clone, "checkout", "-q", "-b", branch)
    with open(os.path.join(live_clone, "reject.txt"), "w") as f:
        f.write("first\n")
    run_git(live_clone, "add", "reject.txt")
    run_git(live_clone, "commit", "-qm", "first")

    ok, err = push_branch(live_clone, branch, owner, live_token, clone_url)
    assert ok, f"setup push failed: {err}"

    # Rewrite the pushed commit so the next push is genuinely non-fast-forward.
    with open(os.path.join(live_clone, "reject.txt"), "w") as f:
        f.write("rewritten\n")
    run_git(live_clone, "add", "reject.txt")
    run_git(live_clone, "commit", "-q", "--amend", "-m", "rewritten")

    ok, err = push_branch(live_clone, branch, owner, live_token, clone_url)
    assert ok is False, "a rewritten history should not fast-forward"
    assert err == "behind_remote", (
        f"the rejection was not recognised; got {err!r}. The app shows a generic "
        f"error instead of offering Pull/Sync when this misfires."
    )


def test_push_branch_keeps_the_token_out_of_git_config(
    live_clone, live_token, live_repo, clone_url, branch_name, artifacts
):
    """
    An earlier tier closed a leak where the token was persisted into `.git/config`.
    This is the live proof that the extraHeader path really authenticates without
    writing it there — the offline tests can only check the string handling.
    """
    from core.ops import push_branch

    owner, _repo = live_repo
    branch = artifacts.branch(branch_name("noleak"))
    run_git(live_clone, "checkout", "-q", "-b", branch)
    with open(os.path.join(live_clone, "noleak.txt"), "w") as f:
        f.write("x\n")
    run_git(live_clone, "add", "noleak.txt")
    run_git(live_clone, "commit", "-qm", "noleak")

    ok, err = push_branch(live_clone, branch, owner, live_token, clone_url)
    assert ok, err

    with open(os.path.join(live_clone, ".git", "config"), encoding="utf-8") as f:
        cfg = f.read()
    assert live_token not in cfg, "the token was written into .git/config"
    assert "extraheader" not in cfg.lower(), "an auth header was persisted"


# ── 10: the private-file gate, against a real remote ──────────────────────────

class _StubTracker:
    def __init__(self, path: str):
        self._path = path


def _remote_has(api_base: str, token: str, path: str, ref: str) -> bool:
    ok, _err, _body = gh.get(f"{api_base}/contents/{path}", token,
                             params={"ref": ref})
    return ok


def test_keeping_a_key_private_really_keeps_it_off_github(
    qapp, live_clone, live_token, live_repo, clone_url, api_base,
    branch_name, artifacts, monkeypatch
):
    """
    The whole point of finding D, proven end to end.

    Everything before this ran against a bare local repo. This is the first time the
    gate has been asked the only question that actually matters: after the user picks
    "Keep it private", is the key absent from GitHub?
    """
    from ui.commit_view import CommitViewPage
    from ui.dialogs.confirm_dialog import ConfirmDialog
    from core.ops import push_branch

    owner, _repo = live_repo
    branch = artifacts.branch(branch_name("secret"))
    run_git(live_clone, "checkout", "-q", "-b", branch)

    with open(os.path.join(live_clone, "id_rsa"), "w") as f:
        f.write("-----BEGIN PRIVATE KEY-----\nnot-a-real-key\n")
    with open(os.path.join(live_clone, "harmless.txt"), "w") as f:
        f.write("safe\n")
    run_git(live_clone, "add", ".")
    run_git(live_clone, "commit", "-qm", "oops, committed a key")

    page = CommitViewPage()
    page._tracker = _StubTracker(live_clone)
    monkeypatch.setattr(ConfirmDialog, "exec_", lambda self: ConfirmDialog.Alt)

    assert page._confirm_risky_push(live_clone, branch) is True, (
        "protecting the file should let the push proceed"
    )

    ok, err = push_branch(live_clone, branch, owner, live_token, clone_url)
    assert ok, err

    assert not _remote_has(api_base, live_token, "id_rsa", branch), (
        "the private key reached GitHub despite the user choosing to keep it private"
    )
    assert _remote_has(api_base, live_token, "harmless.txt", branch), (
        "the gate threw away the rest of the commit as well"
    )


def test_cancelling_the_gate_stops_the_upload(
    qapp, live_clone, branch_name, monkeypatch
):
    """Cancel must mean cancel — nothing is pushed, and no exception escapes."""
    from ui.commit_view import CommitViewPage
    from ui.dialogs.confirm_dialog import ConfirmDialog

    branch = branch_name("cancel")
    run_git(live_clone, "checkout", "-q", "-b", branch)
    with open(os.path.join(live_clone, "secrets.json"), "w") as f:
        f.write('{"password": "hunter2"}\n')
    run_git(live_clone, "add", ".")
    run_git(live_clone, "commit", "-qm", "secret")

    page = CommitViewPage()
    page._tracker = _StubTracker(live_clone)
    monkeypatch.setattr(ConfirmDialog, "exec_", lambda self: ConfirmDialog.Rejected)

    assert page._confirm_risky_push(live_clone, branch) is False
    assert page._panel_op_active is False, "cancelling left the panel locked"
