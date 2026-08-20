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

from core.ops import parse_github_owner_repo, push_branch
from core.ops.github_ops import (
    _auth_env, _auth_args, _auth_header, _git_version, purge_stored_credentials,
    _GIT_CONFIG_ENV_MIN,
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
