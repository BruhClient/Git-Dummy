"""
Pure helpers for the live suite: no fixtures, no state, no network of their own.

They live here rather than in `conftest.py` so the live tests can import them by an
unambiguous name. `from conftest import ...` resolves to whichever conftest pytest
put on sys.path first, which is a coin toss worth not tossing.
"""
from __future__ import annotations

import os
import time

# Everything the live suite creates on GitHub carries this prefix, and the sweep in
# conftest.py deletes anything wearing it. It must never collide with a real branch.
PREFIX = "live-verify/"

FIXTURE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                           "fixtures", "github")


# ── scrubbing ─────────────────────────────────────────────────────────────────
#
# Recorded payloads keep only the fields the app actually reads. That is partly
# hygiene — no tokens, no unrelated account data in the repo — and partly honesty: a
# fixture containing fields nothing consumes invites tests that assert on them.

_PR_KEYS      = ("number", "state", "title", "merged_at", "created_at", "draft",
                 "merged")
_REVIEW_KEYS  = ("state", "body", "submitted_at")
_FILE_KEYS    = ("filename", "status", "patch", "additions", "deletions")
_COMMENT_KEYS = ("body", "created_at", "path", "line", "diff_hunk")


def _user(obj) -> dict | None:
    """`user` is null on reviews by deleted accounts — that null is worth keeping."""
    u = (obj or {}).get("user")
    return {"login": u.get("login", "")} if isinstance(u, dict) else None


def _pick(obj: dict, keys: tuple) -> dict:
    out = {k: obj.get(k) for k in keys if k in obj}
    if "user" in obj:
        out["user"] = _user(obj)
    return out


def scrub_pr(pr: dict) -> dict:
    out = _pick(pr or {}, _PR_KEYS)
    for side in ("head", "base"):
        if isinstance((pr or {}).get(side), dict):
            out[side] = {"ref": pr[side].get("ref", "")}
    return out


def scrub_review(rev: dict) -> dict:
    return _pick(rev or {}, _REVIEW_KEYS)


def scrub_file(f: dict) -> dict:
    return _pick(f or {}, _FILE_KEYS)


def scrub_comment(c: dict) -> dict:
    return _pick(c or {}, _COMMENT_KEYS)


# ── waiting ───────────────────────────────────────────────────────────────────

def wait_for(predicate, timeout: float = 20.0, interval: float = 1.0):
    """
    Poll until `predicate()` is truthy.

    GitHub is eventually consistent: a branch a push just created is not always
    visible to the pulls API on the very next request, and `mergeable` is computed
    asynchronously and comes back null until it isn't. Without this the lifecycle
    tests fail perhaps one run in ten for reasons that have nothing to do with the
    app — and a flaky test gets ignored, which is worse than no test.
    """
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    return last
