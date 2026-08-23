"""
Two things that go wrong quietly and expensively: losing the saved sign-ins, and
running the wrong binary as administrator.
"""
from __future__ import annotations

import ctypes
import datetime
import json
import os
import types

import pytest

from auth.github_auth import GitHubAuth, EXPIRY_WARN_DAYS, REQUIRED_SCOPES
from ui.workers import update_worker as uw


# ── Token scopes ──────────────────────────────────────────────────────────────

def test_classic_token_with_the_required_scopes_is_accepted():
    assert GitHubAuth._scope_error({"repo", "read:user"}) == ""
    assert GitHubAuth._scope_error({"repo", "read:user", "gist"}) == ""


def test_missing_scopes_are_named():
    err = GitHubAuth._scope_error({"repo"})
    assert "read:user" in err
    assert "repo and read:user" in err, "should say how to fix it, not just what's wrong"


def test_fine_grained_token_is_accepted():
    """
    Fine-grained PATs carry no X-OAuth-Scopes header at all, so `scopes` is None.
    Rejecting that as "missing permissions" locked out every user who followed
    GitHub's own current recommendation — GET /user having succeeded is the proof.
    """
    assert GitHubAuth._scope_error(None) == ""


def test_required_scopes_are_what_the_sign_in_link_asks_for():
    assert REQUIRED_SCOPES == {"repo", "read:user"}


# ── Token expiry ──────────────────────────────────────────────────────────────

def _in_days(n: int) -> str:
    when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=n)
    return when.strftime("%Y-%m-%d %H:%M:%S UTC")


def test_no_expiry_header_means_no_warning():
    assert GitHubAuth.days_until_expiry("") is None
    assert GitHubAuth.days_until_expiry("not a date") is None


def test_counts_the_days_left():
    assert GitHubAuth.days_until_expiry(_in_days(3)) in (2, 3)
    assert GitHubAuth.days_until_expiry(_in_days(30)) in (29, 30)


def test_parses_the_formats_github_sends():
    for raw in ("2999-01-01 12:00:00 UTC", "2999-01-01T12:00:00+0000", "2999-01-01"):
        days = GitHubAuth.days_until_expiry(raw)
        assert days is not None and days > 0, raw


def test_already_expired_is_negative():
    assert GitHubAuth.days_until_expiry(_in_days(-5)) < 0


def test_warning_window_is_a_week():
    assert EXPIRY_WARN_DAYS == 7


# ── Atomic accounts file ──────────────────────────────────────────────────────

@pytest.fixture
def auth_with_tmp_store(tmp_path, monkeypatch):
    """
    ACCOUNTS_FILE is resolved at import time, so redirecting HOME isn't enough —
    patch the module constant directly.
    """
    import auth.github_auth as mod
    target = tmp_path / "accounts.json"
    monkeypatch.setattr(mod, "ACCOUNTS_FILE", str(target))
    return GitHubAuth(), str(target)


def test_writes_valid_json(auth_with_tmp_store):
    auth, path = auth_with_tmp_store
    data = {"active": "octocat", "accounts": {"octocat": {"access_token": "t"}}}

    auth._write_accounts_file(data)

    with open(path, encoding="utf-8") as f:
        assert json.load(f) == data


