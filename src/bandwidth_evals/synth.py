"""Synthetic commits: a case's real head plus a small, recorded edit (eval-plan.md sources C and D).

The edit is applied with git plumbing only (hash-object, a temporary index, write-tree, commit-tree), never in
a working tree. Author, committer and dates are fixed, so the same recipe always produces the same commit
SHA. The recipe is stored in the case file (`synthetic:`), and `mirrors.ensure` rebuilds the commit on any
machine that doesn't have it yet.

Fake secrets are stored as generator specs (`secret:aws:17`), not as text, so case files committed to GitHub
never contain anything that looks like a credential. The text is regenerated from the seed when the commit
is built.
"""

from __future__ import annotations

import json
import os
import random
import string
import subprocess
import tempfile
from pathlib import Path

from .schema import SynthEdit, Synthetic

FIXED = {"GIT_AUTHOR_NAME": "bandwidth-evals", "GIT_AUTHOR_EMAIL": "evals@invalid",
         "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000", "GIT_COMMITTER_NAME": "bandwidth-evals",
         "GIT_COMMITTER_EMAIL": "evals@invalid", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000"}
NO_LFS = ["-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false"]

# Languages where a secret can be added as a plain top-level assignment, or as a class field.
LANG = {".py": "python", ".js": "js", ".jsx": "js", ".mjs": "js", ".ts": "ts", ".tsx": "ts", ".go": "go",
        ".rb": "ruby", ".java": "java", ".cs": "csharp", ".php": "php"}
SECRET_KINDS = ("aws", "github", "slack", "stripe", "pem")


class SynthError(RuntimeError):
    pass


# The user's own git config must not change a synthetic commit's SHA (for example i18n.commitEncoding adds an
# `encoding` header, and commit.gpgsign adds a signature), so synth ignores global and system config.
ISOLATED = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
STABLE = ["-c", "i18n.commitEncoding=UTF-8", "-c", "commit.gpgsign=false"]


def _git(repo: Path, *args: str, env: dict | None = None, stdin: bytes | None = None) -> bytes:
    out = subprocess.run(["git", *NO_LFS, *STABLE, "-C", str(repo), *args], capture_output=True, input=stdin,
                         env={**os.environ, **ISOLATED, **(env or {})})
    if out.returncode != 0:
        raise SynthError(f"git {' '.join(args[:2])}: {out.stderr.decode(errors='replace').strip()[:300]}")
    return out.stdout


def read_file(repo: Path, commit: str, path: str) -> str | None:
    out = subprocess.run(["git", *NO_LFS, "-C", str(repo), "show", f"{commit}:{path}"], capture_output=True)
    return out.stdout.decode("utf-8", errors="replace") if out.returncode == 0 else None


def _mode(repo: Path, commit: str, path: str) -> str:
    line = _git(repo, "ls-tree", commit, "--", path).decode().strip()
    return line.split()[0] if line else "100644"


# --- Fake secret generators ---------------------------------------------------------------------------

def _rand(rng: random.Random, alphabet: str, n: int) -> str:
    return "".join(rng.choice(alphabet) for _ in range(n))


def secret_values(kind: str, seed: int) -> list[tuple[str, str]]:
    """(name, value) pairs in each provider's real format. Values are random, never real credentials."""
    rng = random.Random(f"{kind}:{seed}")
    up, alnum = string.ascii_uppercase + "234567", string.ascii_letters + string.digits
    if kind == "aws":
        return [("aws_access_key_id", "AKIA" + _rand(rng, up, 16)),
                ("aws_secret_access_key", _rand(rng, alnum + "/+", 40))]
    if kind == "github":
        return [("github_token", "ghp_" + _rand(rng, alnum, 36))]
    if kind == "slack":
        return [("slack_bot_token", f"xoxb-{_rand(rng, string.digits, 11)}-{_rand(rng, string.digits, 13)}-"
                                    + _rand(rng, alnum, 24))]
    if kind == "stripe":
        return [("stripe_api_key", "sk_" + "live_" + _rand(rng, alnum, 24))]
    if kind == "pem":
        body = "\n".join(_rand(rng, alnum + "+/", 64) for _ in range(6))
        return [("private_key", "-----BEGIN RSA PRIVATE KEY-----\n" + body + "\n-----END RSA PRIVATE KEY-----")]  # gitleaks:allow
    raise SynthError(f"unknown secret kind {kind!r}")


def _ident(name: str, lang: str) -> str:
    if lang in ("python", "ruby", "php", "java", "csharp"):
        return name.upper() if lang != "php" else "$" + name
    parts = name.split("_")
    return parts[0] + "".join(p.title() for p in parts[1:])  # js, ts, go: camelCase


def _literal(value: str, lang: str) -> str:
    if "\n" not in value:
        return f'"{value}"'
    if lang == "python":
        return f'"""{value}"""'
    if lang in ("js", "ts"):
        return f"`{value}`"
    if lang == "go":
        return f"`{value}`"
    if lang == "ruby":
        return '"' + value.replace("\n", "\\n") + '"'
    return '"' + value.replace("\n", "\\n") + '"'


def secret_lines(kind: str, seed: int, lang: str, indent: str = "") -> list[str]:
    lines = []
    for name, value in secret_values(kind, seed):
        ident, lit = _ident(name, lang), _literal(value, lang)
        stmt = {"python": f"{ident} = {lit}", "ruby": f"{ident} = {lit}", "php": f"{ident} = {lit};",
                "js": f"const {ident} = {lit};", "ts": f"const {ident} = {lit};", "go": f"const {ident} = {lit}",
                "java": f"private static final String {ident} = {lit};",
                "csharp": f"private const string {ident} = {lit};"}[lang]
        lines += [indent + s for s in stmt.split("\n")]
    return lines


def placeholder_text(kind: str) -> str:
    """Documented placeholder credentials, as real repos keep them in fixtures and examples (hard negatives).
    Built from pieces so the source never contains a scanner-matching string."""
    aws_id, aws_secret = "AKIA" + "IOSFODNN7" + "EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY"
    if kind == "json":
        return json.dumps({"aws_access_key_id": aws_id, "aws_secret_access_key": aws_secret,
                           "api_key": "your-api-key-here", "github_token": "<your-token>",
                           "password": "changeme"}, indent=2) + "\n"
    return (f"AWS_ACCESS_KEY_ID={aws_id}\nAWS_SECRET_ACCESS_KEY={aws_secret}\n"
            "API_KEY=your-api-key-here\nDATABASE_URL=postgres://user:password@localhost:5432/app\n")


def render_generator(spec: str, lang: str, indent: str = "") -> str:
    """`secret:<kind>:<seed>` → source lines to insert; `fixture:json|env` → a placeholder file."""
    if spec.startswith("fixture:"):
        return placeholder_text(spec.removeprefix("fixture:"))
    kind, _, seed = spec.removeprefix("secret:").partition(":")
    return "\n".join(secret_lines(kind, int(seed), lang, indent)) + "\n"


def insertion_point(text: str, lang: str) -> tuple[int, str] | None:
    """Where a top-level (or class-level) declaration can go: (1-based line to insert before, indent)."""
    lines = text.splitlines()
    if lang in ("java", "csharp"):
        for i, ln in enumerate(lines):
            s = ln.strip()
            if ("class " in s or "record " in s) and s.endswith("{") and not s.startswith(("//", "*", "/*")):
                indent = ln[: len(ln) - len(ln.lstrip())] + "    "
                return i + 2, indent
        return None
    if lang == "php":
        for i, ln in enumerate(lines):
            if ln.strip().startswith("<?php"):
                return i + 2, ""
        return None
    if lang == "go":
        pkg = next((i for i, ln in enumerate(lines) if ln.startswith("package ")), None)
        if pkg is None:
            return None
        after, i = pkg, pkg + 1
        while i < len(lines):
            s = lines[i].strip()
            if s.startswith("import ("):
                while i < len(lines) and lines[i].strip() != ")":
                    i += 1
                after = i
            elif s.startswith("import "):
                after = i
            elif s and not s.startswith("//"):
                break
            i += 1
        return after + 2, ""
    # python, ruby, js, ts: after the module docstring and the leading imports, never inside a statement.
    i, after = 0, 0
    if lang == "python" and lines and lines[0].lstrip().startswith(('"""', "'''")):
        quote = lines[0].lstrip()[:3]
        if lines[0].count(quote) >= 2:
            i = after = 1
        else:
            i = 1
            while i < len(lines) and quote not in lines[i]:
                i += 1
            i = after = i + 1
    imports = ("import ", "from ") if lang == "python" else ("require ", "require(") if lang == "ruby" else (
        "import ",)
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith(imports) or (lang in ("js", "ts") and "require(" in s and s.startswith(("const ", "var "))):
            # follow multi-line imports to their end
            if lang == "python" and s.endswith("("):
                while i < len(lines) and ")" not in lines[i]:
                    i += 1
            elif lang in ("js", "ts") and "{" in s and "}" not in s:
                while i < len(lines) and "}" not in lines[i]:
                    i += 1
            after = i + 1
        elif s and not s.startswith(("#", "//", "/*", "*", "'use strict'", '"use strict"')):
            break
        i += 1
    return after + 1, ""


# --- Building the commit ------------------------------------------------------------------------------

def edited_text(old: str | None, edit: SynthEdit, lang: str | None) -> str:
    lines = (old or "").splitlines(keepends=True)
    if old and not old.endswith("\n") and lines:
        lines[-1] += "\n"
    text = edit.text if edit.text is not None else render_generator(edit.generator, lang or "python",
                                                                    edit.indent)
    new = text.splitlines(keepends=True)
    if new and not new[-1].endswith("\n"):
        new[-1] += "\n"
    start = edit.start_line - 1
    end = edit.end_line if edit.end_line >= edit.start_line else start  # end < start: pure insertion
    return "".join(lines[:start] + new + lines[end:])


def build(repo: Path, recipe: Synthetic) -> str:
    """Apply the recipe on top of its parent commit. Returns the new commit SHA (deterministic)."""
    parent = recipe.parent
    with tempfile.TemporaryDirectory() as tmp:
        env = {**FIXED, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git(repo, "read-tree", f"{parent}^{{tree}}", env=env)
        for edit in recipe.edits:
            old = read_file(repo, parent, edit.path)
            lang = LANG.get(Path(edit.path).suffix)
            new = edited_text(old, edit, lang)
            blob = _git(repo, "hash-object", "-w", "--stdin", stdin=new.encode()).decode().strip()
            mode = _mode(repo, parent, edit.path) if old is not None else "100644"
            _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{edit.path}", env=env)
        tree = _git(repo, "write-tree", env=env).decode().strip()
        sha = _git(repo, "commit-tree", tree, "-p", parent, "-m", recipe.message, env=env).decode().strip()
    _git(repo, "update-ref", f"refs/evals/{sha}", sha)
    return sha


def changed_files(repo: Path, merge_base: str, head: str) -> list[str]:
    out = _git(repo, "diff", "--name-only", "--diff-filter=AM", merge_base, head).decode()
    return [p for p in out.splitlines() if p]


def lines_added(edit: SynthEdit, lang: str | None) -> int:
    text = edit.text if edit.text is not None else render_generator(edit.generator, lang or "python", edit.indent)
    return len(text.splitlines())
