"""Local copies of each case's repo, holding only the commits a review needs.

A mirror is `data/mirrors/<owner>__<name>`: `git init` plus an origin remote. `ensure` fetches the case's
base, head and merge base by SHA with `--depth=1` (no history, blobs over 2 MB left on the server), so even
big repos cost a few MB per case. Nothing is ever checked out: reviewers read git objects only.

`prepare` fills in what a case needs before it can run: Qodo base/head SHAs and every case's merge base
(one `gh api .../compare` call each, cached in the case file).
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
from collections import defaultdict
from pathlib import Path

from .schema import Case
from .store import ROOT, write_case

MIRRORS = ROOT / "data" / "mirrors"
GITHUB = re.compile(r"https://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$")
PR_URL = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)")
SHA = re.compile(r"^[0-9a-f]{40}$")
# Global git config on some machines enables LFS filters without git-lfs installed; keep them out of mirrors.
NO_LFS = ["-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false"]
_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


class MirrorError(RuntimeError):
    pass


def git(repo: Path, *args: str, check: bool = True, timeout: int = 600) -> str:
    out = subprocess.run(["git", *NO_LFS, "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout)
    if check and out.returncode != 0:
        raise MirrorError(f"git {' '.join(args[:3])}: {out.stderr.strip()[:300]}")
    return out.stdout


def owner_repo(case: Case) -> str | None:
    m = GITHUB.match(case.repo)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def local_path(case: Case) -> Path | None:
    """Fixture cases point at a local repo (path relative to this repo)."""
    p = (ROOT / case.repo).resolve()
    return p if not owner_repo(case) and p.exists() else None


def mirror_path(case: Case) -> Path:
    name = owner_repo(case)
    if not name:
        raise MirrorError(f"{case.id}: repo {case.repo!r} is neither a GitHub URL nor a local path")
    return MIRRORS / name.replace("/", "__")


def _has(repo: Path, sha: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"],
                          capture_output=True).returncode == 0


def _fetch(repo: Path, *refspecs: str, light: bool = False, refetch: bool = False) -> None:
    """Shallow fetch. `light` fetches trees only (file contents are fetched on demand), which is enough to
    build cases; `refetch` downloads a light-fetched commit again with its file contents, for review runs."""
    flags = ["--filter=blob:none" if light else "--filter=blob:limit=2m"] + (["--refetch"] if refetch else [])
    git(repo, "fetch", "--quiet", "--no-tags", "--depth=1", *flags, "origin", *refspecs)


def _is_light(repo: Path, sha: str) -> bool:
    return bool(git(repo, "rev-parse", "--verify", "--quiet", f"refs/evals-light/{sha}", check=False).strip())


def resolve_local(repo: Path, ref: str) -> str:
    for candidate in (ref, f"origin/{ref}", f"refs/remotes/origin/{ref}"):
        out = git(repo, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", check=False).strip()
        if out:
            return out
    raise MirrorError(f"ref {ref!r} not found in {repo}")


def ensure(case: Case, light: bool = False) -> tuple[Path, str, str, str]:
    """Make the case's commits available locally. Returns (repo path, base, head, merge base) as SHAs.

    `light=True` (used when building cases) fetches trees only and marks the commits; a later normal
    `ensure` (a review run) refetches marked commits with their file contents, so reviewers never fetch
    files one at a time."""
    local = local_path(case)
    if local:
        base, head = resolve_local(local, case.base or "main"), resolve_local(local, case.head or "HEAD")
        mb = case.merge_base or git(local, "merge-base", base, head).strip()
        return local, base, head, mb
    if not (case.base and case.head and case.merge_base):
        raise MirrorError(f"{case.id}: missing base/head/merge_base; run `evals prepare` first")
    repo = mirror_path(case)
    with _locks[str(repo)]:
        if not (repo / ".git").exists():
            repo.mkdir(parents=True, exist_ok=True)
            git(repo, "init", "--quiet")
            git(repo, "remote", "add", "origin", f"https://github.com/{owner_repo(case)}.git")
            for key, value in (("filter.lfs.required", "false"), ("filter.lfs.smudge", ""),
                               ("filter.lfs.process", ""), ("gc.auto", "0")):
                git(repo, "config", key, value)
        # A synthetic head exists only here: fetch its real parent, then rebuild it from the recipe.
        real_head = case.synthetic.parent if case.synthetic else case.head
        shas = [case.base, real_head, case.merge_base]
        missing = [s for s in dict.fromkeys(shas) if SHA.match(s) and not _has(repo, s)]
        if missing:
            try:
                _fetch(repo, *missing, light=light)
            except MirrorError:
                # Some servers refuse unadvertised SHAs; the PR ref always has the head.
                m = PR_URL.match(case.pr_url or "")
                if not m:
                    raise
                _fetch(repo, f"+refs/pull/{m.group(2)}/head:refs/remotes/origin/pr/{m.group(2)}",
                       *[s for s in missing if s != real_head], light=light)
            if light:
                for s in missing:
                    git(repo, "update-ref", f"refs/evals-light/{s}", s, check=False)
        thin = [] if light else [s for s in dict.fromkeys(shas) if SHA.match(s) and _is_light(repo, s)]
        if thin:
            _fetch(repo, *thin, refetch=True)
            for s in thin:
                git(repo, "update-ref", "-d", f"refs/evals-light/{s}", check=False)
        for s in shas:
            if not _has(repo, s):
                raise MirrorError(f"{case.id}: commit {s[:10]} not available after fetch")
            git(repo, "update-ref", f"refs/evals/{s}", s)  # keep fetched commits referenced
        if case.synthetic and not _has(repo, case.head):
            from . import synth
            built = synth.build(repo, case.synthetic)
            if built != case.head:
                raise MirrorError(f"{case.id}: rebuilt synthetic commit {built[:10]} != recorded head "
                                  f"{case.head[:10]}")
    return repo, case.base, case.head, case.merge_base


def gh_json(path: str) -> dict | list:
    out = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if out.returncode != 0:
        raise MirrorError(f"gh api {path}: {out.stderr.strip()[:200]}")
    return json.loads(out.stdout)


def prepare(case: Case) -> str:
    """Fill missing SHAs and the merge base. Returns what was done ("" if nothing was needed)."""
    if local_path(case) or case.merge_base:
        return ""
    done = []
    m = PR_URL.match(case.pr_url or "")
    if (not case.base or not SHA.match(case.head or "")) and m:
        pr = gh_json(f"repos/{m.group(1)}/pulls/{m.group(2)}")
        case.base, case.head = pr["base"]["sha"], pr["head"]["sha"]
        done.append("shas")
    name = owner_repo(case)
    if not (name and case.base and case.head):
        raise MirrorError(f"{case.id}: can't prepare without a GitHub repo, base and head")
    try:
        case.merge_base = gh_json(f"repos/{name}/compare/{case.base}...{case.head}")["merge_base_commit"]["sha"]
        done.append("merge_base")
    except MirrorError:
        case.merge_base = case.base  # compare can fail across forks; the PR base is the usual merge base
        done.append("merge_base=base (compare failed)")
    write_case(case)
    return ", ".join(done)


def rate_limit_status() -> tuple[int | None, str]:
    """(calls left this hour, "") or (None, why the GitHub API can't be reached: logged out, offline...)."""
    try:
        return int(gh_json("rate_limit")["resources"]["core"]["remaining"]), ""
    except MirrorError as e:
        auth = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
        text = (auth.stdout + auth.stderr).lower()
        if auth.returncode != 0 and "not logged" in text:
            return None, "the GitHub CLI isn't logged in; run `gh auth login`"
        return None, f"no response from api.github.com (offline?): {str(e)[:120]}"
    except (KeyError, ValueError) as e:
        return None, f"unexpected rate_limit response: {e}"


def rate_limit_remaining() -> int:
    left, _ = rate_limit_status()
    return left or 0
