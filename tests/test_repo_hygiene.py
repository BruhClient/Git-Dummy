"""
The safety net that runs before a beginner's first `git add .`.

Getting this wrong is expensive and hard to undo: a `.env` or a 200 MB build folder
committed on day one is in the history for good, and the user who did it is the least
equipped person to remove it.
"""
from __future__ import annotations

import os

from core.ops import (scaffold_repo_hygiene, oversized_files,
                      risky_files, unpublished_risky_files, protect_files)
from core.ops.ignore_templates import detect_stack, GITATTRIBUTES

from conftest import run_git


def _write(directory: str, name: str, content: str = "x"):
    with open(os.path.join(directory, name), "w", encoding="utf-8") as f:
        f.write(content)


def _read(directory: str, name: str) -> str:
    with open(os.path.join(directory, name), encoding="utf-8") as f:
        return f.read()


def _clear(directory: str):
    for existing in os.listdir(directory):
        target = os.path.join(directory, existing)
        if os.path.isfile(target):
            os.remove(target)


# ── detect_stack ──────────────────────────────────────────────────────────────

def test_marker_file_beats_extension_guessing(empty_dir):
    """
    A Node project usually has a stray .py script somewhere. Matching on package.json
    rather than on file extensions is what stops it being labelled Python and given
    the wrong ignore rules.
    """
    _write(empty_dir, "package.json", "{}")
    _write(empty_dir, "script.py", "print(1)")

    label, body = detect_stack(empty_dir)
    assert label == "Node"
    assert "node_modules" in body


def test_recognises_each_supported_stack(empty_dir):
    cases = {
        "package.json": "Node",
        "Cargo.toml": "Rust",
        "go.mod": "Go",
        "pom.xml": "Java",
        "pyproject.toml": "Python",
    }
    for marker, expected in cases.items():
        _clear(empty_dir)
        _write(empty_dir, marker)
        assert detect_stack(empty_dir)[0] == expected, marker


def test_falls_back_to_extensions_when_there_is_no_marker(empty_dir):
    _write(empty_dir, "app.py", "print(1)")
    assert detect_stack(empty_dir)[0] == "Python"


def test_unknown_project_still_protects_secrets(empty_dir):
    """The generic fallback is the part that actually matters."""
    _write(empty_dir, "notes.txt", "hello")
    label, body = detect_stack(empty_dir)
    assert label == ""
    assert ".env" in body


def test_every_stack_template_includes_the_universal_rules(empty_dir):
    for marker in ("package.json", "Cargo.toml", "go.mod", "pom.xml", "pyproject.toml"):
        _clear(empty_dir)
        _write(empty_dir, marker)
        _label, body = detect_stack(empty_dir)
        assert ".env" in body, marker


def test_unreadable_directory_does_not_raise():
    label, body = detect_stack(os.path.join("does", "not", "exist"))
    assert label == ""
    assert ".env" in body


# ── scaffold_repo_hygiene ─────────────────────────────────────────────────────

def test_creates_both_files_in_a_fresh_project(empty_dir):
    _write(empty_dir, "package.json", "{}")

    created = scaffold_repo_hygiene(empty_dir)
    assert set(created) == {".gitignore", ".gitattributes"}

    with open(os.path.join(empty_dir, ".gitignore"), encoding="utf-8") as f:
        assert "node_modules" in f.read()
    with open(os.path.join(empty_dir, ".gitattributes"), encoding="utf-8") as f:
        assert "text=auto" in f.read()


def test_never_overwrites_what_the_user_already_wrote(empty_dir):
    _write(empty_dir, ".gitignore", "# mine, hands off\n")

    created = scaffold_repo_hygiene(empty_dir)
    assert ".gitignore" not in created
    assert ".gitattributes" in created

    with open(os.path.join(empty_dir, ".gitignore"), encoding="utf-8") as f:
        assert f.read() == "# mine, hands off\n"


def test_second_run_creates_nothing(empty_dir):
    scaffold_repo_hygiene(empty_dir)
    assert scaffold_repo_hygiene(empty_dir) == []


def test_never_raises_on_a_bad_path():
    assert scaffold_repo_hygiene(os.path.join("no", "such", "place")) == []


def test_gitattributes_normalises_line_endings():
    """
    Without `* text=auto` a Windows and a macOS collaborator see every line of every
    file as changed — which for a beginner looks like the tool is broken.
    """
    assert "* text=auto" in GITATTRIBUTES


