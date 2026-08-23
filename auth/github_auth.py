from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone

import requests
from PyQt5.QtCore import QObject, pyqtSignal

ACCOUNTS_FILE = os.path.join(os.path.expanduser("~"), ".evogit_accounts.json")
_LEGACY_TOKEN_FILE = os.path.join(os.path.expanduser("~"), ".evogit_token.json")

REQUIRED_SCOPES = {"repo", "read:user"}

# Warn this many days before a token expires rather than letting the user find
# out through a 401 in the middle of a push.
EXPIRY_WARN_DAYS = 7

# Serialises the read-modify-write of the accounts file. add_account and
# update_token run on daemon threads while switch_account, logout and
# remove_account run on the UI thread, and concurrent writes lost each other.
_accounts_lock = threading.RLock()

PAT_CREATE_URL = (
    "https://github.com/settings/tokens/new"
    "?scopes=repo,read:user"
    "&description=Evo%20Git"
)


class GitHubAuth(QObject):
    """
    Manages GitHub authentication via Personal Access Tokens.

    Signals:
        auth_success(dict)   — emitted with user profile on login / session restore
        auth_failed(str)     — emitted with error message on failure
        token_expired(str)   — emitted with login when a saved token is no longer valid
    """

    auth_success = pyqtSignal(dict)
    auth_failed = pyqtSignal(str)
    token_expired = pyqtSignal(str)
    token_expiring = pyqtSignal(str, int, str)   # login, days_left, message

    def __init__(self, parent=None):
        super().__init__(parent)
        self._user: dict | None = None
        # Migration used to run inline here, blocking the UI thread on a 10-second
        # network call before the window could even appear. It now runs off-thread
        # and emits auth_success if it finds a usable token.
        if not os.path.exists(ACCOUNTS_FILE) and os.path.exists(_LEGACY_TOKEN_FILE):
            threading.Thread(target=self.migrate_legacy, daemon=True).start()

    # ── public ───────────────────────────────────────────────────────────────

    def has_saved_token(self) -> bool:
        data = self._load_accounts_file()
        return bool(data.get("accounts")) and bool(data.get("active"))

    def load_saved_token(self):
        """Try to restore the active saved session; emits auth_success or auth_failed."""
        data = self._load_accounts_file()
        accounts = data.get("accounts", {})
        active = data.get("active", "")
        if not accounts:
            self.auth_failed.emit("No saved accounts.")
            return
        if active not in accounts:
            active = next(iter(accounts))
        account = accounts[active]
        token = account.get("access_token", "")
        user, scopes, err = self._validate_token(token)
        if not user:
            # Don't delete the account here — a token can fail to validate simply
            # because the network is down, and throwing away a good token for that
            # would force a needless re-sign-in.
            self.token_expired.emit(active)
            self.auth_failed.emit(err or "Saved token expired or invalid. Please sign in again.")
            return
        # A token's permissions can be reduced server-side after it was saved.
        # This check used to be skipped on restore, so the session came back
        # looking fine and then failed opaquely at push time.
        scope_err = self._scope_error(scopes)
        if scope_err:
            self.token_expired.emit(active)
            self.auth_failed.emit(scope_err)
            return
        user["access_token"] = token
        self._user = user
        self._save_account(user, token)
        self.auth_success.emit(user)
        self._warn_if_expiring(user)

    def add_account(self, token: str):
        """Validate a PAT and add it as an account. Runs validation on a background thread."""
        token = token.strip()
        if not token:
            self.auth_failed.emit("Token cannot be empty.")
            return

        def _validate():
            user, scopes, err = self._validate_token(token)
            if not user:
                self.auth_failed.emit(err or self._BAD_TOKEN_MSG)
                return
            scope_err = self._scope_error(scopes)
            if scope_err:
                self.auth_failed.emit(scope_err)
                return
            user["access_token"] = token
            self._save_account(user, token)
            self._user = user
            self.auth_success.emit(user)
            self._warn_if_expiring(user)

        threading.Thread(target=_validate, daemon=True).start()

    def update_token(self, login: str, new_token: str):
        """Validate a new PAT and update an existing account. Runs on a background thread."""
        new_token = new_token.strip()
        if not new_token:
            self.auth_failed.emit("Token cannot be empty.")
            return

        def _validate():
            user, scopes, err = self._validate_token(new_token)
            if not user:
                self.auth_failed.emit(err or self._BAD_TOKEN_MSG)
                return
            scope_err = self._scope_error(scopes)
            if scope_err:
                self.auth_failed.emit(scope_err)
                return
            user["access_token"] = new_token
            with _accounts_lock:
                data = self._load_accounts_file()
                accounts = data.get("accounts", {})
                if login in accounts:
                    accounts[login]["access_token"] = new_token
                    accounts[login]["token_expires"] = user.get("token_expires", "")
                    data["accounts"] = accounts
                    self._write_accounts_file(data)
            if data.get("active") == login:
                self._user = user
            self.auth_success.emit(user)
            self._warn_if_expiring(user)

        threading.Thread(target=_validate, daemon=True).start()

    def switch_account(self, login: str):
        """Switch to a different saved account."""
        with _accounts_lock:
            data = self._load_accounts_file()
            accounts = data.get("accounts", {})
            if login not in accounts:
                self.auth_failed.emit(f"Account '{login}' not found.")
                return
            data["active"] = login
            self._write_accounts_file(data)
        account = accounts[login]
        token = account.get("access_token", "")
        user, scopes, err = self._validate_token(token)
        scope_err = self._scope_error(scopes) if user else ""
        if user and not scope_err:
            user["access_token"] = token
            self._user = user
            self._save_account(user, token)
            self.auth_success.emit(user)
            self._warn_if_expiring(user)
            return
        # Keep the account. It used to be deleted outright here, which meant a
        # dropped connection while switching permanently discarded a valid token —
        # while load_saved_token left it alone in exactly the same situation.
        self.token_expired.emit(login)
        self.auth_failed.emit(
            scope_err or err or f"Token for '{login}' has expired. Please sign in again.")

    def get_accounts(self) -> list[dict]:
        """Return list of saved accounts (without tokens)."""
        data = self._load_accounts_file()
        accounts = data.get("accounts", {})
        active = data.get("active", "")
        result = []
        for login, info in accounts.items():
            result.append({
                "login": info.get("login", login),
                "name": info.get("name", login),
                "avatar_url": info.get("avatar_url", ""),
                "is_active": login == active,
                "token_expires": info.get("token_expires", ""),
            })
        return result

    def remove_account(self, login: str):
        """Remove a specific account from storage."""
        with _accounts_lock:
            data = self._load_accounts_file()
            accounts = data.get("accounts", {})
            accounts.pop(login, None)
            if data.get("active") == login:
                data["active"] = next(iter(accounts), "")
            data["accounts"] = accounts
            if accounts:
                self._write_accounts_file(data)
            elif os.path.exists(ACCOUNTS_FILE):
                os.remove(ACCOUNTS_FILE)

    def logout(self):
        """Clear the active session without removing the account from storage."""
        if self._user:
            login = self._user.get("login", "")
            if login:
                with _accounts_lock:
                    data = self._load_accounts_file()
                    if data.get("active") == login:
                        data["active"] = ""
                        self._write_accounts_file(data)
        self._user = None

    @property
    def user(self):
        return self._user

    # ── internals ────────────────────────────────────────────────────────────

    _BAD_TOKEN_MSG = (
        "Invalid token — check that you copied the full token, "
        "or the token may have expired."
    )

    def _validate_token(self, token: str) -> tuple[dict | None, "set[str] | None", str]:
        """
        Validate a token against the GitHub API.

        Returns (user_dict, scopes, error).  `scopes` is None when GitHub sent no
        X-OAuth-Scopes header at all — that is how fine-grained PATs answer, and it
        is not the same thing as a classic token with no scopes.

        The error is *returned* rather than emitted: this used to emit auth_failed
        itself on a connection error while callers emitted again, so one network
        blip produced two conflicting toasts.
        """
        if not token:
            return None, None, "Token cannot be empty."
        try:
            resp = requests.get(
                "https://api.github.com/user",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                timeout=10,
            )
        except requests.exceptions.ConnectionError:
            return None, None, "Couldn't reach GitHub — check your internet connection."
        except requests.exceptions.Timeout:
            return None, None, "GitHub took too long to respond — try again."
        except Exception as e:
            return None, None, str(e)

        if resp.status_code != 200:
            return None, None, self._BAD_TOKEN_MSG

        header = resp.headers.get("X-OAuth-Scopes")
        scopes = (None if header is None
                  else {s.strip() for s in header.split(",") if s.strip()})
        try:
            user = resp.json()
        except Exception:
            return None, None, self._BAD_TOKEN_MSG
        user["token_expires"] = resp.headers.get(
            "GitHub-Authentication-Token-Expiration", "")
        return user, scopes, ""

    @staticmethod
    def _scope_error(scopes: "set[str] | None") -> str:
        """
        Check a classic PAT's scopes.  Returns "" when the token is acceptable.

        Fine-grained PATs carry no X-OAuth-Scopes header, so `scopes` is None and
        there is nothing to check — GET /user already succeeded, which is the real
        proof the token works. These were previously rejected outright with a
        message listing scopes the user had no way to add.
        """
        if scopes is None:
            return ""
        missing = REQUIRED_SCOPES - scopes
        if not missing:
            return ""
        names = ", ".join(sorted(missing))
        return (f"Your token is missing required permissions: {names}.\n"
                f"Create a new token with repo and read:user scopes.")

    @staticmethod
    def days_until_expiry(token_expires: str) -> "int | None":
        """Days left on a token, or None if it never expires / can't be parsed."""
        if not token_expires:
            return None
        raw = token_expires.strip().replace(" UTC", "+0000")
        for fmt in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(raw, fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return (dt - datetime.now(timezone.utc)).days
            except ValueError:
                continue
        return None

    def _warn_if_expiring(self, user: dict):
        days = self.days_until_expiry(user.get("token_expires", ""))
        if days is None or days > EXPIRY_WARN_DAYS:
            return
        if days < 0:
            return                      # already expired; validation would have failed
        when = "today" if days == 0 else f"in {days} day{'s' if days != 1 else ''}"
        self.token_expiring.emit(user.get("login", ""), days,
                                 f"Your GitHub token expires {when}. "
                                 f"Create a new one before it does to avoid interruptions.")

    def _save_account(self, user: dict, token: str):
        login = user.get("login", "")
        if not login:
            return
        # The lock has to span the whole read-modify-write, not just each half of
        # it. _load_accounts_file and _write_accounts_file each take it separately,
        # which leaves the gap between them open — and this method runs on daemon
        # threads (add_account, migrate_legacy) as well as the UI thread
        # (load_saved_token, switch_account), so two interleaved calls could write
        # back a stale snapshot and drop a saved account. Every other mutator in
        # this class already brackets its read-modify-write this way.
        with _accounts_lock:
            data = self._load_accounts_file()
            accounts = data.get("accounts", {})
            accounts[login] = {
                "access_token": token,
                "login": login,
                "name": user.get("name") or login,
                "avatar_url": user.get("avatar_url", ""),
                "token_expires": user.get("token_expires", ""),
            }
            data["active"] = login
            data["accounts"] = accounts
            self._write_accounts_file(data)

    def _load_accounts_file(self) -> dict:
        with _accounts_lock:
            try:
                with open(ACCOUNTS_FILE, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            return {"active": "", "accounts": {}}

    def _write_accounts_file(self, data: dict):
        """
        Write the accounts file atomically.

        The previous `open(..., "w")` truncated the real file before writing, so a
        crash or a full disk mid-write left invalid JSON — which _load_accounts_file
        swallows as "no accounts", silently losing every saved sign-in. Writing to a
        temp file in the same directory and renaming means readers see either the
        old file or the new one, never a partial one. Same idiom as
        core/storage/repo_store.py.
        """
        with _accounts_lock:
            directory = os.path.dirname(ACCOUNTS_FILE) or "."
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".evogit_accounts.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                # The file holds live credentials — owner-only. mkstemp already
                # does this on POSIX, but being explicit documents the intent and
                # covers the case where the file already existed with wider bits.
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, ACCOUNTS_FILE)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    def migrate_legacy(self):
        """
        One-time migration from the old single-token file.

        Call from a background thread — it makes a network call. The legacy file is
        deleted only once the token has actually been migrated; the old code removed
        it unconditionally, so a migration attempted while offline destroyed a
        perfectly good token and left the user with nothing to sign in with.
        """
        if os.path.exists(ACCOUNTS_FILE) or not os.path.exists(_LEGACY_TOKEN_FILE):
            return
        try:
            with open(_LEGACY_TOKEN_FILE, encoding="utf-8") as f:
                old = json.load(f)
            token = old.get("access_token", "")
            if not token:
                os.remove(_LEGACY_TOKEN_FILE)   # nothing of value in it
                return
            user, _scopes, _err = self._validate_token(token)
            if not user:
                return                          # keep it and retry next launch
            user["access_token"] = token
            self._save_account(user, token)
            os.remove(_LEGACY_TOKEN_FILE)
            self._user = user
            self.auth_success.emit(user)
        except Exception:
            pass
