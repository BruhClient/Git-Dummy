"""
Plain-language translations of git and GitHub failures.

The app is for people who don't know git, and a failure is the moment that
premise is tested hardest: it is exactly when git's own vocabulary — "non-fast-forward",
"refusing to allow", "dubious ownership" — reaches someone who has no way to act on it.

Three kinds of string arrive here, because `core/ops` returns all three:

* **Sentinels** (`repo_missing`, `timed_out`) — not prose. Shown untranslated they
  read as `repo_missing`, so every path that puts `err` in front of a user has to
  come through here.
* **Prose `core/ops` already wrote** ("You're not on a branch right now.") — passes
  through untouched, because no pattern matches it.
* **Raw git stderr** — what `_run` hands back on a non-zero exit. This is what the
  pattern table is for.

Deliberately Qt-free and dependency-free so it can be unit-tested offline, and so the
dialogs can share it with the graph page rather than each growing their own chain of
`if "denied" in err.lower()`.

**An unrecognised failure is never relabelled.** The catch-all appends what git
actually said rather than guessing "check your connection" — a confident wrong answer
is worse than an honest unclassified one, and this app has already shipped that bug
twice (a dropped auth header and a stalled poll, both reported as network trouble).
"""

from __future__ import annotations

from core.ops.base_ops import REPO_MISSING

REPO_MISSING_MSG = (
    "This project's folder isn't where the app left it — it may have been moved, "
    "renamed, or deleted, or a sync app like OneDrive may still be working on it. "
    "Nothing was changed. Find the folder, then add the project again."
)

#: Prefix for the verbatim git text appended to an unclassified failure.
DETAIL_PREFIX = "Git said: "

#: Git can be long-winded (a rejected push prints a whole table). Enough to identify
#: the failure in a bug report, not enough to bury the sentence above it.
DETAIL_LIMIT = 200

# Exact matches. Order is irrelevant here but matters against the patterns below:
# REPO_MISSING must never fall through to the "timed out" reading, or someone goes
# looking at their internet connection for a folder that moved.
_SENTINELS = {
    REPO_MISSING: REPO_MISSING_MSG,
    "timed_out": "Timed out.",
}

# (substrings, message) — first match wins, so the order below is the specification.
# Every message names the next thing to do, because "what went wrong" without "what
# now" leaves a beginner exactly as stuck as the raw error did.
_PATTERNS: list[tuple[tuple[str, ...], str]] = [
    # ── Permissions and sign-in ───────────────────────────────────────────────
    # Before the generic permission rules: a workflow rejection also says "refusing
    # to allow", and the fix is a specific one no other permission error shares.
    (("workflow",),
     "This change touches a GitHub Actions file, which needs extra permission. "
     "Create a new token with the 'workflow' box ticked, then update it in Settings."),

    (("refusing to allow", "scope"),
     "Your token doesn't have permission for this. Create a new token with the "
     "'repo' box ticked and update it in Settings."),

    # Reached GitHub and was turned away — nothing to do with the network, which is
    # what this used to be reported as.
    (("could not read username", "authentication failed", "terminal prompts disabled",
      "invalid username or password", "bad credentials", "401"),
     "GitHub didn't accept your sign-in. Your token may have expired — "
     "update it in Settings."),

    (("protected branch", "gh006"),
     "This branch is protected on GitHub, so it can't be changed directly. "
     "Open a pull request instead."),

    (("permission", "denied", "403"),
     "You don't have write access to this repository."),

    # ── Finding things ────────────────────────────────────────────────────────
    # "not found" rather than "repository not found": git puts the URL in between
    # ("fatal: repository 'https://…' not found"). Safe this late in the table —
    # the auth and permission rules above already answer the 401/403 cases that
    # GitHub also reports as a missing repository to hide its existence.
    (("not found", "404"),
     "That repository doesn't exist, or your account can't see it. "
     "Check the link and that you have access."),

    (("dubious ownership",),
     "Git won't open this folder because Windows says it belongs to a different "
     "user account. This usually happens on a shared or synced drive."),

    # ── Out of step with the remote ───────────────────────────────────────────
    # "diverg", not "diverge": git says "Diverging branches can't be fast-forwarded"
    # when a --ff-only pull hits a diverged branch, and "diverge" is not a substring
    # of "diverging". The needle matched "have diverged" from status and nothing else,
    # so the one failure this rule exists for — Pull on a branch that moved on both
    # sides — fell through to the catch-all and handed the user git's hint block.
    (("non-fast-forward", "rejected", "fetch first", "diverg",
      "not possible to fast-forward"),
     "Your copy and GitHub's have both moved on since you last synced. "
     "Use Sync with remote to combine them, then try again."),

    (("unrelated histories",),
     "These two branches don't share any history, so git can't tell how to combine "
     "them. They were probably started as separate projects."),

    # ── Local work in the way ─────────────────────────────────────────────────
    (("would be overwritten", "local changes", "please commit your changes",
      "unstaged changes"),
     "You have unsaved edits that clash with this. Use Save Changes first, "
     "then try again."),

    (("conflict",),
     "The same lines were changed in both versions, so they have to be sorted out "
     "one at a time."),

    (("already exists",),
     "That name is already taken — pick a different one."),

    (("index.lock", "unable to create", "another git process"),
     "Another git operation is still running on this project. Wait a moment and "
     "try again."),

    (("no space left", "disk full"),
     "Your disk is full, so nothing could be written. Free up some space and try again."),

    # ── Network ───────────────────────────────────────────────────────────────
    # Last of the classified rules: "unable to access" appears in auth failures too,
    # and those are answered above.
    (("could not resolve host", "unable to access", "network is unreachable",
      "connection timed out", "operation timed out", "connection refused"),
     "Can't reach GitHub — check your internet connection and try again."),
]


# Prefixes git puts on its own output. A string carrying one of these was written by
# git, not by us, however much of a sentence the rest of it looks like.
_GIT_PREFIXES = ("fatal:", "error:", "warning:", "hint:", "remote:", "usage:", "git:", "!")


def _looks_like_prose(err: str) -> bool:
    """
    True for a finished sentence `core/ops` wrote itself.

    Several ops answer with copy that is already aimed at this audience
    ("You're not on a branch right now."). Those must reach the user as written —
    running them through the table risks trading a specific message for a generic
    one, and running them through the catch-all attributes our own words to git.
    """
    text = (err or "").strip()
    if not text or "\n" in text or len(text) > DETAIL_LIMIT:
        return False
    if text.lower().startswith(_GIT_PREFIXES):
        return False
    return text[0].isupper() and text[-1] in ".!?"


def _detail(err: str) -> str:
    """Git's own words, whitespace-collapsed and capped. Empty if there are none."""
    return " ".join((err or "").split())[:DETAIL_LIMIT]


def friendly_error(err: str, fallback: str, *, detail: bool = True) -> str:
    """
    Turn whatever `core/ops` returned into something a beginner can act on.

    `fallback` is what to say when nothing matches — phrase it for the operation that
    failed ("Couldn't switch branch."), not for the error, since the error is appended
    after it. Pass ``detail=False`` where the caller has nowhere to put two sentences.
    """
    if err in _SENTINELS:
        return _SENTINELS[err]

    if _looks_like_prose(err):
        return err.strip()

    lowered = (err or "").lower()
    for needles, message in _PATTERNS:
        if any(n in lowered for n in needles):
            return message

    # Unclassified. Say which operation failed, then hand over git's own words rather
    # than inventing a cause for it.
    text = _detail(err)
    if not detail or not text:
        return fallback
    if not fallback:
        return text
    return f"{fallback}\n\n{DETAIL_PREFIX}{text}"