def test_a_failed_write_leaves_the_previous_file_intact(auth_with_tmp_store, monkeypatch):
    """
    The regression this replaced: `open(path, "w")` truncated the real file before
    writing, so a crash mid-write left invalid JSON — which the loader swallows as
    "no accounts". Every saved sign-in silently disappeared.
    """
    auth, path = auth_with_tmp_store
    good = {"active": "octocat", "accounts": {"octocat": {"access_token": "t"}}}
    auth._write_accounts_file(good)

    import auth.github_auth as mod

    def _explode(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(mod.json, "dump", _explode)

    with pytest.raises(OSError):
        auth._write_accounts_file({"active": "other", "accounts": {}})

    with open(path, encoding="utf-8") as f:
        assert json.load(f) == good, "the original must survive a failed write"


def test_a_failed_write_leaves_no_temp_files_behind(auth_with_tmp_store, monkeypatch):
    auth, path = auth_with_tmp_store
    auth._write_accounts_file({"active": "", "accounts": {}})

    import auth.github_auth as mod

    def _explode(*_a, **_kw):
        raise OSError("nope")

    monkeypatch.setattr(mod.json, "dump", _explode)

    with pytest.raises(OSError):
        auth._write_accounts_file({"active": "x", "accounts": {}})

    directory = os.path.dirname(path)
    leftovers = [n for n in os.listdir(directory) if n.endswith(".tmp")]
    assert leftovers == [], leftovers


def test_overwrites_cleanly_on_repeat_writes(auth_with_tmp_store):
    auth, path = auth_with_tmp_store
    auth._write_accounts_file({"active": "a", "accounts": {"a": {}, "b": {}}})
    auth._write_accounts_file({"active": "b", "accounts": {"b": {}}})

    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    assert data["active"] == "b"
    assert list(data["accounts"]) == ["b"], "no leftovers from the longer first write"


# ── Update version comparison ─────────────────────────────────────────────────

def test_newer_version_wins():
    assert uw._parse_version("1.0.9") > uw._parse_version("1.0.8")
    assert uw._parse_version("1.1.0") > uw._parse_version("1.0.99")
    assert uw._parse_version("2.0.0") > uw._parse_version("1.99.99")


def test_v_prefix_and_missing_fields_are_normalised():
    assert uw._parse_version("v1.0.8") == uw._parse_version("1.0.8")
    assert uw._parse_version("1.0") == uw._parse_version("1.0.0")
    assert uw._parse_version("1") == uw._parse_version("1.0.0.0")


def test_prerelease_sorts_below_the_real_release():
    """
    Regression: every non-numeric segment used to become 0, so "1.0.9-beta" and
    "1.0.9" compared equal and a beta could present itself as the final release.
    """
    assert uw._parse_version("1.0.9-beta") < uw._parse_version("1.0.9")
    assert uw._parse_version("1.0.9-rc1") < uw._parse_version("1.0.9")
    assert uw._parse_version("1.0.9.rc1") < uw._parse_version("1.0.9")


def test_a_prerelease_still_beats_an_older_release():
    assert uw._parse_version("1.1.0-beta") > uw._parse_version("1.0.9")


def test_garbage_versions_do_not_look_like_upgrades():
    assert uw._parse_version("") < uw._parse_version("0.0.1")
    assert uw._parse_version("not-a-version") < uw._parse_version("0.0.1")


# ── Download allowlist ────────────────────────────────────────────────────────

def test_accepts_the_hosts_our_releases_live_on():
    for url in (
        "https://github.com/BruhClient/Git-Dummy/releases/download/v1/GitDummy-windows.exe",
        "https://objects.githubusercontent.com/x",
        "https://release-assets.githubusercontent.com/y",
    ):
        assert uw._is_allowed_url(url) is True, url


def test_rejects_lookalike_and_insecure_hosts():
    """
    The installer runs elevated, so the download URL decides what gets run as
    administrator. Substring matching would have accepted the first two of these.
    """
    for url in (
        "https://github.com.evil.com/payload.exe",
        "https://evil.com/github.com/payload.exe",
        "http://github.com/insecure.exe",          # plain http
        "https://raw.githubusercontent.com/x",     # not on the list
        "ftp://github.com/x",
        "",
        None,
    ):
        assert uw._is_allowed_url(url) is False, url


def test_install_refuses_a_missing_file(tmp_path):
    ok, err = uw.install(str(tmp_path / "nothing.exe"))
    assert ok is False
    assert "missing" in err.lower()


def test_install_refuses_an_empty_path():
    ok, err = uw.install("")
    assert ok is False
    assert err


# ── Launching the installer ───────────────────────────────────────────────────
#
# The installer's manifest asks for admin and the app runs un-elevated, so it has to
# go through the shell's "runas" verb. `subprocess.Popen` — CreateProcess — never
# elevates: it failed with WinError 740, which the caller swallowed, so the update
# downloaded to 100% and then silently did nothing.

@pytest.fixture
def fake_shell_execute(tmp_path, monkeypatch):
    """Stand in for ShellExecuteExW and hand back whichever outcome we want."""
    installer = tmp_path / "GitDummy-Setup.exe"
    installer.write_bytes(b"MZ")

    def _run(launched: bool, last_error: int = 0):
        calls = []

        class _Fn:
            restype = None
            argtypes = None

            def __call__(self, info_ref):
                info = info_ref._obj
                calls.append((info.lpVerb, info.lpFile, info.lpParameters))
                return 1 if launched else 0

        monkeypatch.setattr(
            ctypes, "WinDLL",
            lambda name, **kw: types.SimpleNamespace(ShellExecuteExW=_Fn()))
        monkeypatch.setattr(ctypes, "get_last_error", lambda: last_error)
        return uw.install(str(installer)), calls

    return _run


def test_install_elevates_through_the_runas_verb(fake_shell_execute):
    (ok, err), calls = fake_shell_execute(launched=True)
    assert (ok, err) == (True, "")
    verb, file, params = calls[0]
    assert verb == "runas"                              # not CreateProcess
    assert file.endswith("GitDummy-Setup.exe")
    assert params is None                               # visible installer, not /S


def test_declining_the_permission_prompt_is_not_an_error(fake_shell_execute):
    """
    ERROR_CANCELLED means the user said No to UAC. Plain ShellExecuteW can't tell
    that apart from a real permissions failure — it reports both as
    SE_ERR_ACCESSDENIED — which is why this goes through the Ex form.
    """
    (ok, err), _ = fake_shell_execute(launched=False, last_error=1223)
    assert ok is False
    assert err == uw.CANCELLED


def test_a_real_launch_failure_names_the_file(fake_shell_execute):
    (ok, err), _ = fake_shell_execute(launched=False, last_error=5)   # ACCESS_DENIED
    assert ok is False
    assert err != uw.CANCELLED
    # The installer sits in a random temp dir; without the path there's no recovery.
    assert "GitDummy-Setup.exe" in err


# ── One lock over the whole read-modify-write ─────────────────────────────────

def test_concurrent_account_saves_do_not_lose_an_account(tmp_path, monkeypatch):
    """
    `_accounts_lock` exists to serialise the read-modify-write of the accounts
    file, and every mutator brackets its own except `_save_account`, which called
    `_load_accounts_file` and `_write_accounts_file` separately — each taking the
    lock, neither holding it across the gap between them. It runs on daemon threads
    (add_account, migrate_legacy) as well as the UI thread (load_saved_token,
    switch_account), so two interleaved saves could each write back a stale
    snapshot and quietly drop a sign-in.
    """
    import threading

    import auth.github_auth as ga

    monkeypatch.setattr(ga, "ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    auth = ga.GitHubAuth()

    logins = ["user%02d" % i for i in range(24)]
    # Start them together — a staggered start would serialise by luck and pass
    # against the unlocked version too.
    barrier = threading.Barrier(len(logins))

    def save(login):
        barrier.wait()
        auth._save_account({"login": login, "name": login}, "tok-" + login)

    threads = [threading.Thread(target=save, args=(name,)) for name in logins]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    saved = auth._load_accounts_file().get("accounts", {})
    assert sorted(saved) == sorted(logins), (
        "lost " + str(sorted(set(logins) - set(saved)))
    )


def test_save_account_holds_the_lock_across_both_halves():
    """
    The race above is timing-dependent, so pin the structure too: both the read and
    the write have to sit inside one `with _accounts_lock`.
    """
    import ast
    import inspect
    import textwrap

    import auth.github_auth as ga

    # dedent, not cleandoc: cleandoc strips the common indent from every line but
    # the first, which leaves the `def` indented and the body flush.
    fn = ast.parse(textwrap.dedent(
        inspect.getsource(ga.GitHubAuth._save_account))).body[0]
    withs = [n for n in ast.walk(fn) if isinstance(n, ast.With)]
    assert withs, "_save_account must bracket its read-modify-write in the lock"
    inside = [n for n in ast.walk(withs[0])
              if isinstance(n, ast.Call)
              and getattr(n.func, "attr", "") in
              ("_load_accounts_file", "_write_accounts_file")]
    assert len(inside) == 2, "both the read and the write must be inside the lock"
