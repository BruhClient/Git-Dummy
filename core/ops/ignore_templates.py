"""`.gitignore` templates used when Git Dummy starts tracking a folder.

Without this, `init_repo`'s `git add .` sweeps `venv/`, `__pycache__/`, `node_modules/`
and `.env` into a beginner's very first commit. Once that is pushed, the only removal
tool in the app is Delete Snapshot, which force-pushes — so the cheapest possible fix
(never commit them at all) is the only safe one.

Detection is deliberately shallow: one pass over the top-level folder, first match
wins, universal block always appended. A wrong guess costs a harmless extra line in
.gitignore; a missed guess costs a 400 MB commit."""
from __future__ import annotations

import os

# Applies to every project regardless of language.
UNIVERSAL = """# Secrets — never commit these
.env
.env.*
*.pem
*.key

# OS clutter
.DS_Store
Thumbs.db
desktop.ini

# Editor / IDE
.vscode/
.idea/
*.swp

# Logs and temporary files
*.log
tmp/
temp/
"""

_PYTHON = """# Python
__pycache__/
*.py[cod]
*.egg-info/
.eggs/
build/
dist/
venv/
.venv/
env/
.pytest_cache/
.mypy_cache/
.coverage
htmlcov/
"""

_NODE = """# Node
node_modules/
npm-debug.log*
yarn-debug.log*
yarn-error.log*
.next/
.nuxt/
dist/
build/
.cache/
"""

_JAVA = """# Java
target/
build/
*.class
*.jar
*.war
.gradle/
"""

_RUST = """# Rust
target/
**/*.rs.bk
"""

_GO = """# Go
bin/
*.exe
*.test
vendor/
"""

_DOTNET = """# .NET
bin/
obj/
*.user
.vs/
"""

# Ordered: the first rule whose marker is present wins. Marker files beat extension
# globs, so a Python project containing a stray .js file is still detected as Python.
_RULES = [
    ("Node",   _NODE,   ("package.json",),        ()),
    ("Rust",   _RUST,   ("Cargo.toml",),          ()),
    ("Go",     _GO,     ("go.mod",),              ()),
    ("Java",   _JAVA,   ("pom.xml", "build.gradle", "build.gradle.kts"), ()),
    (".NET",   _DOTNET, (),                       (".csproj", ".sln", ".fsproj")),
    ("Python", _PYTHON, ("requirements.txt", "pyproject.toml", "setup.py", "Pipfile"), (".py",)),
]


def detect_stack(path: str) -> tuple[str, str]:
    """Return (label, gitignore_body) for the project in `path`.

    Falls back to ("", UNIVERSAL) when nothing recognisable is found — a generic
    .gitignore still protects .env and OS clutter, which is the part that matters."""
    try:
        entries = os.listdir(path)
    except Exception:
        return "", UNIVERSAL

    names = {e.lower() for e in entries}
    exts = {os.path.splitext(e)[1].lower() for e in entries}

    for label, body, markers, extensions in _RULES:
        if any(m.lower() in names for m in markers):
            return label, body + "\n" + UNIVERSAL
        if extensions and (exts & set(extensions)):
            return label, body + "\n" + UNIVERSAL
    return "", UNIVERSAL


# `* text=auto` normalises line endings in the repository while leaving each
# teammate's working copy native. It travels with the repo, unlike core.autocrlf,
# which every collaborator would otherwise have to set by hand — and without it a
# Windows user and a macOS user see every line of every file as changed.
GITATTRIBUTES = """# Keep line endings consistent for everyone working on this project
* text=auto
"""
