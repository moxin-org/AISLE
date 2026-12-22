"""Every path behind the environment hash routes to a human reviewer
(CON-7, CON-10).

The frozen set is read from tools/env_hash.py, never restated here (ADR-33),
so widening the fence without a CODEOWNERS rule fails this test."""

from __future__ import annotations

import sys
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from env_hash import HASH_FILE, SELF, frozen_files  # noqa: E402

pytestmark = pytest.mark.unit


def rules(text: str) -> list[tuple[str, list[str]]]:
    lines = (line.split("#", 1)[0].split() for line in text.splitlines())
    return [(fields[0], fields[1:]) for fields in lines if fields]


def matches(pattern: str, path: str) -> bool:
    """The subset of CODEOWNERS patterns this repository uses: anchored at the
    root, either a directory (`/dir/`) or a path with shell wildcards."""
    anchored = pattern.lstrip("/")
    if anchored.endswith("/"):
        return path.startswith(anchored)
    return fnmatchcase(path, anchored) or path.startswith(anchored + "/")


def owners(text: str, path: str) -> list[str]:
    """The last matching rule wins, as GitHub applies the file."""
    found: list[str] = []
    for pattern, names in rules(text):
        if matches(pattern, path):
            found = names
    return found


CODEOWNERS = (REPO_ROOT / ".github" / "CODEOWNERS").read_text()


def test_every_rule_is_in_the_form_this_test_can_read():
    """CON-10: an unanchored pattern would match by other rules than the
    ones modelled here, so the coverage result could not be trusted."""
    assert all(pattern.startswith("/") and "**" not in pattern for pattern, _ in rules(CODEOWNERS))


def test_every_frozen_path_has_an_owner():
    """CON-7, CON-10: each file the environment hash covers, the hash file
    and the tool that computes it are routed to a human reviewer."""
    frozen = [path.relative_to(REPO_ROOT).as_posix() for path in frozen_files(REPO_ROOT)]
    assert len(frozen) > 100
    unowned = [path for path in [*frozen, HASH_FILE, SELF] if not owners(CODEOWNERS, path)]
    assert unowned == []


def test_the_matcher_reads_directories_wildcards_and_the_last_rule():
    """CON-10: the matcher itself, on the three forms in use."""
    text = "/env/ @a\n/graphs/expert_* @b\n/env/limits.toml @c  # note\n"
    assert owners(text, "env/scene/x.xml") == ["@a"]
    assert owners(text, "env/limits.toml") == ["@c"]
    assert owners(text, "graphs/expert_t0.yaml") == ["@b"]
    assert owners(text, "graphs/agent_campaign.yaml") == []
    assert owners(text, "environment/x") == []
