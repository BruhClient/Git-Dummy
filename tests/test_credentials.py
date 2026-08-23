"""
Token handling around git.

The bug these guard against: the app used to authenticate by writing
`http.<url>.extraHeader` into the repo's own `.git/config`, which left the user's
GitHub token sitting in a plain-text file inside the project folder — a file that
survives sign-out and travels with the directory.
"""
from __future__ import annotations

import base64
import os

import subprocess

import pytest

from core.ops import parse_github_owner_repo, push_branch
from core.ops import github_ops
from core.ops.github_ops import (
    _auth_env, _auth_args, _auth_header, _git_version, purge_stored_credentials,
    _GIT_CONFIG_ENV_MIN, origin_url,
)

from conftest import run_git, commit_file

URL = "https://github.com/octocat/hello.git"
TOKEN = "ghp_exampletokenvalue"


def _config_text(repo: str) -> str:
    with open(os.path.join(repo, ".git", "config"), encoding="utf-8") as f:
        return f.read()


# ── The header itself ─────────────────────────────────────────────────────────

def test_auth_header_is_basic_and_round_trips():
    header = _auth_header("octocat", TOKEN)
    assert header.startswith("Authorization: Basic ")
    encoded = header.split("Basic ", 1)[1]
    assert base64.b64decode(encoded).decode() == f"octocat:{TOKEN}"


def test_auth_env_passes_credentials_out_of_band():
    """
    Env vars rather than `git -c`: `-c` puts the token in the process command line,
    where any other local process can read it out of the process table.
    """
    env = _auth_env(URL, "octocat", TOKEN)
    if _git_version() < _GIT_CONFIG_ENV_MIN:
        assert env == {}, "old git must fall back to -c"
        return

    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == f"http.{URL}.extraHeader"
    assert TOKEN in base64.b64decode(
        env["GIT_CONFIG_VALUE_0"].split("Basic ", 1)[1]).decode()
    # The OS credential helper must be disabled or it prompts / double-sends.
    assert env["GIT_CONFIG_KEY_1"].startswith("credential.")
    assert env["GIT_CONFIG_VALUE_1"] == ""
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_auth_env_needs_all_three_parts():
    assert _auth_env("", "octocat", TOKEN) == {}
    assert _auth_env(URL, "", TOKEN) == {}
    assert _auth_env(URL, "octocat", "") == {}


def test_auth_args_fallback_carries_the_same_header():
    args = _auth_args(URL, "octocat", TOKEN)
    assert args[0] == "-c"
    joined = " ".join(args)
    assert f"http.{URL}.extraHeader" in joined
    assert TOKEN not in joined, "the token should be base64'd, not in the clear"


# ── The URL the header is registered under ────────────────────────────────────
#
# Regression guard for: Upload failing with "check your connection".
#
# The auth header is registered as `http.<url>.extraHeader`, and git applies that
# only to URLs whose path matches exactly or as a prefix ending at a `/`. Callers
# were passing GitTracker.remote_url(), which strips `.git` for display, so config
# for `…/hello` never applied to a push to `…/hello.git` — the URL git clone and the
# GitHub API's clone_url both hand out. The header was silently dropped, the
# credential helper was disabled and prompts suppressed, so the push went out with
# no credentials at all and the UI blamed the network.

def test_origin_url_is_verbatim_not_display_normalised(tmp_repo):
    run_git(tmp_repo, "remote", "add", "origin", URL)
    assert origin_url(tmp_repo) == URL
    assert origin_url(tmp_repo).endswith(".git")


def test_origin_url_is_empty_when_there_is_no_remote(tmp_repo):
    assert origin_url(tmp_repo) == ""


