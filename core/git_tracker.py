from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import git  # gitpython

from core.ops.base_ops import _POPEN_FLAGS


@dataclass
class CommitInfo:
    sha: str
    short_sha: str
    message: str
    author: str
    author_email: str
    date: datetime
    branch: str
    tags: list[str] = field(default_factory=list)
    parents: list[str] = field(default_factory=list)

    @property
    def date_str(self) -> str:
        return self.date.strftime("%Y-%m-%d %H:%M")

    @property
    def relative_date(self) -> str:
        delta = datetime.now() - self.date.replace(tzinfo=None)
        s = delta.total_seconds()
        if s < 60:
            return "just now"
        if s < 3600:
            return f"{int(s // 60)}m ago"
        if s < 86400:
            return f"{int(s // 3600)}h ago"
        if s < 86400 * 7:
            return f"{int(s // 86400)}d ago"
        if s < 86400 * 30:
            return f"{int(s // (86400 * 7))}w ago"
        if s < 86400 * 365:
            return f"{int(s // (86400 * 30))}mo ago"
        return f"{int(s // (86400 * 365))}y ago"


def _commit_info_from_gitpython(c, tag_map: dict[str, list[str]], branch: str = "") -> "CommitInfo":
    return CommitInfo(
        sha=c.hexsha,
        short_sha=c.hexsha[:7],
        message=c.message.strip().splitlines()[0],
        author=c.author.name or "",
        author_email=c.author.email or "",
        date=datetime.fromtimestamp(c.committed_date),
        branch=branch,
        tags=tag_map.get(c.hexsha, []),
        parents=[p.hexsha for p in c.parents],
    )


