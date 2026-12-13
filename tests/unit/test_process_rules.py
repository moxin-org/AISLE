"""Process-rule proxy tests (M0-4): CON-10/11/14/15 are conduct rules
enforced by repo governance; these tests pin the governance MECHANISMS in
place so the strict trace gate can retire the ADR-1 waivers. They verify
the enforcement machinery exists and stays configured — not the human
behavior itself (which PR review enforces).
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
CODEOWNERS = (REPO_ROOT / ".github" / "CODEOWNERS").read_text()

# the Class C surface (CON-10): frozen-set and contract paths whose merge
# requires human review via CODEOWNERS + branch protection
CLASS_C_PATHS = [
    "/specs/",
    "/src/aisle/scenes/",
    "/src/aisle/verifier/",
    "/src/aisle/reset/",
    "/graphs/expert_*",
    "/registry/schema/",
    "/.github/",
]

# the conventional-subject pattern is single-sourced in the PR-title gate
# tool (tools/check_pr_title.py) so the pre-merge CI gate and this mainline
# history check can never drift
sys.path.insert(0, str(REPO_ROOT / "tools"))
from check_pr_title import CONVENTIONAL  # noqa: E402


def test_class_c_paths_have_human_codeowner():
    """CON-10: every Class C path routes through a human CODEOWNERS review
    before merge — removing one from CODEOWNERS silently downgrades the
    risk class."""
    for path in CLASS_C_PATHS:
        entry = next(
            (ln for ln in CODEOWNERS.splitlines() if ln.split() and ln.split()[0] == path),
            None,
        )
        assert entry is not None, f"Class C path {path} missing from CODEOWNERS"
        owners = entry.split()[1:]
        assert any(o.startswith("@") for o in owners), f"{path} has no owner"


def test_commit_history_is_conventional():
    """CON-11: every commit subject on the MAINLINE follows conventional
    commits — the repo convention the rule mandates (squash-merge titles
    inherit the PR title, so this also pins PR titling). Scoped to the
    default branch: intermediate feature-branch commits are squashed away
    and must not fail the unit gate."""
    mainline = None
    for ref in ("origin/main", "main"):
        probe = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
        )
        if probe.returncode == 0:
            mainline = ref
            break
    if mainline is None:
        pytest.skip("no main ref visible (shallow or detached checkout)")
    # Grandfathered immutable history: these pre-existing squash titles were
    # merged before the conventional-subject gate was enforced. Pinning exact
    # SHAs preserves the gate for every future commit without rewriting main.
    grandfathered = {
        "c75def73d265ddc588a500ee5ab85b6120230e5d",
        "684eb777aee7a2b56624f61c0463907bcd93213c",
        "cee229e32c20e4eac79de5d8c721ac1ff5e9d22d",
        "3ddf8c86ca5db481133b016ab2eabfe32c52adce",
        "b66593d008ab73f13c2acf53fa292f9e21ba2eef",
        "8e89e4da5ff248affc6b397ab733864299c0126e",
        "130f4971acc9b287cbc6d32d1b59f5faa697669b",
        "3432a8c00b4a0371af775a89fa654a2b0a8f56f0",
        "395f19015c991fec8da581fd7907ae40db4cf6fb",
        "8cc452a3a8b414749bafc6eccc27602f81f38fbb",
        "8d79be221f65097c4bb325c4fb4ee52a0e1acefd",
        "45797ce39c71b60cffd06182761238b2aafa8160",
        "3664ff49dbd83d9eba5dc2ffadebd59dd65ce08f",
        "e5fe2d3478d9544c868bbd00024a18f46663f058",
        "33d4110477d6fa7dd03f6c68557db8d15c930766",
        "cc326ac5b1beff338390e40f015a41b2c7b0c439",
        "d21112ef06f0468e556b20e2c6cffa71f124919e",
        "eb5a05b956c0a8d95be960383dce4260610e5f5c",
        "e118ef8278fc5f2092e7f533dee963cc2cf2c5ae",
        # `impl:` squash titles from PRs #449-#472, merged before this pin was added
        "d9e0cc2ce60b7be1dfb1eb84b1391c2e8b981b79",
        "ec46ed522c554e9f28891576086bd8d44c2745cf",
        "951e641c52fe9a250b20ee391a6e7df446675fa0",
        "2924193c717ac4fb58284de72c1d7e88588391b3",
        "f24190183a8067b6390128ce6600982d3c91608b",
        "e4bd54c575d9b6efa82f931d1ee2b2c89d9950e6",
        "465cbb5121f8218d601375c06ad793493f824e70",
        "f39b7f7f98777d9a0c75721d27620039afda2bbd",
        "dcd795904461d1a972a438bc0a12a8f984cc3e11",
        "538a7eff81e86dc5068d8ef7f0bc4acb2a31e9e4",
        "8b1c9145cbad60c2cd3dc8f93facf6c8c65b8adf",
        "148bb7ae3374fc5b4a1d332bdcdcd6ecb62be74a",
        "15372e91b112ff1e20e531ebe82416e3e0f40751",
        "0756fcacfa70d8687097132c049bf9bdcffa7c43",
        "0ad4f874c2cfa04469320083b8b1557b8fbac546",
        "bf475f0bd4f8774a3817c96f431e6f4cabd3e703",
        "4fef85106d3396878f33f9663fa4c1cb7ac9afd7",
        # two commits of the G1 branch (#601), kept when #676 landed as a merge commit
        "c5e22c0577673a10abdff1268861258376c8027f",
        "87d8e3065e10434ed6dd65425649b5c6b6cd441c",
    }
    lines = subprocess.run(
        ["git", "log", "--no-merges", "--format=%H %s", mainline],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        check=True,
    ).stdout.splitlines()
    assert lines, "no git history visible"
    bad = []
    for line in lines:
        sha, _, subject = line.partition(" ")
        if sha not in grandfathered and not CONVENTIONAL.match(subject):
            bad.append(subject)
    assert not bad, f"non-conventional commit subjects: {bad}"


def test_pr_template_demands_requirement_ids():
    """CON-11: the PR template forces every PR description to list the
    requirement IDs it implements or affects."""
    template = (REPO_ROOT / ".github" / "pull_request_template.md").read_text()
    assert "Requirement IDs" in template
    assert "Gates run" in template


def test_spec_edits_require_owner_review():
    """CON-14: specs/ is a CODEOWNERS path owned by a human — no agent can
    merge a spec edit without the owner approving the spec-change PR."""
    entry = next(
        (ln for ln in CODEOWNERS.splitlines() if ln.split() and ln.split()[0] == "/specs/"),
        None,
    )
    assert entry is not None and "@" in entry


def test_adr_log_exists_and_is_wellformed():
    """CON-15: the ADR mechanism is real — docs/decisions/ holds ADR-<n>.md
    files, each a non-empty record with a title, so recorded
    interpretations have a durable, numbered home."""
    adr_dir = REPO_ROOT / "docs" / "decisions"
    adrs = sorted(adr_dir.glob("ADR-*.md"))
    assert adrs, "no ADRs recorded"
    for adr in adrs:
        # numbered (ADR-7), milestone (ADR-M0), and named spike ADRs
        # (ADR-powder-spike — the PW-0-mandated filename) all count
        assert re.fullmatch(r"ADR-[\w-]+\.md", adr.name), adr.name
        text = adr.read_text()
        assert text.strip().startswith("#"), f"{adr.name} missing a title heading"
        assert len(text.strip()) > 100, f"{adr.name} is empty boilerplate"


def test_m0_4_strict_trace_gate_is_green():
    """M0-4 (HAR-9): tools/trace_check.py --strict --specs 000-080 passes —
    every MUST in specs 000-080 is cited by at least one test, with the
    waiver file ignored."""
    proc = subprocess.run(
        [sys.executable, "tools/trace_check.py", "--strict", "--specs", "000-080"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    report = json.loads(proc.stdout)
    uncovered = [m for m in report["must_ids"] if m not in report["covered"]]
    assert proc.returncode == 0 and report["ok"] is True, f"uncovered MUSTs: {uncovered}"


def test_pr_title_gate_tool():
    """CON-11 (PR #17 review): the pre-merge PR-title gate is a CON-8 CLI —
    a conventional title exits 0 with ok=true; a bad title (like the T11
    'T11: ...' that reddened main) exits nonzero with ok=false."""
    good = subprocess.run(
        [sys.executable, "tools/check_pr_title.py", "feat: T12 store scene"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    assert good.returncode == 0 and json.loads(good.stdout)["ok"] is True
    bad = subprocess.run(
        [sys.executable, "tools/check_pr_title.py", "T11: mobility contract"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    assert bad.returncode != 0 and json.loads(bad.stdout)["ok"] is False


def test_ci_actually_exercises_the_history_and_title_gates():
    """CON-11 (PR #17 review): CI must fetch FULL history (a depth-1
    checkout silently skips/under-runs the mainline subject test) and must
    run the PR-title gate on pull_request jobs, so a bad squash title is
    blocked BEFORE it becomes a mainline commit."""
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "fetch-depth: 0" in ci, "CI checkout is shallow; the CON-11 history gate cannot run"
    assert "check_pr_title" in ci, "CI does not gate PR titles before squash-merge"