def test_scaffolded_ignore_actually_works(tmp_repo):
    """Not just written — honoured by git."""
    _write(tmp_repo, "package.json", "{}")
    scaffold_repo_hygiene(tmp_repo)

    os.makedirs(os.path.join(tmp_repo, "node_modules"), exist_ok=True)
    _write(os.path.join(tmp_repo, "node_modules"), "junk.js", "// big")
    _write(tmp_repo, ".env", "SECRET=hunter2")

    status = run_git(tmp_repo, "status", "--porcelain", "--untracked-files=all").stdout
    assert "node_modules" not in status
    assert ".env\n" not in status and not status.endswith(".env")


# ── oversized_files ───────────────────────────────────────────────────────────

def _big_file(directory: str, name: str, mb: int):
    with open(os.path.join(directory, name), "wb") as f:
        f.write(b"\0" * (mb * 1024 * 1024))


def test_flags_a_file_over_the_limit(tmp_repo):
    _big_file(tmp_repo, "huge.bin", 2)

    found = oversized_files(tmp_repo, limit_mb=1)
    assert [name for name, _size in found] == ["huge.bin"]
    assert found[0][1] > 1024 * 1024


def test_ignores_files_under_the_limit(tmp_repo):
    _big_file(tmp_repo, "small.bin", 1)
    assert oversized_files(tmp_repo, limit_mb=5) == []


def test_respects_gitignore(tmp_repo):
    """
    Built on `git status`, which already honours .gitignore — so an ignored build
    folder is never reported and the warning stays believable.
    """
    _write(tmp_repo, ".gitignore", "build/\n")
    os.makedirs(os.path.join(tmp_repo, "build"), exist_ok=True)
    _big_file(os.path.join(tmp_repo, "build"), "artifact.bin", 2)

    assert oversized_files(tmp_repo, limit_mb=1) == []


def test_reports_biggest_first(tmp_repo):
    _big_file(tmp_repo, "medium.bin", 2)
    _big_file(tmp_repo, "largest.bin", 4)

    found = oversized_files(tmp_repo, limit_mb=1)
    assert [name for name, _ in found] == ["largest.bin", "medium.bin"]


def test_non_repo_returns_empty(empty_dir):
    assert oversized_files(empty_dir) == []


# ── Credential files ──────────────────────────────────────────────────────────
#
# The hole these close: the .gitignore scaffold only ever ran for brand-new or
# empty repos, so the commonest way a beginner gets a project — a teammate cloned
# it, they downloaded it — had no secret check at all. `.env` committed and pushed
# in two clicks, and the only removal tool in the app force-pushes.


def test_flags_a_loose_env_file(tmp_repo):
    _write(tmp_repo, ".env", "API_KEY=sekrit\n")
    assert risky_files(tmp_repo) == [(".env", "untracked")]


def test_flags_the_credential_names_a_beginner_actually_hits(tmp_repo):
    for name in ("id_rsa", "credentials.json", "server.pem", ".npmrc"):
        _write(tmp_repo, name)

    found = {name for name, _state in risky_files(tmp_repo)}
    assert found == {"id_rsa", "credentials.json", "server.pem", ".npmrc"}


def test_example_files_are_never_flagged(tmp_repo):
    """
    `.env.example` exists to be committed — it's the template a teammate copies.
    Warning about it every single time is how you train someone to click straight
    through the one warning that matters.
    """
    for name in (".env.example", ".env.sample", ".env.template", "id_rsa.pub"):
        _write(tmp_repo, name)
    _write(tmp_repo, ".env", "REAL=secret\n")

    assert risky_files(tmp_repo) == [(".env", "untracked")]


def test_an_already_ignored_secret_does_not_nag(tmp_repo):
    _write(tmp_repo, ".gitignore", ".env\n")
    _write(tmp_repo, ".env", "API_KEY=sekrit\n")

    assert risky_files(tmp_repo) == []


def test_only_warns_about_files_being_saved(tmp_repo):
    """The panel lets the user save a subset; the warning has to match it."""
    _write(tmp_repo, ".env")
    _write(tmp_repo, "app.py")

    assert risky_files(tmp_repo, only=["app.py"]) == []
    assert risky_files(tmp_repo, only=[".env"]) == [(".env", "untracked")]