class GitTracker:
    """
    Thin wrapper around gitpython that reads commit history from a local repo.

    All methods are synchronous — call from a worker thread if needed to keep
    the UI responsive on large histories.
    """

    def __init__(self, repo_path: str):
        self._path = repo_path
        self._repo: Optional[git.Repo] = None

    def open(self):
        self._repo = git.Repo(self._path)

    def close(self):
        if self._repo:
            self._repo.close()
            self._repo = None

    @property
    def repo_name(self) -> str:
        return os.path.basename(self._path)

    @property
    def active_branch(self) -> str:
        try:
            return self._repo.active_branch.name
        except TypeError:
            return "No branch"

    def head_sha(self) -> str:
        # Use subprocess instead of GitPython to avoid stale in-memory cache
        # after subprocess-based git checkouts (same reason _local_tip_shas uses
        # git for-each-ref rather than GitPython branch objects).
        try:
            r = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self._path, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10,
                creationflags=_POPEN_FLAGS,
            )
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""

    def operation_in_progress(self) -> str:
        """Return the name of any ongoing git operation, or '' if none."""
        if not self._repo:
            return ""
        gd = self._repo.git_dir
        checks = [
            ("MERGE_HEAD",       "Merging"),
            ("CHERRY_PICK_HEAD", "Cherry-picking"),
            ("REVERT_HEAD",      "Reverting"),
            ("BISECT_LOG",       "Bisecting"),
        ]
        for filename, label in checks:
            if os.path.exists(os.path.join(gd, filename)):
                return label
        return ""

    def branches(self) -> list[str]:
        return [b.name for b in self._repo.branches]

    def _build_tag_map(self) -> dict[str, list[str]]:
        """Build sha -> [tag names] for the currently open repo."""
        tag_map: dict[str, list[str]] = {}
        for tag in self._repo.tags:
            tag_map.setdefault(tag.commit.hexsha, []).append(tag.name)
        return tag_map

    def commits(self, branch: str = "HEAD", max_count: int = 500) -> list[CommitInfo]:
        """Return up to max_count commits from the given branch/ref."""
        if not self._repo:
            return []

        tag_map = self._build_tag_map()

        results: list[CommitInfo] = []
        try:
            for c in self._repo.iter_commits(branch, max_count=max_count):
                results.append(_commit_info_from_gitpython(c, tag_map, branch))
        except git.GitCommandError:
            pass

        return results

    def total_commit_count(self) -> int:
        """
        True number of commits across every ref.

        graph_commits() caps what it loads, and without this the UI has no way to
        say how much it isn't showing. `git rev-list --count --all` only walks the
        object graph, so it stays cheap even on a large history.
        """
        try:
            r = subprocess.run(
                ["git", "rev-list", "--count", "--all"],
                cwd=self._path, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15,
                creationflags=_POPEN_FLAGS,
            )
            if r.returncode == 0:
                return int((r.stdout or "").strip() or 0)
        except Exception:
            pass
        return 0

    def graph_commits(self, max_count: int = 600) -> tuple[list["CommitInfo"], dict[str, list[str]], set[str], set[str], int]:
        """
        Returns (commits, branch_tip_map, local_only, remote_origin_shas, total)
        for the spatial canvas, where `total` is the full commit count in the repo
        regardless of max_count.

        Remote (origin) is always the source of truth.  Falls back to local
        branches only if the repo has no remotes configured.

        Uses git's --date-order across ALL refs at once so commits arrive in
        true topological order (children before parents), which the streaming
        lane algorithm in ui/canvas/lane_algorithm.py requires.
        """
        if not self._repo:
            return [], {}, set(), set(), 0

        tag_map = self._build_tag_map()

        # ── Collect refs (iter_name, display_name, tip_sha) ──────────────
        ref_list: list[tuple[str, str, str]] = []

        remotes_map = {r.name: r for r in self._repo.remotes}
        chosen = remotes_map.get("origin") or next(iter(remotes_map.values()), None)
        if chosen:
            # Guarded like the local-branch read below. This was the only call in
            # the method without one, so a 5s timeout (or a folder that moved) threw
            # straight out of graph_commits and collapsed the whole load into the
            # generic "Couldn't read this repository" toast.
            _ref_out = ""
            try:
                _ref_r = subprocess.run(
                    ["git", "for-each-ref",
                     f"refs/remotes/{chosen.name}/",
                     "--format=%(refname:short) %(objectname)"],
                    cwd=self._path, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=5,
                    creationflags=_POPEN_FLAGS,
                )
                _ref_out = _ref_r.stdout or ""
            except Exception:
                pass
            _prefix = chosen.name + "/"
            for _line in _ref_out.strip().splitlines():
                try:
                    _full, _sha = _line.strip().split()
                    _remote_head = _full[len(_prefix):]
                    if _remote_head and _remote_head != "HEAD":
                        ref_list.append((_full, _remote_head, _sha))
                except Exception:
                    pass

        # Capture the ground-truth remote tip SHAs before local branches are appended.
        remote_origin_shas: set[str] = {sha for _, _, sha in ref_list}

        local_only: set[str] = set()

        # Read local branches via subprocess — GitPython caches hexsha in
        # memory and returns stale values after back-to-back operations.
        _local_branches: list[tuple[str, str]] = []  # (name, sha)
        try:
            _local_r = subprocess.run(
                ["git", "for-each-ref",
                 "--format=%(refname:short) %(objectname)", "refs/heads/"],
                cwd=self._path, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=5,
                creationflags=_POPEN_FLAGS,
            )
            for _ln in (_local_r.stdout or "").strip().splitlines():
                try:
                    _name, _sha = _ln.strip().split()
                    _local_branches.append((_name, _sha))
                except Exception:
                    pass
        except Exception:
            pass

        # Fall back to local branches if no remote refs are available
        if not ref_list:
            for _name, _sha in _local_branches:
                ref_list.append((_name, _name, _sha))
                # Only mark as local_only if there is genuinely no remote.
                # If a remote exists but has no cached refs (not yet fetched),
                # we don't know whether the branch is on remote or not.
                if not chosen:
                    local_only.add(_name)
        else:
            # Include local branches that are ahead of (or have no) remote
            # counterpart.  Compare each branch against its OWN remote SHA
            # rather than the global remote_tip_shas set — using the set was
            # wrong because a local branch whose SHA coincides with a *different*
            # remote branch's tip would be silently dropped, causing _compute_lanes
            # to assign that commit to the wrong lane (Bug C-1).
            remote_sha_by_name: dict[str, str] = {}
            for _, display, sha in ref_list:
                remote_sha_by_name.setdefault(display, sha)  # first entry wins
            for _name, _sha in _local_branches:
                own_remote_sha = remote_sha_by_name.get(_name)
                if own_remote_sha is not None:
                    if _sha != own_remote_sha:
                        ref_list.append((_name, _name, _sha))
                else:
                    ref_list.append((_name, _name, _sha))
                    local_only.add(_name)

        if not ref_list:
            return [], {}, set(), set(), 0

        # ── branch_tip_map ────────────────────────────────────────────────
        branch_tip_map: dict[str, list[str]] = {}
        for _, display_name, tip_sha in ref_list:
            branch_tip_map.setdefault(tip_sha, []).append(display_name)

        # Stabilise name order: non-local-only names first so _compute_lanes
        # always picks the pushed branch's name for shared-tip SHAs (e.g. when
        # a new local branch is created at the same commit as an existing pushed
        # branch).  False < True, so pushed names sort before local-only names.
        for sha in branch_tip_map:
            branch_tip_map[sha].sort(key=lambda n: n in local_only)

        # ── Single topological traversal across all refs ──────────────────
        # Passing a list of ref names to iter_commits issues:
        #   git rev-list ref1 ref2 ... --date-order
        # giving TRUE topological order (children always before parents).
        iter_refs = [r[0] for r in ref_list]
        try:
            raw = list(self._repo.iter_commits(iter_refs, date_order=True, max_count=max_count))
        except Exception:
            raw = []

        commits: list[CommitInfo] = [_commit_info_from_gitpython(c, tag_map) for c in raw]

        # Only pay for the count when the cap could actually have bitten.
        total = self.total_commit_count() if len(commits) >= max_count else len(commits)

        return commits, branch_tip_map, local_only, remote_origin_shas, total

    def fetch(self) -> bool:
        """Fetch from origin. Returns True if refs changed."""
        if not self._repo or not self.has_remote():
            return False
        try:
            remote = next(iter(self._repo.remotes))
            old = {ref.name: ref.commit.hexsha for ref in remote.refs}
            # Every fetch in core/ops carries a timeout; this one runs on the 30s
            # background poll, so without one a hung network wedges that thread for
            # the rest of the session and every later poll short-circuits on
            # isRunning() — remote updates just stop, silently.
            remote.fetch(kill_after_timeout=30)
            new = {ref.name: ref.commit.hexsha for ref in remote.refs}
            return old != new
        except Exception:
            return False

    def fetch_with_author(self) -> tuple[bool, str, str]:
        """Fetch from origin.
        Returns (changed, best_guess_author, error). best_guess_author is the
        commit-author of the new tip on the first changed ref — a heuristic
        for 'who pushed'. Empty string when unknown.

        A failed fetch used to come back as (False, "") — indistinguishable from
        "nothing changed", so a network problem silently looked like being up to date.
        """
        if not self._repo or not self.has_remote():
            return False, "", ""
        try:
            remote = next(iter(self._repo.remotes))
            old = {ref.name: ref.commit.hexsha for ref in remote.refs}
            # Every fetch in core/ops carries a timeout; this one runs on the 30s
            # background poll, so without one a hung network wedges that thread for
            # the rest of the session and every later poll short-circuits on
            # isRunning() — remote updates just stop, silently.
            remote.fetch(kill_after_timeout=30)
            new = {ref.name: ref.commit.hexsha for ref in remote.refs}
            changed = old != new
            author = ""
            if changed:
                for ref in remote.refs:
                    if ref.name in old and old[ref.name] != new.get(ref.name, ""):
                        try:
                            author = ref.commit.author.name
                        except Exception:
                            pass
                        break
            return changed, author, ""
        except Exception as e:
            return False, "", str(e) or e.__class__.__name__

    def get_unpushed_shas(self) -> set[str]:
        """Return commit SHAs reachable from local branches but not from any remote ref."""
        if not self._repo or not self.has_remote():
            return set()
        import subprocess
        try:
            r = subprocess.run(
                ["git", "rev-list", "--branches", "--not", "--remotes"],
                cwd=self._path,
                capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
                creationflags=_POPEN_FLAGS,
            )
            if r.returncode == 0:
                return {s for s in r.stdout.strip().splitlines() if s}
        except Exception:
            pass
        return set()

    def repo_visibility(self, token: str) -> tuple[str, bool]:
        """Return (visibility, can_push). Visibility is 'private', 'public', 'not_found', or ''."""
        import re, requests as req
        if not self._repo or not self.has_remote():
            return "", False
        try:
            url = self._repo.remote("origin").url
            m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", url)
            if not m:
                return "", False
            owner, repo = m.group(1), m.group(2)
            r = req.get(
                f"https://api.github.com/repos/{owner}/{repo}",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                timeout=8,
            )
            if r.status_code == 200:
                data = r.json()
                vis = "private" if data.get("private") else "public"
                can_push = data.get("permissions", {}).get("push", False)
                return vis, can_push
            if r.status_code == 404:
                return "not_found", False
        except Exception:
            pass
        return "", False

    def repo_owner(self) -> str:
        """Return the GitHub username that owns the remote repo, or ''."""
        import re
        if not self._repo or not self.has_remote():
            return ""
        try:
            url = self._repo.remote("origin").url
            m = re.search(r"github\.com[:/]([^/]+)/", url)
            return m.group(1) if m else ""
        except Exception:
            return ""

    def remote_url(self) -> str:
        """Return the GitHub HTTPS URL for origin, or empty string."""
        if not self._repo or not self.has_remote():
            return ""
        try:
            url = self._repo.remote("origin").url
            if url.startswith("git@github.com:"):
                url = "https://github.com/" + url[len("git@github.com:"):].removesuffix(".git")
            elif url.endswith(".git"):
                url = url.removesuffix(".git")
            return url
        except Exception:
            return ""

    def has_remote(self) -> bool:
        return bool(self._repo and self._repo.remotes)

    def graph_commits_local(self, max_count: int = 600) -> tuple[list["CommitInfo"], dict[str, list[str]]]:
        """Same as graph_commits but reads local branches only."""
        if not self._repo:
            return [], {}

        tag_map = self._build_tag_map()

        ref_list: list[tuple[str, str, str]] = []
        for b in self._repo.branches:
            try:
                ref_list.append((b.name, b.name, b.commit.hexsha))
            except Exception:
                pass

        if not ref_list:
            return [], {}

        branch_tip_map: dict[str, list[str]] = {}
        for _, display_name, tip_sha in ref_list:
            branch_tip_map.setdefault(tip_sha, []).append(display_name)

        iter_refs = [r[0] for r in ref_list]
        try:
            raw = list(self._repo.iter_commits(iter_refs, date_order=True, max_count=max_count))
        except Exception:
            raw = []

        commits: list[CommitInfo] = [_commit_info_from_gitpython(c, tag_map) for c in raw]

        return commits, branch_tip_map

    def get_collaborators(self, token: str) -> list[dict]:
        """
        Fetch contributors for this repo from GitHub's API.
        Returns a list of dicts: {login, avatar_url, contributions, gh_name, role}.
        role is one of: "admin", "maintain", "write" (owner is resolved in commit_view).
        Returns [] if the repo has no GitHub remote or the request fails.
        """
        import re, requests as req

        if not self._repo:
            return []

        try:
            url = self._repo.remote("origin").url
        except Exception:
            return []

        # Parse owner/repo from HTTPS or SSH remote URL
        m = re.match(r"https://github\.com/([^/]+)/([^/]+?)(?:\.git)?$", url)
        if not m:
            m = re.match(r"git@github\.com:([^/]+)/([^/]+?)(?:\.git)?$", url)
        if not m:
            return []

        owner, repo = m.group(1), m.group(2)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        try:
            resp = req.get(
                f"https://api.github.com/repos/{owner}/{repo}/contributors",
                headers=headers,
                params={"per_page": 50},
                timeout=10,
            )
            if resp.status_code != 200:
                return []
            contributors = resp.json()
        except Exception:
            return []

        # Fetch collaborator roles from GitHub's collaborators API (requires write access)
        role_map: dict[str, str] = {}
        try:
            collab_resp = req.get(
                f"https://api.github.com/repos/{owner}/{repo}/collaborators",
                headers=headers,
                params={"affiliation": "direct", "per_page": 100},
                timeout=10,
            )
            if collab_resp.status_code == 200:
                for c in collab_resp.json():
                    login = c.get("login", "")
                    perms = c.get("permissions", {})
                    role_name = c.get("role_name", "")
                    if perms.get("admin") or role_name == "admin":
                        role_map[login] = "admin"
                    elif perms.get("maintain") or role_name == "maintain":
                        role_map[login] = "maintain"
                    else:
                        role_map[login] = "write"
        except Exception:
            pass

        # Enrich each contributor with their GitHub display name and role (parallel fetches)
        import concurrent.futures

        def _fetch_gh_name(collab):
            login = collab.get("login", "")
            try:
                r = req.get(
                    f"https://api.github.com/users/{login}",
                    headers=headers,
                    timeout=5,
                )
                if r.status_code == 200:
                    gh_name = r.json().get("name") or ""
                    return {**collab, "gh_name": gh_name,
                            "role": role_map.get(login, "contributor")}
            except Exception:
                pass
            return {**collab, "gh_name": "", "role": role_map.get(login, "contributor")}

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            enriched = list(pool.map(_fetch_gh_name, contributors))
        return enriched

    def commit_files(self, sha: str) -> list[dict]:
        """Return per-file diff info for a commit."""
        if not self._repo:
            return []
        try:
            c = self._repo.commit(sha)
            if not c.parents:
                return []

            result = []
            for d in c.parents[0].diff(c, create_patch=True):
                path = d.b_path or d.a_path or ""
                if not path:
                    continue

                if d.new_file:
                    status = "added"
                elif d.deleted_file:
                    status = "deleted"
                elif d.renamed_file:
                    status = "renamed"
                else:
                    status = "modified"

                raw = d.diff or b""
                is_binary = b"\x00" in raw[:512]

                lines, ins, dels = [], 0, 0
                if not is_binary and raw:
                    try:
                        for line in raw.decode("utf-8", errors="replace").splitlines():
                            if line.startswith("+") and not line.startswith("+++"):
                                lines.append(("added",   line[1:]))
                                ins += 1
                            elif line.startswith("-") and not line.startswith("---"):
                                lines.append(("removed", line[1:]))
                                dels += 1
                            elif line.startswith("@@"):
                                lines.append(("hunk",    line))
                            elif line.startswith(" "):
                                lines.append(("context", line[1:]))
                    except Exception:
                        is_binary = True
                        lines = []

                result.append({
                    "path":       path,
                    "name":       path.split("/")[-1],
                    "status":     status,
                    "insertions": ins,
                    "deletions":  dels,
                    "lines":      lines,
                    "is_binary":  is_binary,
                })
            return result
        except Exception:
            return []

    def commit_detail(self, sha: str) -> dict:
        """Return extended info for a single commit (full message)."""
        if not self._repo:
            return {}
        try:
            c = self._repo.commit(sha)
            return {
                "sha":    sha,
                "message": c.message.strip(),
                "author": c.author.name,
                "author_email": c.author.email,
                "date":   datetime.fromtimestamp(c.committed_date).strftime("%Y-%m-%d %H:%M:%S"),
                "parents": [p.hexsha[:7] for p in c.parents],
            }
        except Exception:
            return {}
