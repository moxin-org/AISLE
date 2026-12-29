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
import tempfile
from pathlib import Path

WHO = ("-c", "user.name=aisle-campaign", "-c", "user.email=campaign@aisle")


class SessionRepoError(RuntimeError):
    pass


def _env(**extra: str) -> dict[str, str]:
    """No GIT_* variable from outside, and no user or system configuration."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**clean, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **extra}


def _run(cwd: Path, *args: str, env: dict | None = None, data: bytes = b"") -> bytes:
    done = subprocess.run(
        ["git", *WHO, "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        input=data,
        capture_output=True,
        env=env or _env(),
    )
    if done.returncode != 0:
        raise SessionRepoError(f"git {args[0]}: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def _git(cwd: Path, *args: str, env: dict | None = None) -> str:
    return _run(cwd, *args, env=env).decode().strip()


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


def _nested_repositories(session: Path, env: dict) -> list[str]:
    """Folders with their own `.git`, except ignored ones. git would archive such a
    folder as a bare commit id, without its files."""
    found = []
    for folder, names, files in os.walk(session):
        if Path(folder) != session and ".git" in names + files:
            found.append(os.path.relpath(folder, session))
            names.clear()
        elif ".git" in names:
            names.remove(".git")
    if not found:
        return []
    ignored = subprocess.run(
        ["git", "check-ignore", "-z", "--stdin"],
        cwd=session,
        input="\0".join(found).encode(),
        capture_output=True,
        env=env,
    )
    if ignored.returncode not in (0, 1):  # 1: none is ignored
        raise SessionRepoError(f"git check-ignore: {ignored.stderr.decode().strip()}")
    return sorted(set(found) - set(ignored.stdout.decode().split("\0")))


def collect(session: Path, source: Path, name: str, pin: str) -> str:
    """Archive the session's files as one commit on `pin`, `refs/campaign/<name>` of
    the source repository. Never replaces a ref that exists.

    The agent could write anything into the session's `.git`: a filter that runs a
    program, another work tree, a link to the source's index, a false history. So that
    folder is not used at all, and the agent's own commits are not kept, only its files.
    Files that `.gitignore` names and the pin does not have are left out."""
    ref, session = f"refs/campaign/{name}", session.resolve()
    objects = _git(source, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory() as folder:
        trusted = Path(folder)
        _git(trusted, "init", "-q", "--bare", ".")
        # reads the source's objects, writes only its own
        (trusted / "objects/info/alternates").write_text(objects + "\n")
        env = _env(GIT_DIR=str(trusted), GIT_WORK_TREE=str(session))
        _git(session, "read-tree", pin, env=env)
        if nested := _nested_repositories(session, env):
            raise SessionRepoError(f"repositories inside the session, not archived: {nested}")
        _git(session, "add", "-A", env=env)
        tree = _git(session, "write-tree", env=env)
        commit = _git(session, "commit-tree", tree, "-p", pin, "-m", f"session: {name}", env=env)
        # plain objects, not a fetch, which can change more than objects in the source
        wanted = f"{commit}\n^{pin}\n".encode()
        pack = _run(trusted, "pack-objects", "--revs", "--stdout", "-q", data=wanted)
    _run(source, "unpack-objects", "-q", "--strict", data=pack)
    # the all-zero old value means: only if the ref does not exist
    _git(source, "update-ref", ref, commit, "0" * 40)
    return ref
