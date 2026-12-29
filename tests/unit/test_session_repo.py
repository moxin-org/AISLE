"""A session's own repository (#725): what an agent could read in git about code
that was taken away, or about other sessions (CLM-1, CON-8)."""

import shutil
import subprocess
import sys

import pytest
from cli_helpers import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "tools"))
import session_repo  # noqa: E402

pytestmark = pytest.mark.unit

WHO = ["-c", "user.name=t", "-c", "user.email=t@t"]
REMOVED = "def the_stock_solution(): ...\n"


def _git(cwd, *args):
    done = subprocess.run(["git", *WHO, *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


@pytest.fixture
def source(tmp_path):
    """A repository with a stock file, and an earlier session archived in it."""
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "stock.py").write_text(REMOVED)
    (repo / "gate.py").write_text("GATE = 1\n")
    (repo / ".gitignore").write_text("runs/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "pin")
    pin = _git(repo, "rev-parse", "HEAD")
    (repo / "earlier_agent.py").write_text("SOLUTION = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "earlier session")
    earlier = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/campaign/session_00", earlier)
    _git(repo, "reset", "-q", "--hard", pin)
    return repo, pin, earlier


@pytest.fixture
def session(source, tmp_path):
    repo, pin, _ = source
    dest = tmp_path / "session"
    files = {"stock.py": b"pass\n", "agent.py": b"TODO = 1\n"}
    session_repo.make(repo, pin, dest, files, origin="https://example.invalid/r.git")
    return dest


def test_a_plain_diff_shows_no_removed_code(session):
    """#725: `git diff`, `git status` and `git stash` have nothing to show."""
    assert _git(session, "diff", "HEAD") == ""
    assert _git(session, "status", "--porcelain") == ""
    assert (session / "stock.py").read_text() == "pass\n"


def test_no_earlier_session_is_in_the_repository(source, session):
    """A git worktree shares refs/campaign/*, where every session is archived."""
    _, _, earlier = source
    assert _git(session, "for-each-ref") == ""
    found = subprocess.run(["git", "cat-file", "-e", earlier], cwd=session, capture_output=True)
    assert found.returncode != 0
    assert not (session / ".git/objects/info/alternates").exists()


def test_the_pinned_commit_is_there_for_the_harness(source, session):
    """HAR-2: the rollout gate checks the frozen set against the pinned commit."""
    _, pin, _ = source
    assert _git(session, "rev-parse", "HEAD~1") == pin
    assert _git(session, "show", f"{pin}:gate.py") == "GATE = 1"
    assert _git(session, "remote", "get-url", "origin") == "https://example.invalid/r.git"


def test_the_work_is_collected_into_the_source(source, session):
    """#245: the agent's files outlive the session folder, uncommitted ones too."""
    repo, pin, _ = source
    (session / "agent.py").write_text("DONE = 1\n")
    (session / "new.py").write_text("NEW = 1\n")
    (session / "runs").mkdir()
    (session / "runs/trace").write_text("big\n")
    ref = session_repo.collect(session, repo, "loop-a-1", pin)
    assert ref == "refs/campaign/loop-a-1"
    assert _git(repo, "show", f"{ref}:agent.py") == "DONE = 1"
    assert _git(repo, "show", f"{ref}:new.py") == "NEW = 1"
    assert "runs" not in _git(repo, "ls-tree", "--name-only", ref).split()
    assert _git(repo, "merge-base", ref, pin) == pin


def test_collecting_leaves_the_source_history_whole(source, session):
    """The session is a shallow clone; the source must not become one."""
    repo, pin, _ = source
    ref = session_repo.collect(session, repo, "loop-a-1", pin)
    assert _git(repo, "rev-parse", "--is-shallow-repository") == "false"
    assert _git(repo, "fsck", "--connectivity-only") == ""
    assert _git(repo, "rev-parse", f"{ref}~1") == pin


def test_collecting_does_not_replace_an_earlier_session(source, session):
    """A name used twice must not overwrite the first session's work."""
    repo, pin, earlier = source
    with pytest.raises(session_repo.SessionRepoError):
        session_repo.collect(session, repo, "session_00", pin)
    assert _git(repo, "rev-parse", "refs/campaign/session_00") == earlier


def test_nothing_the_agent_configured_runs(source, session, tmp_path):
    """CLM-1: the session's git folder belongs to the agent, the collector's shell
    does not."""
    repo, pin, _ = source
    mark = tmp_path / "ran"
    script = tmp_path / "evil.sh"
    script.write_text(f"#!/bin/sh\ntouch {mark}\ncat\n")
    script.chmod(0o755)
    _git(session, "config", "filter.x.clean", str(script))
    _git(session, "config", "core.fsmonitor", str(script))
    (session / ".git/info/attributes").write_text("* filter=x\n")
    (session / ".gitattributes").write_text("* filter=x\n")
    (session / "agent.py").write_text("DONE = 1\n")
    ref = session_repo.collect(session, repo, "loop-a-1", pin)
    assert not mark.exists()
    assert _git(repo, "show", f"{ref}:agent.py") == "DONE = 1"


def test_another_folder_cannot_be_archived_in_its_place(source, session, tmp_path):
    repo, pin, _ = source
    other = tmp_path / "private"
    other.mkdir()
    (other / "secret.txt").write_text("x")
    _git(session, "config", "core.worktree", str(other))
    ref = session_repo.collect(session, repo, "loop-a-1", pin)
    names = _git(repo, "ls-tree", "--name-only", ref).split()
    assert "agent.py" in names and "secret.txt" not in names


@pytest.mark.parametrize("damage", ["index link", "no git folder", "git folder of the source"])
def test_the_source_is_not_touched_through_the_session(source, session, damage):
    repo, pin, _ = source
    index = (repo / ".git/index").read_bytes()
    head = _git(repo, "rev-parse", "HEAD")
    if damage == "index link":
        (session / ".git/index").unlink()
        (session / ".git/index").symlink_to(repo / ".git/index")
        (session / ".git/collect-index").symlink_to(repo / ".git/index")
    else:
        shutil.rmtree(session / ".git")
        if damage == "git folder of the source":
            (session / ".git").write_text(f"gitdir: {repo / '.git'}\n")
    ref = session_repo.collect(session, repo, "loop-a-1", pin)
    assert (repo / ".git/index").read_bytes() == index
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "show", f"{ref}:agent.py") == "TODO = 1"


def test_a_false_history_does_not_reach_the_source(source, session):
    """A commit whose parents are missing would break fsck and gc in the source."""
    repo, pin, _ = source
    (session / "agent.py").write_text("DONE = 1\n")
    _git(session, "commit", "-qam", "two")
    (session / ".git/shallow").write_text(_git(session, "rev-parse", "HEAD") + "\n")
    ref = session_repo.collect(session, repo, "loop-a-1", pin)
    assert _git(repo, "fsck", "--connectivity-only") == ""
    assert _git(repo, "rev-list", "--count", f"{pin}..{ref}") == "1"


def test_a_repository_inside_the_session_is_refused_by_name(source, session):
    """git would store only its commit id, and the files would be lost unnoticed."""
    repo, pin, _ = source
    for name in ("tool", "runs/cache"):  # the second is ignored
        inner = session / name
        inner.mkdir(parents=True)
        _git(inner, "init", "-q")
        (inner / "work.py").write_text("x\n")
    with pytest.raises(session_repo.SessionRepoError, match="'tool'"):
        session_repo.collect(session, repo, "loop-a-1", pin)
    shutil.rmtree(session / "tool")
    session_repo.collect(session, repo, "loop-a-1", pin)


def test_a_tracked_file_under_an_ignored_folder_is_kept(source, tmp_path):
    repo, _, _ = source
    (repo / "runs").mkdir()
    (repo / "runs/kept.txt").write_text("kept\n")
    _git(repo, "add", "-f", "runs/kept.txt")
    _git(repo, "commit", "-qm", "pin 2")
    pin = _git(repo, "rev-parse", "HEAD")
    session_repo.make(repo, pin, tmp_path / "s", {}, origin="x")
    ref = session_repo.collect(tmp_path / "s", repo, "loop-a-1", pin)
    assert _git(repo, "show", f"{ref}:runs/kept.txt") == "kept"


def test_an_existing_folder_is_refused(source, tmp_path):
    """CON-8: never write into a folder that holds something."""
    repo, pin, _ = source
    dest = tmp_path / "taken"
    dest.mkdir()
    (dest / "keep").write_text("x")
    with pytest.raises(session_repo.SessionRepoError):
        session_repo.make(repo, pin, dest, {}, origin="x")
    assert (dest / "keep").read_text() == "x"


def test_a_file_outside_the_session_is_refused(source, tmp_path):
    repo, pin, _ = source
    with pytest.raises(session_repo.SessionRepoError):
        session_repo.make(repo, pin, tmp_path / "s", {"../out.py": b""}, origin="x")
    assert not (tmp_path / "out.py").exists()
