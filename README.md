# Git Dummy

A desktop git client for people who don't know git yet.

Git Dummy shows a repository as a map instead of a log. Every commit is a node, every
branch is a lane, and the things you'd normally do with a dozen memorised commands —
saving work, switching between versions, sharing with teammates, reviewing a pull
request — are buttons with plain-English labels.

It's built for small teams collaborating on code where not everyone is a git expert.

---

## What it does

- **Spatial history.** The whole repo drawn as a graph, with your commits, your
  teammates', and anything not yet uploaded all visually distinct.
- **Plain-language actions.** "Go to snapshot" instead of `checkout`, "Upload" instead
  of `push`, "Sync with remote" instead of `merge origin/main`.
- **Guardrails before destructive operations.** Reverting, force-pushing, and switching
  away from uncommitted work all check what they'd destroy first and say so in advance.
- **Conflict resolution in the UI.** Conflicting hunks are shown side by side with
  "keep mine / keep theirs / keep both" per conflict — no conflict markers to hand-edit.
- **Pull requests without leaving the app.** Open, review, comment, approve, and merge,
  with the review state (approved / changes requested) shown honestly.
- **Automatic background sync.** Fetches every 30 seconds and fast-forwards when it
  safely can, so a teammate's push shows up on its own.

## Requirements

- **Python 3.10+** (3.12 is what it's developed against)
- **Git** must be installed and on `PATH` — the app checks at startup and tells you
  where to get it if it's missing
- **Windows** for the packaged installer. The source runs on macOS and Linux too
  (there's a macOS PyInstaller spec), but Windows is the tested target.

## Running from source

```bash
git clone https://github.com/BruhClient/Git-Dummy
cd Git-Dummy

python -m venv venv
venv\Scripts\activate          # Windows
# source venv/bin/activate     # macOS / Linux

pip install -r requirements.txt
python main.py
```

The virtualenv isn't optional in practice — `qtawesome` and `PyQt5` need to be the
versions pinned in `requirements.txt`.

## Signing in

Git Dummy authenticates with a **GitHub Personal Access Token**. There's no OAuth
server and no browser redirect, so nothing about your account passes through a
third party.

1. Launch the app and click **Create a token on GitHub** — it opens GitHub's token
   page with the right scopes pre-selected.
2. A **classic** token needs the `repo` and `read:user` scopes. **Fine-grained** tokens
   work too; GitHub doesn't report scopes for those, so the app accepts them as-is.
3. Paste the token into the sign-in field.

The app warns you in-app when a token is within 7 days of expiring, rather than letting
you discover it through a failed push.

**Multiple accounts** are supported — add, switch, and sign out from the avatar menu in
the top bar.

### Where your data lives

Everything is local, under your home directory:

| File | Contents |
|---|---|
| `~/.evogit_accounts.json` | Saved tokens (written atomically, `0600` where the OS honours it) |
| `~/.evogit_repos.json` | The repository list |
| `~/.evogit_settings.json` | Per-repo settings — orientation, default branch |
| `~/.evogit_collab_cache.json` | Collaborator list cache (1 hour TTL) |
| `~/.evogit_cache/avatars/` | Cached avatar images |
| `~/.evogit_logs/error.log` | Crash log, rotated at 512 KB |

Credentials are passed to git per-invocation through `GIT_CONFIG_*` environment
variables and are **never written into `.git/config`**.

## Building the Windows installer

```bat
build.bat
```

That activates the venv, cleans `build/` and `dist/`, and runs PyInstaller against
`git_dummy.spec`, producing `dist\GitDummy.exe`.

To produce the distributable installer, compile `installer.nsi` with
[NSIS](https://nsis.sourceforge.io/):

```bat
makensis installer.nsi
```

which writes `dist\GitDummy-windows.exe`.

Releases are built by `.github/workflows/release.yml`. The app checks GitHub Releases
for updates on startup; downloads are restricted to a GitHub host allowlist and
verified against the release's `SHA256SUMS` when one is published, and the user is
asked before anything is installed.

`git_dummy_macos.spec` builds the macOS bundle.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

The suite covers `core/ops` — the git layer — against **real throwaway repositories**
created per test, not mocks. Every bug found during the hardening work that produced
this suite was caught by real git behaviour that a mock would have hidden (line endings,
push rejection text, ref resolution), so please keep new tests pointed at real repos.

Tests never touch the network and run against an isolated `HOME`.

## Architecture

| Layer | Location | Responsibility |
|---|---|---|
| Git data | `core/ops/` | All `subprocess` git calls. Returns `(ok, error)`. Never raises, never touches Qt. |
| Git state | `core/git_tracker.py` | GitPython wrapper; builds the commit graph. |
| Auth | `auth/github_auth.py` | PAT auth, multi-account, expiry warnings. |
| Persistence | `core/storage/` | The JSON files listed above. |
| Theme | `styles/theme.py` | One `COLORS` dict; every UI file imports from here. |
| UI | `ui/` | PyQt5 widgets. All git work runs on background threads. |

Two rules the codebase depends on:

- **`core/ops` functions never raise.** They return `(bool, str)` and clean up after
  themselves on failure (aborting an in-progress merge, unstaging) so the repo is never
  left half-done.
- **No git work on the GUI thread.** Everything goes through a `QThread` worker or a
  daemon thread, and results come back over `pyqtSignal`.

`.claude/CLAUDE.md` has the detailed architecture notes — threading rules, the lane
algorithm, diverged-branch handling, and the action matrix for the detail panel.

## Contributing

There's no linter config; match the surrounding style. Diagnostic `print()` calls are
the project's debugging tool of choice — use them freely while working, then take them
out before committing.
