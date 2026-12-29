"""A repository of its own for one agent session (#725).

The gateway pilot gave each agent a git worktree of the shared repository, with the
stock motion code replaced by a stub that was not committed. Two things could be read:

- `git diff` printed the removed code; three of five agents saw a part of it;
- a worktree shares every ref, and `refs/campaign/*` holds the code that earlier
  sessions delivered. No agent looked there.

`make` builds a separate repository instead: the pinned commit without its history,
one commit on top with the session's files, no other ref and no shared object store.
The pinned commit has to stay, because the harness checks the frozen set against it;
so `git show HEAD~1:<file>` still prints the stock code, and so does the public
repository. The session's prompt has to forbid it and the runner has to look for it.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

WHO = ("-c", "user.name=aisle-campaign", "-c", "user.email=campaign@aisle")


class SessionRepoError(RuntimeError):
    pass


def _git(cwd: Path, *args: str, env: dict | None = None) -> str:
    done = subprocess.run(
        ["git", *WHO, "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
    )
    if done.returncode != 0:
        raise SessionRepoError(f"git {args[0]}: {done.stderr.strip()}")
    return done.stdout.strip()


def make(source: Path, oid: str, dest: Path, files: dict[str, bytes], *, origin: str) -> str:
    """Create `dest` at commit `oid` with `files` committed on top; returns the new
    commit. `origin` is where the harness fetches protected main from."""
    if dest.exists() and any(dest.iterdir()):
        raise SessionRepoError(f"{dest} is not empty")
    root = dest.resolve()
    for name in files:
        if not (root / name).resolve().is_relative_to(root):
            raise SessionRepoError(f"{name} is outside the session")
    dest.mkdir(parents=True, exist_ok=True)
    _git(dest, "init", "-q")
    # file:// copies the objects; a plain path would link the shared store
    _git(dest, "fetch", "-q", "--depth", "1", "--no-tags", source.resolve().as_uri(), oid)
    _git(dest, "checkout", "-q", "--detach", oid)
    (dest / ".git/FETCH_HEAD").unlink()  # it names the source folder
    _git(dest, "remote", "add", "origin", origin)
    for name, content in files.items():
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        _git(dest, "add", "--", name)
    _git(dest, "commit", "-q", "--allow-empty", "-m", "session start")
    if _git(dest, "status", "--porcelain") or _git(dest, "for-each-ref"):
        raise SessionRepoError("the session repository is not clean")
    return _git(dest, "rev-parse", "HEAD")


def collect(session: Path, source: Path, name: str, pin: str) -> str:
    """Archive the session's files, committed or not, as `refs/campaign/<name>` of
    the source repository, which has the commit `pin` the session started from. Never
    replaces a ref that exists."""
    ref = f"refs/campaign/{name}"
    index = session / ".git/collect-index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}  # leave the agent's index alone
    try:
        _git(session, "add", "-A", env=env)
        tree = _git(session, "write-tree", env=env)
        start = _git(session, "rev-parse", "HEAD")
        commit = _git(session, "commit-tree", tree, "-p", start, "-m", f"session: {name}")
    finally:
        index.unlink(missing_ok=True)
    # plain objects, not a fetch: a fetch from a shallow repository can make the
    # source shallow too
    pack = subprocess.run(
        ["git", "pack-objects", "--revs", "--stdout", "-q"],
        cwd=session,
        input=f"{commit}\n^{pin}\n".encode(),
        capture_output=True,
    )
    if pack.returncode != 0:
        raise SessionRepoError(f"git pack-objects: {pack.stderr.decode().strip()}")
    unpack = subprocess.run(
        ["git", "unpack-objects", "-q"], cwd=source, input=pack.stdout, capture_output=True
    )
    if unpack.returncode != 0:
        raise SessionRepoError(f"git unpack-objects: {unpack.stderr.decode().strip()}")
    # the all-zero old value means: only if the ref does not exist
    _git(source, "update-ref", ref, commit, "0" * 40)
    return ref