def test_tells_untracked_tracked_and_published_apart(repo_with_remote):
    """
    Each state needs different advice, and only one of them has a real fix. Getting
    this wrong means telling someone their key is safe when it is already public.
    """
    path, _bare = repo_with_remote
    _write(path, "published.pem")
    run_git(path, "add", "."); run_git(path, "commit", "-qm", "one")
    run_git(path, "push", "-q", "origin", "main")
    _write(path, "local.pem")
    run_git(path, "add", "."); run_git(path, "commit", "-qm", "two")
    _write(path, ".env")

    assert dict(risky_files(path))[".env"] == "untracked"
    assert dict(unpublished_risky_files(path, "main")) == {"local.pem": "tracked"}


def test_the_upload_gate_sees_what_the_save_gate_cannot(repo_with_remote):
    """
    A secret committed by an older build, or by git on the command line, appears in
    neither `git status` nor the changes panel. Push is the last chance to catch it.
    """
    path, _bare = repo_with_remote
    _write(path, "id_rsa")
    run_git(path, "add", "."); run_git(path, "commit", "-qm", "oops")

    assert risky_files(path) == [], "nothing in the working tree to see"
    assert unpublished_risky_files(path, "main") == [("id_rsa", "tracked")]


def test_gitignore_alone_would_not_have_been_enough(repo_with_remote):
    """
    The headline test. Adding a path to .gitignore does *nothing* for a file git
    already tracks — it keeps committing it. An implementation that only appended a
    line would pass every other test here and still leak the key on the next save.
    """
    path, _bare = repo_with_remote
    _write(path, ".env", "API_KEY=sekrit\n")
    run_git(path, "add", "."); run_git(path, "commit", "-qm", "committed the secret")

    ok, err = protect_files(path, [".env"])
    assert ok, err

    run_git(path, "commit", "-qam", "stop tracking")
    assert run_git(path, "ls-files", ".env").stdout.strip() == "", "still tracked"
    assert run_git(path, "ls-tree", "--name-only", "HEAD", ".env").stdout.strip() == "", \
        "still in the new commit"
    assert os.path.isfile(os.path.join(path, ".env")), \
        "the user's own copy must survive — losing it would be a new kind of data loss"


def test_protecting_an_untracked_file_just_ignores_it(tmp_repo):
    _write(tmp_repo, ".env", "API_KEY=sekrit\n")

    ok, err = protect_files(tmp_repo, [".env"])

    assert ok, err
    assert ".env" in _read(tmp_repo, ".gitignore")
    assert risky_files(tmp_repo) == [], "protected, so it stops warning"


def test_keeps_what_the_user_already_wrote_in_gitignore(tmp_repo):
    _write(tmp_repo, ".gitignore", "node_modules/\n*.log\n")
    _write(tmp_repo, ".env")

    protect_files(tmp_repo, [".env"])

    body = _read(tmp_repo, ".gitignore")
    assert "node_modules/" in body and "*.log" in body, "appended, never rewritten"
    assert ".env" in body


def test_protecting_twice_changes_nothing_the_second_time(tmp_repo):
    _write(tmp_repo, ".env")
    protect_files(tmp_repo, [".env"])
    first = _read(tmp_repo, ".gitignore")

    assert protect_files(tmp_repo, [".env"]) == (True, "")
    assert _read(tmp_repo, ".gitignore") == first, "no duplicate entry"


def test_never_raises_on_bad_input(empty_dir):
    assert risky_files(empty_dir) == []
    assert unpublished_risky_files(empty_dir, "main") == []
    assert protect_files(empty_dir, []) == (True, "")
    assert protect_files(empty_dir, None) == (True, "")


# ── This repository's own hygiene ─────────────────────────────────────────────
#
# .gitignore lists __pycache__/ and *.pyc, but gitignore has no say over files
# that are already tracked. Four .pyc files got committed before it existed and
# stayed, showing up as modified after every single run. Nothing about that is
# visible in a diff of the source, so it needs a guard rather than a habit.

def test_no_compiled_python_is_tracked_in_this_repository():
    import subprocess

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    listing = subprocess.run(
        ["git", "ls-files"], cwd=root, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30,
    ).stdout.splitlines()

    junk = [f for f in listing if f.endswith(".pyc") or "__pycache__/" in f]
    assert not junk, "compiled Python is tracked:\n  " + "\n  ".join(junk)
