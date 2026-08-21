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

This default run never touches the network and uses an isolated `HOME`.

### Live GitHub tests

`tests/live/` talks to the real GitHub API. It is **excluded by default** (see
`pytest.ini`) and skips entirely without a token, so the command above stays offline.

```bash
export GITDUMMY_LIVE_TOKEN=...            # PAT with repo + read:user
python -m pytest tests/ -m live -v
```

| Variable | Purpose |
|---|---|
| `GITDUMMY_LIVE_TOKEN` | The account under test. Without it, every live test skips. |
| `GITDUMMY_LIVE_TOKEN_2` | A **second** account. Without it, five tests skip — see below. |
| `GITDUMMY_LIVE_REPO` | Repo to run against, `owner/name`. Defaults to `BruhClient/test`. |
| `GITDUMMY_RECORD=1` | Re-record `tests/fixtures/github/*.json` from the live responses. |

These tests exist because the mocked GitHub payloads elsewhere in the suite were
written by hand: the same person wrote both the fake response and the assertion about
it, so the pair can be self-consistently wrong while showing green. The live run
captures real payloads into `tests/fixtures/github/`, and
`tests/test_recorded_payloads.py` replays them offline — those are the only tests here
whose inputs are evidence rather than assumption.

Everything the live suite creates on GitHub is named `live-verify/*`, deleted in a
`finally`, and swept again at the start of the next run so an interrupted run cannot
leave litter behind. Pull requests are opened against a throwaway `live-verify/*` base
branch, never `main`.

**Still unverified.** These five need a second GitHub account and report as *skipped*,
not passed, until `GITDUMMY_LIVE_TOKEN_2` is set — GitHub will not let one account
approve its own pull request, fork its own repo, or invite itself:

- `APPROVED` / `CHANGES_REQUESTED` review states reaching the PR inbox
- a superseded "changes requested" no longer blocking a request
- sending and withdrawing a real collaborator invitation
- forking, and keeping the original repo as `upstream`
- pulling from `upstream` into a fork

### What the live pass found, and where it's covered

One defect, since fixed: `_patch_lines` (`ui/panels/pr_panel.py`) split patches on
`"\n"` alone, so a file with Windows line endings — the default for this app's
audience — kept a trailing `\r` on every diff line and Qt drew it as a stray glyph.
Regression tests live in `tests/test_recorded_payloads.py`, driven by a real recorded
CRLF patch rather than a fixture written by someone who already suspected the bug.

The hand-written review mocks turned out to be **correct**: real payloads carry
`user.login`, `state`, `submitted_at` and `body` exactly as assumed.
`test_the_hand_written_mocks_match_the_real_shape` now pins that in one place, so a
change at GitHub's end fails there instead of quietly invalidating seventeen tests.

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
  left half-done. This is enforced by a sweep in `tests/test_reliability.py` that calls
  every path-taking function against a folder that isn't there — the case that arises
  whenever someone renames or moves a project, or a sync client takes it offline. Such
  a failure comes back as the `REPO_MISSING` sentinel, kept distinct from `"timed_out"`
  so the UI doesn't blame the network for a folder that moved. Guard new `subprocess`
  calls with `_capture` (or the `_never_raises` decorator for long multi-call
  functions) rather than a bare `subprocess.run`.
- **No git work on the GUI thread.** Everything goes through a `QThread` worker or a
  daemon thread, and results come back over `pyqtSignal`. The subtle way to break this
  is to have a worker fetch *some* of what a handler needs and let the handler shell
  out for the rest while painting — which is how both the 2-second poll and the
  commit-detail panel ended up running git on the GUI thread despite each already
  having a worker. A worker should return everything its handler will need.
  `tests/test_gui_thread.py` counts main-thread subprocess spawns on those paths and
  asserts zero; when a handler reuses worker data, it must also check the data still
  describes what is on screen (the poll worker echoes back the sha it answered for).

`.claude/CLAUDE.md` has the detailed architecture notes — threading rules, the lane
algorithm, diverged-branch handling, and the action matrix for the detail panel.

## Contributing

There's no linter config; match the surrounding style. Diagnostic `print()` calls are
the project's debugging tool of choice — use them freely while working, then take them
out before committing.
