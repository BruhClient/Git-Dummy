"""
Fabricated data for the guided simulation.

Nothing in here touches git, the filesystem, or the network — every value is
invented so the tour can render a convincing project without a real repo.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from core.git_tracker import CommitInfo

REPO_NAME    = "recipe-app"
REPO_URL     = "https://github.com/you/recipe-app"
REPO_PATH    = "C:/Users/you/Projects/recipe-app"
DESKTOP_PATH = "C:/Users/you/Desktop"
MAIN_BRANCH  = "main"
FEAT_BRANCH  = "add-login-page"

YOU          = "You"
COLLAB_A     = "Priya Raman"
COLLAB_B     = "Marco Silva"


def _sha(n: int) -> str:
    """A deterministic, obviously-fake 40-char sha."""
    return f"{n:040x}"


# Commit ids, oldest first — referenced by name below so the graph is readable.
C1, C2, C3, C4, C5, C6, C7, C8 = (_sha(i) for i in range(1, 9))
F1, F2, F3                     = (_sha(i) for i in range(21, 24))


def _c(sha: str, msg: str, author: str, days: int, parents: list[str]) -> CommitInfo:
    return CommitInfo(
        sha=sha,
        short_sha=sha[:7],
        message=msg,
        author=author,
        author_email=f"{author.split()[0].lower()}@example.com",
        date=datetime.now() - timedelta(days=days, hours=days * 2 % 7),
        branch="",                      # filled in by the lane algorithm
        parents=parents,
    )


def demo_commits() -> list[CommitInfo]:
    """
    A small but complete history — every visual the tour explains is present:
    a branch that forks and merges back, unpushed commits, a HEAD, a stash.

    Returned newest-first, which is the --topo-order the canvas expects.
    """
    return [
        _c(C8, "Fix the logo size",             YOU,      0,  [C7]),
        _c(C7, "Add a footer",                  YOU,      1,  [C6]),
        _c(C6, "Tidy up the header",            YOU,      2,  [C5]),
        _c(C5, f"Merge {FEAT_BRANCH} into main", YOU,     3,  [C4, F3]),
        _c(C4, "Update the README",             YOU,      4,  [C3]),
        _c(F3, "Check the email format",        COLLAB_A, 5,  [F2]),
        _c(F2, "Add the password field",        COLLAB_A, 6,  [F1]),
        _c(F1, "Start the login page",          COLLAB_B, 7,  [C3]),
        _c(C3, "Fix the ingredient spacing",    YOU,      9,  [C2]),
        _c(C2, "Add the recipe list",           COLLAB_B, 11, [C1]),
        _c(C1, "Start the project",             YOU,      14, []),
    ]


# ── Canvas inputs ────────────────────────────────────────────────────────────

def demo_branch_tip_map() -> dict[str, list[str]]:
    return {C8: [MAIN_BRANCH], F3: [FEAT_BRANCH]}


DEMO_LOCAL_TIPS  = {C8, F3}
DEMO_UNPUSHED    = {C7, C8}          # hollow nodes — not uploaded yet
DEMO_HEAD        = C8                # red ring — "you are here"
DEMO_STASH       = {C8}              # amber dot — unsaved work
DEMO_YOU_SHAS    = {C1, C3, C4, C5, C6, C7, C8}

# The commit the tour opens the detail panel on.
FOCUS_SHA        = C6


def demo_commit(sha: str) -> CommitInfo:
    for c in demo_commits():
        if c.sha == sha:
            return c
    raise KeyError(sha)


# ── Detail-panel inputs ──────────────────────────────────────────────────────

def demo_detail(sha: str) -> dict:
    return {"message": demo_commit(sha).message}


def _file(path: str, status: str, lines: list[tuple[str, str]]) -> dict:
    """Same shape core/ops/diff_ops builds: path, name, status, counts, lines."""
    return {
        "path":       path,
        "name":       path.split("/")[-1],
        "status":     status,
        "insertions": sum(1 for k, _ in lines if k == "added"),
        "deletions":  sum(1 for k, _ in lines if k == "removed"),
        "is_binary":  False,
        "lines":      lines,
    }


def demo_files() -> list[dict]:
    """
    Three changed files with real diff lines, so clicking one during the tour
    opens a genuine before/after view rather than an empty panel.
    """
    return [
        _file("src/header.css", "modified", [
            ("hunk",    "@@ -12,7 +12,9 @@"),
            ("removed", "  padding: 8px 12px;"),
            ("removed", "  font-size: 14px;"),
            ("added",   "  padding: 12px 20px;"),
            ("added",   "  font-size: 16px;"),
            ("added",   "  letter-spacing: 0.2px;"),
        ]),
        _file("src/header.html", "modified", [
            ("hunk",    "@@ -3,3 +3,3 @@"),
            ("removed", '  <h1 class="title">Recipes</h1>'),
            ("added",   '  <h1 class="title">My Recipes</h1>'),
        ]),
        _file("src/logo.svg", "added", [
            ("hunk",  "@@ -0,0 +1,4 @@"),
            ("added", '<svg viewBox="0 0 32 32">'),
            ("added", '  <circle cx="16" cy="16" r="14" />'),
            ("added", "</svg>"),
        ]),
    ]


# ── Projects-page inputs ─────────────────────────────────────────────────────

# Matches RepoCard._on_stats(stars, watchers, forks, commits, visibility)
DEMO_CARD_STATS = (4, 2, 1, 11, "Public")


# ── Pull-request inputs ──────────────────────────────────────────────────────

def _iso(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def demo_prs() -> list[dict]:
    """
    Shaped like the GitHub pull-request objects the PR panel renders.
    avatar_url is left empty so the avatar cache falls back to initials
    instead of fetching an image.
    """
    return [
        {
            "number": 12,
            "title": "Add the login page",
            "state": "open",
            "draft": False,
            "merged_at": None,
            "created_at": _iso(2),
            "updated_at": _iso(1),
            "body": "Adds a login form with an email and a password field.",
            "user": {"login": "priya", "avatar_url": ""},
            "head": {"ref": FEAT_BRANCH, "sha": F3},
            "base": {"ref": MAIN_BRANCH},
            "comments": 2,
            "additions": 84,
            "deletions": 6,
            "changed_files": 3,
        },
        {
            "number": 11,
            "title": "Fix the ingredient spacing",
            "state": "open",
            "draft": False,
            "merged_at": None,
            "created_at": _iso(4),
            "updated_at": _iso(3),
            "body": "Tightens the spacing between ingredients in the recipe list.",
            "user": {"login": "marco", "avatar_url": ""},
            "head": {"ref": "fix-spacing", "sha": C3},
            "base": {"ref": MAIN_BRANCH},
            "comments": 0,
            "additions": 11,
            "deletions": 9,
            "changed_files": 1,
        },
    ]


def demo_github_repos() -> list[dict]:
    """
    Stands in for the GitHub account listing, in the shape the real dialog
    expects. recipe-app comes first so the tour's project is the one on top.
    """
    return [
        {"name": REPO_NAME,       "private": False,
         "clone_url": REPO_URL + ".git",                  "updated_at": _iso(2)},
        {"name": "portfolio-site", "private": False,
         "clone_url": "https://github.com/you/portfolio-site.git",
         "updated_at": _iso(9)},
        {"name": "school-notes",   "private": True,
         "clone_url": "https://github.com/you/school-notes.git",
         "updated_at": _iso(31)},
        {"name": "photo-sorter",   "private": False,
         "clone_url": "https://github.com/you/photo-sorter.git",
         "updated_at": _iso(96)},
    ]