def _urlmatch_applies(repo: str, config_url: str, request_url: str) -> bool:
    """Does git apply auth config registered for `config_url` to `request_url`?"""
    env = {**os.environ, **_auth_env(config_url, "octocat", TOKEN)}
    r = subprocess.run(["git", "config", "--get-urlmatch", "http", request_url],
                       cwd=repo, env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return "http.extraheader" in (r.stdout or "").lower()


def test_auth_config_applies_to_the_url_git_actually_contacts(tmp_repo):
    if _git_version() < _GIT_CONFIG_ENV_MIN:
        pytest.skip("old git uses the -c fallback, which this probe can't see")
    run_git(tmp_repo, "remote", "add", "origin", URL)
    assert _urlmatch_applies(tmp_repo, origin_url(tmp_repo), URL)


def test_the_display_normalised_url_does_not_match(tmp_repo):
    """The failing case itself — kept so the guard above can't pass vacuously."""
    if _git_version() < _GIT_CONFIG_ENV_MIN:
        pytest.skip("old git uses the -c fallback, which this probe can't see")
    stripped = URL.removesuffix(".git")          # what GitTracker.remote_url() returns
    assert not _urlmatch_applies(tmp_repo, stripped, URL), (
        "git's URL matching changed — if a stripped URL now matches, this guard "
        "and origin_url's rationale can both relax"
    )


def test_push_authenticates_against_origin_not_the_argument(repo_with_remote, monkeypatch):
    """push_branch must ignore a display-normalised URL handed in by the UI."""
    local, _bare = repo_with_remote
    seen: list = []
    real = github_ops._auth_env

    def spy(url, user, tok):
        seen.append(url)
        return real(url, user, tok)

    monkeypatch.setattr(github_ops, "_auth_env", spy)
    commit_file(local, "new.txt", "new\n", "something to push")

    push_branch(local, "main", "octocat", TOKEN, "https://github.com/o/r")
    assert seen, "push_branch never built an auth environment"
    assert seen[0] == run_git(local, "remote", "get-url", "origin").stdout.strip()


# ── purge_stored_credentials ──────────────────────────────────────────────────

def test_purges_a_legacy_header_left_in_git_config(tmp_repo):
    run_git(tmp_repo, "config", "--local",
            f"http.{URL}.extraheader", _auth_header("octocat", TOKEN))
    assert "extraheader" in _config_text(tmp_repo).lower()

    ok, err = purge_stored_credentials(tmp_repo)
    assert ok is True, err
    assert "extraheader" not in _config_text(tmp_repo).lower()
    assert TOKEN not in _config_text(tmp_repo)


def test_purges_every_matching_entry(tmp_repo):
    run_git(tmp_repo, "config", "--local", f"http.{URL}.extraheader",
            "Authorization: Basic aaa")
    run_git(tmp_repo, "config", "--local",
            "http.https://example.com/x.git.extraheader", "Authorization: Basic bbb")

    ok, _err = purge_stored_credentials(tmp_repo)
    assert ok is True
    assert "extraheader" not in _config_text(tmp_repo).lower()


def test_purging_a_clean_repo_is_a_no_op_success(tmp_repo):
    ok, err = purge_stored_credentials(tmp_repo)
    assert ok is True
    assert err == ""


def test_purge_leaves_unrelated_config_alone(tmp_repo):
    run_git(tmp_repo, "config", "--local", "http.postBuffer", "524288000")
    run_git(tmp_repo, "config", "--local", f"http.{URL}.extraheader",
            "Authorization: Basic aaa")

    purge_stored_credentials(tmp_repo)
    text = _config_text(tmp_repo)
    assert "postbuffer" in text.lower()
    assert "extraheader" not in text.lower()


def test_push_leaves_no_credentials_behind(repo_with_remote):
    """
    The end-to-end version of the guarantee: after a real push, the repo's own config
    must contain no auth header and no token.
    """
    local, _bare = repo_with_remote
    commit_file(local, "new.txt", "new\n", "something to push")

    ok, err = push_branch(local, "main", "octocat", TOKEN)
    assert ok is True, err

    text = _config_text(local)
    assert "extraheader" not in text.lower()
    assert TOKEN not in text
    assert "Authorization" not in text


# ── parse_github_owner_repo ───────────────────────────────────────────────────

def test_parses_the_url_forms_github_hands_out():
    """
    Every caller feeds this the output of `git remote get-url`, so these are the
    shapes that actually reach it. Note it does *not* accept a trailing slash —
    fine today, but worth knowing before wiring it to anything user-pasted.
    """
    for url in (
        "https://github.com/octocat/hello.git",
        "https://github.com/octocat/hello",
        "git@github.com:octocat/hello.git",
    ):
        assert parse_github_owner_repo(url) == ("octocat", "hello"), url


def test_rejects_things_that_arent_github_repos():
    for url in ("", "not a url", "https://github.com/octocat"):
        assert parse_github_owner_repo(url) is None, url
