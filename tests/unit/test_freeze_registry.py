"""Content-addressed campaign freeze registry (CSE-15, FEL-18, SFE-9, SEM-9,
BND-12, FLT-9, MON-10, HWP-14, RPR-9; CON-5, CON-8).

Every campaign spec in the 440-540 range asks for the same pre-registration
object: hypotheses, endpoints, margins, exclusions, task/fault set, seed
commitment, budgets, integrity gates, analysis code, and exact commands bound
to content hashes, refusing later drift, and never self-attesting a review a
human owns. These tests pin that contract on synthetic trees.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from cli_helpers import REPO_ROOT, run_module

from aisle.harness.freeze import FreezeError, build_manifest, check_manifest, hash_path

pytestmark = pytest.mark.unit


def _assert_validator_successor_current(previous_id):
    successor_id = {
        "cse-causal-study-v33": "cse-causal-study-v34",
        "cse-causal-study-pilot-v19": "cse-causal-study-pilot-v20",
    }[previous_id]
    successor = json.loads(
        (REPO_ROOT / "analysis/freeze" / successor_id / "freeze-manifest.json").read_text()
    )
    assert successor["declaration"]["superseded"].startswith(f"{previous_id} (")
    _assert_g1_successor_current(successor_id)


G1_SUCCESSORS = {
    "bnd-task-band-calibration-v19": "bnd-task-band-calibration-v20",
    "cse-causal-study-v34": "cse-causal-study-v35",
    "cse-causal-study-pilot-v20": "cse-causal-study-pilot-v21",
    "flt-bank-calibration-v8": "flt-bank-calibration-v9",
    "sem-held-plan-adversarial-v2": "sem-held-plan-adversarial-v3",
    "sfe-held-command-ablation-v5": "sfe-held-command-ablation-v6",
}


SPEC_APPROVAL_SUCCESSORS = {
    "flt-bank-calibration-v9": "flt-bank-calibration-v10",
    "sem-held-plan-adversarial-v3": "sem-held-plan-adversarial-v4",
    "sfe-held-command-ablation-v6": "sfe-held-command-ablation-v7",
}


SPEC_460_TABLE_SUCCESSORS = {
    "cse-causal-study-v35": "cse-causal-study-v36",
    "cse-causal-study-pilot-v21": "cse-causal-study-pilot-v22",
}

# ADR-75, issue #682: the gated-bridge manifest moved the registry hash
GATED_BRIDGE_SUCCESSORS = {
    "bnd-task-band-calibration-v20": "bnd-task-band-calibration-v21",
}

LATER_SUCCESSORS = {
    **SPEC_APPROVAL_SUCCESSORS,
    **SPEC_460_TABLE_SUCCESSORS,
    **GATED_BRIDGE_SUCCESSORS,
}

UNUSED_HELPER_SUCCESSORS = {
    "cse-causal-study-v36": "cse-causal-study-v37",
    "cse-causal-study-pilot-v22": "cse-causal-study-pilot-v23",
}

# The Dora 1.2.0 upgrade moved the dependency pins and the declared runtime
DORA_1_2_SUCCESSORS = {
    "bnd-task-band-calibration-v21": "bnd-task-band-calibration-v22",
    "cse-causal-study-v37": "cse-causal-study-v38",
    "cse-causal-study-pilot-v23": "cse-causal-study-pilot-v24",
}


# A process-cleanup fix moved the two frontend runner sources
PROCESS_CLEANUP_SUCCESSORS = {
    "cse-causal-study-v38": "cse-causal-study-v39",
    "cse-causal-study-pilot-v24": "cse-causal-study-pilot-v25",
}


# The Nexus 0.3.0 wheel moved the dependency pins of the sim extra
NEXUS_0_3_SUCCESSORS = {
    "bnd-task-band-calibration-v22": "bnd-task-band-calibration-v23",
    "cse-causal-study-v39": "cse-causal-study-v40",
    "cse-causal-study-pilot-v25": "cse-causal-study-pilot-v26",
}


# The run-identity fix moved the rollout runner and its client
RUN_IDENTITY_SUCCESSORS = {
    "cse-causal-study-v40": "cse-causal-study-v41",
    "cse-causal-study-pilot-v26": "cse-causal-study-pilot-v27",
}

# successor steps after the Dora 1.2.0 upgrade, oldest first; a new step is appended here
# The budget-lifecycle fix moved the rollout runner and the CLI
BUDGET_LIFECYCLE_SUCCESSORS = {
    "bnd-task-band-calibration-v23": "bnd-task-band-calibration-v24",
    "cse-causal-study-v41": "cse-causal-study-v42",
    "cse-causal-study-pilot-v27": "cse-causal-study-pilot-v28",
}

# The recorder delivery fix (issue #646) moved the rollout runner
RECORDER_DELIVERY_SUCCESSORS = {
    "cse-causal-study-v42": "cse-causal-study-v43",
    "cse-causal-study-pilot-v28": "cse-causal-study-pilot-v29",
}

# The depth-hole fix (issue #716) moved the shared pose estimate
DEPTH_HOLE_SUCCESSORS = {
    "cse-causal-study-v43": "cse-causal-study-v44",
    "cse-causal-study-pilot-v29": "cse-causal-study-pilot-v30",
}

# Three G1 hardware-path manifests moved the registry hash
G1_REGISTRY_SUCCESSORS = {
    "bnd-task-band-calibration-v24": "bnd-task-band-calibration-v25",
}

# The token-count fix (issue #723) moved the campaign runner
TOKEN_COUNT_SUCCESSORS = {
    "cse-causal-study-v44": "cse-causal-study-v45",
    "cse-causal-study-pilot-v30": "cse-causal-study-pilot-v31",
}

# The guard's start check (issue #712) moved the guard, SPEC 080 and the env hash
GUARD_START_SUCCESSORS = {
    "bnd-task-band-calibration-v25": "bnd-task-band-calibration-v26",
    "cse-causal-study-v45": "cse-causal-study-v46",
    "cse-causal-study-pilot-v31": "cse-causal-study-pilot-v32",
    "flt-bank-calibration-v10": "flt-bank-calibration-v11",
    "sem-held-plan-adversarial-v4": "sem-held-plan-adversarial-v5",
    "sfe-held-command-ablation-v7": "sfe-held-command-ablation-v8",
}

# The finger allowance (issue #726) moved the guard, SPEC 080 and the env hash
FINGER_ALLOWANCE_SUCCESSORS = {
    "bnd-task-band-calibration-v26": "bnd-task-band-calibration-v27",
    "cse-causal-study-v46": "cse-causal-study-v47",
    "cse-causal-study-pilot-v32": "cse-causal-study-pilot-v33",
    "flt-bank-calibration-v11": "flt-bank-calibration-v12",
    "sem-held-plan-adversarial-v5": "sem-held-plan-adversarial-v6",
    "sfe-held-command-ablation-v8": "sfe-held-command-ablation-v9",
}

# The takeover hold (issue #722) moved ik_trajectory.py, which the treatment tables carry
TAKEOVER_HOLD_SUCCESSORS = {
    "cse-causal-study-v47": "cse-causal-study-v48",
    "cse-causal-study-pilot-v33": "cse-causal-study-pilot-v34",
}

# The picture age limit (issue #716) moved l2_pose.py, bound directly and by a table
PICTURE_AGE_SUCCESSORS = {
    "cse-causal-study-v48": "cse-causal-study-v49",
    "cse-causal-study-pilot-v34": "cse-causal-study-pilot-v35",
}

# The robot's friction (issue #721) moved the scene and the env hash
GRIP_FRICTION_SUCCESSORS = {
    "bnd-task-band-calibration-v27": "bnd-task-band-calibration-v28",
    "cse-causal-study-v49": "cse-causal-study-v50",
    "cse-causal-study-pilot-v35": "cse-causal-study-pilot-v36",
    "flt-bank-calibration-v12": "flt-bank-calibration-v13",
    "sfe-held-command-ablation-v9": "sfe-held-command-ablation-v10",
}

# The driver halt (issue #562) moved the validator and two registry entries
DRIVER_HALT_SUCCESSORS = {
    "bnd-task-band-calibration-v28": "bnd-task-band-calibration-v29",
    "cse-causal-study-v50": "cse-causal-study-v51",
    "cse-causal-study-pilot-v36": "cse-causal-study-pilot-v37",
}

# The operator reset (issue #562, HLT-4) moved the validator and the registry
OPERATOR_RESET_SUCCESSORS = {
    "bnd-task-band-calibration-v29": "bnd-task-band-calibration-v30",
    "cse-causal-study-v51": "cse-causal-study-v52",
    "cse-causal-study-pilot-v37": "cse-causal-study-pilot-v38",
}

# Operator arming (issue #562, HLT-5 to HLT-7) moved the validator and the registry
OPERATOR_ARM_SUCCESSORS = {
    "bnd-task-band-calibration-v30": "bnd-task-band-calibration-v31",
    "cse-causal-study-v52": "cse-causal-study-v53",
    "cse-causal-study-pilot-v38": "cse-causal-study-pilot-v39",
}

# The halt of the SO-101 driver (issue #562) moved the registry, which only BND binds
SO101_HALT_SUCCESSORS = {"bnd-task-band-calibration-v31": "bnd-task-band-calibration-v32"}

# The gated SO-101 driver (issue #562, HLT-3) moved the validator and the registry
GATED_SO101_SUCCESSORS = {
    "bnd-task-band-calibration-v32": "bnd-task-band-calibration-v33",
    "cse-causal-study-v53": "cse-causal-study-v54",
    "cse-causal-study-pilot-v39": "cse-causal-study-pilot-v40",
}

# The MON-1 treatment tables pin the runner's hash, so they move with it
TREATMENT_TABLE_KEYS = (
    "treatment_table",
    "public_observation_source:analysis/monolithic-control/treatment-table-t1-l2-v1.json",
)

POST_DORA_1_2_STEPS = (
    PROCESS_CLEANUP_SUCCESSORS,
    NEXUS_0_3_SUCCESSORS,
    RUN_IDENTITY_SUCCESSORS,
    BUDGET_LIFECYCLE_SUCCESSORS,
    RECORDER_DELIVERY_SUCCESSORS,
    DEPTH_HOLE_SUCCESSORS,
    G1_REGISTRY_SUCCESSORS,
    TOKEN_COUNT_SUCCESSORS,
    GUARD_START_SUCCESSORS,
    FINGER_ALLOWANCE_SUCCESSORS,
    TAKEOVER_HOLD_SUCCESSORS,
    PICTURE_AGE_SUCCESSORS,
    GRIP_FRICTION_SUCCESSORS,
    DRIVER_HALT_SUCCESSORS,
    OPERATOR_RESET_SUCCESSORS,
    OPERATOR_ARM_SUCCESSORS,
    SO101_HALT_SUCCESSORS,
    GATED_SO101_SUCCESSORS,
)


def _load_registration(campaign_id):
    path = REPO_ROOT / "analysis/freeze" / campaign_id / "freeze-manifest.json"
    return json.loads(path.read_text())


def _dora_1_2_successor(campaign_id):
    """The registration that binds the Dora 1.2.0 pins in place of `campaign_id`."""
    successor = _load_registration(DORA_1_2_SUCCESSORS[campaign_id])
    assert successor["declaration"]["superseded"].startswith(f"{campaign_id} (")
    return successor


def _current_after_dora_1_2(campaign_id):
    """The registration that binds today's bytes for a series the Dora upgrade moved."""
    return _latest(_dora_1_2_successor(campaign_id)["campaign_id"])


def _latest(campaign_id):
    """The registration that binds today's bytes, reached from `campaign_id` by the later
    successor steps."""
    registration = _load_registration(campaign_id)
    for successors in POST_DORA_1_2_STEPS:
        successor_id = successors.get(registration["campaign_id"])
        if successor_id is None:
            continue
        successor = _load_registration(successor_id)
        superseded = successor["declaration"]["superseded"]
        assert superseded.startswith(f"{registration['campaign_id']} (")
        registration = successor
    return registration


def _assert_g1_successor_current(previous_id):
    """The G1 frozen-set change moved shared bytes; the successor binds the current ones."""
    successor_id = G1_SUCCESSORS[previous_id]
    successor = json.loads(
        (REPO_ROOT / "analysis/freeze" / successor_id / "freeze-manifest.json").read_text()
    )
    assert successor["declaration"]["superseded"].startswith(f"{previous_id} (")
    latest_id = LATER_SUCCESSORS.get(successor_id)
    if latest_id:
        # a spec acceptance moved the bound spec bytes, or a table that carries them, once
        # more; or the gated-bridge manifest moved the registry hash
        latest = json.loads(
            (REPO_ROOT / "analysis/freeze" / latest_id / "freeze-manifest.json").read_text()
        )
        assert latest["declaration"]["superseded"].startswith(f"{successor_id} (")
        successor = latest
        final_id = UNUSED_HELPER_SUCCESSORS.get(latest_id)
        if final_id:
            # issue #519 removed an unused helper from the hash-pinned monolithic.py
            final = json.loads(
                (REPO_ROOT / "analysis/freeze" / final_id / "freeze-manifest.json").read_text()
            )
            assert final["declaration"]["superseded"].startswith(f"{latest_id} (")
            successor = final
    if successor["campaign_id"] in DORA_1_2_SUCCESSORS:
        successor = _current_after_dora_1_2(successor["campaign_id"])
    else:
        successor = _latest(successor["campaign_id"])
    assert check_manifest(REPO_ROOT, successor, require_seed_sources=False)["ok"] is True


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "graphs").mkdir(parents=True)
    (root / "graphs" / "expert.yaml").write_text("nodes: []\n")
    (root / "tools").mkdir()
    (root / "tools" / "analyze.py").write_text("print('x')\n")
    (root / "private").mkdir()
    (root / "private" / "seeds.json").write_text("[101, 102, 103]\n")
    (root / "private" / "salt.bin").write_bytes(b"salt-bytes")
    (root / "gates").mkdir()
    (root / "gates" / "parity.json").write_text('{"ok": true}\n')
    return root


def _declaration() -> dict:
    return {
        "schema_version": "aisle.freeze.declaration.v1",
        "campaign_id": "demo-campaign-v1",
        "spec": "500",
        "issue": 347,
        "purpose": "confirmatory",
        "hypotheses": [
            {
                "id": "H-1",
                "statement": "typed beats monolithic",
                "direction": "typed_dataflow > monolithic",
            }
        ],
        "endpoints": {
            "primary": [
                {
                    "id": "E-1",
                    "outcome": "session_success",
                    "unit": "session",
                    "aggregation": "risk_difference",
                    "direction": "higher",
                    "status": "inferential",
                }
            ],
            "secondary": [],
        },
        "decision_rules": {
            "smallest_effect": {"measure": "risk_difference", "value": 0.2},
            "alpha": 0.05,
            "power": 0.8,
            "equivalence_margin": {"not_applicable": "superiority design"},
            "stopping_rule": "fixed n; no optional stopping",
        },
        "exclusions": {
            "infrastructure": ["host outage before launch"],
            "treatment_integrity": ["contamination sentinel tripped"],
            "rerun_policy": "new randomized id; original retained",
            "deviation_policy": "documented deviation record; new campaign version",
        },
        "instrument_set": {"kind": "task", "items": ["t1-l2-composition"]},
        "seed_commitment": {
            "seeds_source": "private/seeds.json",
            "salt_source": "private/salt.bin",
        },
        "budgets": {"tokens": 200000, "wall_s": 3600},
        "integrity_checks": [
            {
                "gate": "MON-parity",
                "kind": "machine_check",
                "status": "passed",
                "record": "gates/parity.json",
                "owner_role": "controller",
            },
            {
                "gate": "STA-12",
                "kind": "external_review",
                "status": "pending",
                "record": None,
                "owner_role": "independent statistician",
            },
        ],
        "artifacts": {"graph": "graphs/expert.yaml", "tools": "tools"},
        "analysis": {"scripts": ["tools/analyze.py"], "seed": 7},
        "commands": ["uv run harness stats analyze --protocol P --records R"],
    }


def test_manifest_binds_every_artifact_and_withholds_seed_values(tmp_path):
    """CSE-15 / BND-12 / SFE-9 / SEM-9: every declared artifact, script, and
    passed-gate record is content-addressed; BND-13-style seed values never
    appear, only their salted commitment."""
    root = _tree(tmp_path)
    manifest = build_manifest(root, _declaration(), git_head="abc123")
    assert set(manifest["artifact_hashes"]) == {"graph", "tools"}
    assert manifest["artifact_hashes"]["graph"] == hash_path(root, "graphs/expert.yaml")
    assert manifest["analysis_script_hashes"] == {
        "tools/analyze.py": hash_path(root, "tools/analyze.py")
    }
    assert manifest["gate_record_hashes"] == {"MON-parity": hash_path(root, "gates/parity.json")}
    assert manifest["seed_commitment"].startswith("sha256:")
    assert "101" not in json.dumps(manifest)


def test_pending_external_review_can_never_be_frozen(tmp_path):
    """CSE-15 / FEL-18 / MON-10: a pending human gate (STA-12, CON-14) keeps
    the manifest at registered_pending_review even with a timestamp; only
    all-passed gates plus an explicit timestamp freeze it."""
    root = _tree(tmp_path)
    pending = build_manifest(
        root,
        _declaration(),
        git_head=None,
        timestamp="2026-09-05T00:00:00+00:00",
        timestamp_source="git",
    )
    assert pending["frozen"] is False
    assert pending["status"] == "registered_pending_review"
    assert pending["pending_gates"] == ["STA-12"]

    declaration = _declaration()
    (root / "gates" / "sta12.json").write_text('{"signed": true}\n')
    declaration["integrity_checks"][1].update({"status": "passed", "record": "gates/sta12.json"})
    frozen = build_manifest(
        root,
        declaration,
        git_head=None,
        timestamp="2026-09-05T00:00:00+00:00",
        timestamp_source="git",
    )
    assert frozen["frozen"] is True and frozen["pending_gates"] == []
    untimed = build_manifest(root, declaration, git_head=None)
    assert untimed["frozen"] is False


def test_passed_gate_without_record_and_missing_artifact_refuse(tmp_path):
    """CSE-10-shaped honesty: a gate cannot be marked passed without a retained
    record, and a missing artifact is a refusal, never an empty hash."""
    root = _tree(tmp_path)
    declaration = _declaration()
    declaration["integrity_checks"][0]["record"] = None
    with pytest.raises(FreezeError, match="declaration is invalid") as refused:
        build_manifest(root, declaration, git_head=None)
    assert any("must name its retained record" in d for d in refused.value.details)

    declaration = _declaration()
    declaration["artifacts"]["missing"] = "graphs/nope.yaml"
    with pytest.raises(FreezeError, match="artifact is missing"):
        build_manifest(root, declaration, git_head=None)


def test_check_detects_byte_drift_in_any_bound_input(tmp_path):
    """CSE-15 / BND-12 / FLT-9: after a freeze, any byte change to an artifact,
    analysis script, gate record, seed set, or the declaration itself is
    reported as drift with ok:false; an untouched tree checks clean."""
    root = _tree(tmp_path)
    manifest = build_manifest(root, _declaration(), git_head=None)
    assert check_manifest(root, manifest)["ok"] is True

    (root / "graphs" / "expert.yaml").write_text("nodes: [changed]\n")
    report = check_manifest(root, manifest)
    assert report["ok"] is False
    assert report["drift"] and report["drift"][0].startswith("artifact_hashes.graph")

    (root / "graphs" / "expert.yaml").write_text("nodes: []\n")
    (root / "private" / "seeds.json").write_text("[101, 102, 104]\n")
    assert any(d.startswith("seed_commitment") for d in check_manifest(root, manifest)["drift"])

    (root / "private" / "seeds.json").write_text("[101, 102, 103]\n")
    tampered = copy.deepcopy(manifest)
    tampered["declaration"]["budgets"]["tokens"] = 999999
    assert any(d.startswith("declaration_sha256") for d in check_manifest(root, tampered)["drift"])


def test_build_is_deterministic_and_reads_no_clock(tmp_path):
    """CON-5: identical inputs give byte-identical manifests; the only time
    field is the caller-supplied timestamp."""
    root = _tree(tmp_path)
    a = build_manifest(root, _declaration(), git_head="h")
    b = build_manifest(root, _declaration(), git_head="h")
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert a["timestamp"] is None and a["timestamp_source"] is None
    with pytest.raises(FreezeError, match="timestamp requires its source"):
        build_manifest(root, _declaration(), git_head="h", timestamp="2026-09-05T00:00:00+00:00")


def test_cli_build_and_check_follow_con8(tmp_path):
    """CON-8 / RPR-9 / HWP-14: JSON on stdout, exit 0 iff ok; build writes the
    manifest, check reports drift with exit 1, output colliding with the
    declaration is refused."""
    root = _tree(tmp_path)
    declaration = root / "declaration.json"
    declaration.write_text(json.dumps(_declaration()))
    manifest = root / "freeze-manifest.json"
    proc = run_module(
        "aisle.harness.cli",
        "freeze",
        "build",
        "--declaration",
        str(declaration),
        "--output",
        str(manifest),
        "--root",
        str(root),
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["ok"] is True and out["status"] == "registered_pending_review"
    assert json.loads(manifest.read_text())["campaign_id"] == "demo-campaign-v1"

    proc = run_module(
        "aisle.harness.cli", "freeze", "check", "--manifest", str(manifest), "--root", str(root)
    )
    assert proc.returncode == 0 and json.loads(proc.stdout)["ok"] is True

    (root / "tools" / "analyze.py").write_text("print('changed')\n")
    proc = run_module(
        "aisle.harness.cli", "freeze", "check", "--manifest", str(manifest), "--root", str(root)
    )
    assert proc.returncode == 1
    drift = json.loads(proc.stdout)["drift"]
    assert any(d.startswith("analysis_script_hashes.tools/analyze.py") for d in drift)

    proc = run_module(
        "aisle.harness.cli",
        "freeze",
        "build",
        "--declaration",
        str(declaration),
        "--output",
        str(declaration),
        "--root",
        str(root),
    )
    assert proc.returncode == 1 and "collides" in json.loads(proc.stdout)["error"]


def test_withheld_seed_sources_are_unverified_not_invented(tmp_path):
    """BND-13 / CSE-9: held-out seed sources live outside the worktree. A
    checker without them refuses by default; with the explicit allowance it
    reports the commitment as unverified and still checks every other hash."""
    root = _tree(tmp_path)
    manifest = build_manifest(root, _declaration(), git_head=None)
    (root / "private" / "seeds.json").unlink()
    with pytest.raises(FreezeError, match="seed commitment sources are missing"):
        check_manifest(root, manifest)
    report = check_manifest(root, manifest, require_seed_sources=False)
    assert report["ok"] is True and report["seed_commitment"] == "unverified"
    (root / "gates" / "parity.json").write_text('{"ok": false}\n')
    report = check_manifest(root, manifest, require_seed_sources=False)
    assert report["ok"] is False and report["drift"][0].startswith("gate_record_hashes.MON-parity")


def _successor(root):
    prior = build_manifest(root, _declaration(), git_head="old")
    (root / "prior.json").write_text(json.dumps(prior))
    declaration = _declaration()
    declaration["campaign_id"] = "demo-campaign-v2"
    declaration["superseded"] = "demo-campaign-v1 (runtime upgrade)"
    declaration["seed_commitment"]["inherited_from"] = "prior.json"
    declaration["artifacts"]["seed_commitment_predecessor"] = "prior.json"
    declaration["integrity_checks"].append(
        {
            "gate": "seed commitment verification",
            "kind": "machine_check",
            "status": "pending",
            "record": None,
            "owner_role": "holder of the private seed sources",
        }
    )
    return declaration, prior


def test_successor_preserves_withheld_commitment_without_claiming_verification(tmp_path):
    """BND-12 / BND-13: runtime re-registration preserves private seed identity
    and binds its predecessor, without certifying unavailable seed sources."""
    root = _tree(tmp_path)
    declaration, prior = _successor(root)
    (root / "private/seeds.json").unlink()
    (root / "graphs/expert.yaml").write_text("nodes: [changed]\n")
    manifest = build_manifest(root, declaration, git_head=None)
    assert manifest["seed_commitment"] == prior["seed_commitment"]
    assert manifest["artifact_hashes"]["graph"] != prior["artifact_hashes"]["graph"]
    assert manifest["frozen"] is False
    assert "seed commitment verification" in manifest["pending_gates"]
    report = check_manifest(root, manifest, require_seed_sources=False)
    assert report["ok"] is True and report["seed_commitment"] == "unverified"
    forged = copy.deepcopy(manifest)
    forged["seed_commitment"] = "sha256:" + "0" * 64
    assert check_manifest(root, forged, require_seed_sources=False)["ok"] is False
    with pytest.raises(FreezeError, match="seed commitment sources are missing"):
        check_manifest(root, manifest)
    (root / "prior.json").write_text(json.dumps(prior, indent=2))
    assert check_manifest(root, manifest, require_seed_sources=False)["ok"] is False


@pytest.mark.parametrize(
    "mutation", ["rules", "parent", "artifact", "gate", "digest", "id", "purpose"]
)
def test_successor_refuses_unbound_or_changed_seed_identity(tmp_path, mutation):
    """BND-12 / BND-13: inherited commitments cannot disguise changed seeds,
    missing lineage, corrupt declarations, or self-attested verification."""
    root = _tree(tmp_path)
    declaration, prior = _successor(root)
    (root / "private/seeds.json").unlink()
    if mutation == "rules":
        declaration["seed_commitment"]["rule"] = "different seeds"
    elif mutation == "parent":
        declaration["superseded"] = "another-campaign (runtime upgrade)"
    elif mutation == "artifact":
        del declaration["artifacts"]["seed_commitment_predecessor"]
    elif mutation == "gate":
        declaration["integrity_checks"].pop()
    elif mutation == "digest":
        prior["declaration"]["campaign_id"] = "tampered"
        (root / "prior.json").write_text(json.dumps(prior))
    elif mutation == "id":
        declaration["campaign_id"] = prior["campaign_id"]
    elif mutation == "purpose":
        declaration["purpose"] = "calibration"
    with pytest.raises(FreezeError):
        build_manifest(root, declaration, git_head=None)


def test_successor_rejects_restored_seed_sources_that_disagree(tmp_path):
    """BND-13: available sources must match the inherited commitment."""
    root = _tree(tmp_path)
    declaration, _ = _successor(root)
    (root / "private/seeds.json").write_text("[999]\n")
    with pytest.raises(FreezeError, match="seed sources disagree"):
        build_manifest(root, declaration, git_head=None)


def test_inherited_commitment_cannot_freeze_with_all_other_gates_passed(tmp_path):
    """BND-13 / CON-5: inheritance never certifies absent sources, even with
    an explicit timestamp and all of the campaign's other gates passed."""
    root = _tree(tmp_path)
    declaration, prior = _successor(root)
    declaration["integrity_checks"] = [
        g for g in declaration["integrity_checks"] if g["gate"] != "STA-12"
    ]
    (root / "private/seeds.json").unlink()
    manifest = build_manifest(
        root,
        declaration,
        git_head=None,
        timestamp="2026-09-06T00:00:00+00:00",
        timestamp_source="test",
    )
    assert manifest["seed_commitment"] == prior["seed_commitment"]
    assert manifest["frozen"] is False
    assert manifest["pending_gates"] == ["seed commitment verification"]


def test_successor_cli_preserves_predecessor_and_reports_pending_status(tmp_path):
    """BND-12 / BND-13 / CON-8: CLI inheritance is explicit, pending, and
    cannot overwrite the evidence whose commitment it carries forward."""
    root = _tree(tmp_path)
    declaration, prior = _successor(root)
    (root / "declaration.json").write_text(json.dumps(declaration))
    (root / "private/seeds.json").unlink()
    args = (
        "aisle.harness.cli",
        "freeze",
        "build",
        "--root",
        str(root),
        "--declaration",
        str(root / "declaration.json"),
    )
    result = run_module(*args, "--output", str(root / "successor.json"))
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is True and report["status"] == "registered_pending_review"
    assert report["seed_commitment"] == prior["seed_commitment"]
    prior_bytes = (root / "prior.json").read_bytes()
    result = run_module(*args, "--output", str(root / "prior.json"))
    assert result.returncode == 1 and "collides" in json.loads(result.stdout)["error"]
    assert (root / "prior.json").read_bytes() == prior_bytes


def _committed_manifests() -> list[Path]:
    return sorted((REPO_ROOT / "analysis" / "freeze").glob("*/freeze-manifest.json"))


def test_committed_registrations_check_clean_with_withheld_seeds():
    """CSE-15 / FEL-18 / SFE-9 / SEM-9 / BND-12 / FLT-9: every committed
    campaign registration still binds the bytes it hashed, and none of them
    claims a freeze the spec hands to a human. A registration whose bytes
    moved is retained as a drifted record ONLY when a newer committed
    registration names it in `superseded`; drift with no successor is the
    refusal the registry promises (analysis/freeze/README.md)."""
    manifests = _committed_manifests()
    assert len(manifests) == 158
    superseded_ids: set[str] = set()
    for path in manifests:
        declaration = json.loads(path.with_name("declaration.json").read_text())
        note = declaration.get("superseded")
        if note:
            superseded_ids.add(note.split(" (", 1)[0])
    for path in manifests:
        manifest = json.loads(path.read_text())
        report = check_manifest(REPO_ROOT, manifest, require_seed_sources=False)
        campaign_id = manifest["declaration"]["campaign_id"]
        if campaign_id in superseded_ids:
            # retained drifted record: its successor binds the current bytes
            assert path.parent.name == campaign_id
        else:
            assert report["ok"] is True, (path.parent.name, report["drift"])
        assert manifest["frozen"] is False
        assert manifest["status"] == "registered_pending_review"
        assert manifest["pending_gates"], path
        declaration = json.loads(path.with_name("declaration.json").read_text())
        assert declaration == manifest["declaration"], path
        assert not any(
            "/Users/" in v for v in declaration["seed_commitment"].values() if isinstance(v, str)
        )
    current = {json.loads(p.read_text())["declaration"]["campaign_id"] for p in manifests}
    assert superseded_ids <= current, "a superseded note names a registration that is not committed"


def test_confirmatory_registrations_carry_a_refused_freeze():
    """STA-1 / STA-12 / CSE-8: the two confirmatory registrations hold a SPEC
    400 protocol whose power output is labeled an assumption and whose
    freeze validation is a retained refusal, not a pass."""
    for cid in ("cse-causal-study-v1", "fel-fault-evidence-study-v1"):
        folder = REPO_ROOT / "analysis" / "freeze" / cid
        power = json.loads((folder / "power.json").read_text())
        assert power["ok"] is True
        assert "ASSUMPTION" in power["assumptions"]["assumption_note"]
        refusal = json.loads((folder / "protocol-freeze-refusal.json").read_text())
        assert refusal["ok"] is False
        assert "independent statistical review" in refusal["errors"][0]


@pytest.mark.parametrize("previous_version,current_version", [(6, 7), (7, 8), (8, 9), (9, 10)])
def test_hardened_perception_registration_requires_a_new_audit(previous_version, current_version):
    """BND-5/BND-12: a changed auditor cannot inherit a passed historical audit."""
    root = REPO_ROOT / "analysis/freeze"
    previous = json.loads(
        (root / f"bnd-task-band-calibration-v{previous_version}/freeze-manifest.json").read_text()
    )
    current = json.loads(
        (root / f"bnd-task-band-calibration-v{current_version}/freeze-manifest.json").read_text()
    )
    assert current["seed_commitment"] == previous["seed_commitment"]
    assert "BND-5 perception audit" in current["pending_gates"]
    assert "BND-5 perception audit" not in current["gate_record_hashes"]
    assert current["frozen"] is False


def test_shared_cli_successor_preserves_bnd_protocol_and_review_gates():
    """BND-12/BND-13: shared CLI changes need a successor without changing calibration rules."""
    root = REPO_ROOT / "analysis/freeze"
    previous = json.loads((root / "bnd-task-band-calibration-v14/freeze-manifest.json").read_text())
    current = json.loads((root / "bnd-task-band-calibration-v15/freeze-manifest.json").read_text())
    assert current["seed_commitment"] == previous["seed_commitment"]
    for key in (
        "analysis",
        "budgets",
        "decision_rules",
        "disposition",
        "endpoints",
        "exclusions",
        "hypotheses",
        "instrument_set",
        "integrity_checks",
    ):
        assert current["declaration"][key] == previous["declaration"][key]
    assert current["pending_gates"] == previous["pending_gates"]
    assert not current["frozen"]
    # G1 support and the budget-lifecycle fix changed the shared CLI again; the latest
    # BND successor binds it
    latest = json.loads((root / "bnd-task-band-calibration-v33/freeze-manifest.json").read_text())
    assert latest["artifact_hashes"]["perception_cli"] == hash_path(
        REPO_ROOT, "src/aisle/harness/cli.py"
    )


@pytest.mark.parametrize(
    ("previous_id", "current_id"),
    [
        ("bnd-task-band-calibration-v15", "bnd-task-band-calibration-v16"),
        ("cse-causal-study-v27", "cse-causal-study-v28"),
        ("cse-causal-study-pilot-v13", "cse-causal-study-pilot-v14"),
    ],
)
def test_engine_lock_successors_preserve_protocol_and_gates(previous_id, current_id):
    """BND-12/BND-13/CSE-15, ADR-70: moving the engine wheels into the lock needs
    successors that change only identity and lineage, and bind the new lock."""
    root = REPO_ROOT / "analysis/freeze"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    assert current["seed_commitment"] == previous["seed_commitment"]
    assert current["pending_gates"] == previous["pending_gates"]
    assert current["gate_record_hashes"] == previous["gate_record_hashes"]
    assert not current["frozen"]
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    assert current["declaration"]["seed_commitment"]["inherited_from"] == lineage
    assert current["declaration"]["superseded"].startswith(f"{previous_id} (")
    unchanged = set(previous["declaration"]) - {"campaign_id", "superseded", "artifacts"}
    unchanged.discard("seed_commitment")
    for key in unchanged:
        assert current["declaration"][key] == previous["declaration"][key], key
    lock = "lock" if "lock" in current["artifact_hashes"] else "dependency_lock"
    # that lock stayed in place until the Dora 1.2.0 upgrade; its successor binds the current one
    series = current_id.rsplit("-v", 1)[0]
    (last_id,) = (key for key in DORA_1_2_SUCCESSORS if key.rsplit("-v", 1)[0] == series)
    last = _load_registration(last_id)
    assert current["artifact_hashes"][lock] == last["artifact_hashes"][lock]
    dora = _dora_1_2_successor(last_id)
    assert dora["artifact_hashes"][lock] != last["artifact_hashes"][lock]
    # the Nexus 0.3.0 wheel moved it again
    latest = _current_after_dora_1_2(last_id)
    assert latest["artifact_hashes"][lock] == hash_path(REPO_ROOT, "uv.lock")


def test_pilot_purpose_registers_as_its_own_campaign(tmp_path):
    """STA-3 / CSE-8 / ADR-66: `pilot` is an accepted registration purpose,
    so a pilot can be registered under its own campaign id and checked like
    any other declaration. Lineage protection (a successor may not change
    purpose) is the generic rule exercised by
    test_successor_refuses_unbound_or_changed_seed_identity; this test only
    covers acceptance."""
    root = _tree(tmp_path)
    declaration = _declaration()
    declaration["campaign_id"] = "demo-campaign-pilot-v1"
    declaration["purpose"] = "pilot"
    manifest = build_manifest(root, declaration, git_head=None)
    assert manifest["purpose"] == "pilot"
    assert manifest["campaign_id"] == "demo-campaign-pilot-v1"
    assert check_manifest(root, manifest)["ok"] is True


@pytest.mark.parametrize(
    "previous_id,current_id",
    [
        ("cse-causal-study-v22", "cse-causal-study-v23"),
        ("cse-causal-study-pilot-v8", "cse-causal-study-pilot-v9"),
        ("bnd-task-band-calibration-v13", "bnd-task-band-calibration-v14"),
    ],
)
def test_public_observation_successors_preserve_study_and_gate_state(previous_id, current_id):
    """CSE-15/BND-12: new boundary bytes cannot reset study rules or approve gates."""
    root = REPO_ROOT / "analysis/freeze"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    for field in (
        "instrument_set",
        "hypotheses",
        "endpoints",
        "decision_rules",
        "exclusions",
        "budgets",
        "analysis",
        "purpose",
    ):
        assert new[field] == old[field]
    assert current["seed_commitment"] == previous["seed_commitment"]
    predecessor = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    assert new["seed_commitment"]["inherited_from"] == predecessor
    assert new["artifacts"]["seed_commitment_predecessor"] == predecessor
    assert new["superseded"].startswith(previous_id + " (")
    assert [(g["gate"], g["status"], g["record"]) for g in new["integrity_checks"]] == [
        (g["gate"], g["status"], g["record"]) for g in old["integrity_checks"]
    ]
    assert not current["frozen"]
    assert current["status"] == "registered_pending_review"
    assert "src/aisle/harness/pilot_policy_surface.py" in new["artifacts"].values()
    if current_id.startswith("cse-"):
        assert "graphs/pilot_t1_l2_typed.yaml" in new["artifacts"].values()
        assert "graphs/pilot_t1_l2_monolithic.yaml" in new["artifacts"].values()


@pytest.mark.parametrize(
    ("previous_id", "current_id"),
    [
        ("bnd-task-band-calibration-v16", "bnd-task-band-calibration-v17"),
        ("cse-causal-study-v29", "cse-causal-study-v30"),
        ("cse-causal-study-pilot-v15", "cse-causal-study-pilot-v16"),
        ("flt-bank-calibration-v7", "flt-bank-calibration-v8"),
        ("sfe-held-command-ablation-v4", "sfe-held-command-ablation-v5"),
    ],
)
def test_palm_clearance_successors_preserve_protocol_and_gates(previous_id, current_id):
    """BND-12/BND-13/CSE-15/FLT-9/SFE-9, ADR-72: the palm-clearance change to
    the frozen scene config and the motion nodes needs successors that change
    only identity, and bind the new bytes."""
    root = REPO_ROOT / "analysis/freeze"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    assert current["seed_commitment"] == previous["seed_commitment"]
    assert current["pending_gates"] == previous["pending_gates"]
    assert not current["frozen"]
    assert current["declaration"]["superseded"].startswith(f"{previous_id} (")
    # `artifacts` names the predecessor manifest as the seed lineage, so it
    # moves with the identity; its other entries are checked by path below
    unchanged = set(previous["declaration"]) - {
        "campaign_id",
        "superseded",
        "seed_commitment",
        "artifacts",
        "commands",
    }
    for key in unchanged:
        assert current["declaration"][key] == previous["declaration"][key], key
    # a command may check the predecessor manifest by path; nothing else moves
    older = previous["declaration"]["seed_commitment"].get("inherited_from", "")
    assert current["declaration"]["commands"] == [
        command.replace(older, f"analysis/freeze/{previous_id}/freeze-manifest.json")
        if older
        else command
        for command in previous["declaration"]["commands"]
    ]
    lineage = {"seed_commitment_predecessor"}
    assert {
        name: path
        for name, path in current["declaration"]["artifacts"].items()
        if name not in lineage
    } == {
        name: path
        for name, path in previous["declaration"]["artifacts"].items()
        if name not in lineage
    }
    # CSE's later P3 capture successor now binds the live controller bytes;
    # the palm-clearance registration above remains historical evidence.
    successor_id = {
        "cse-causal-study-v30": "cse-causal-study-v32",
        "cse-causal-study-pilot-v16": "cse-causal-study-pilot-v18",
    }.get(current_id)
    if successor_id:
        successor = json.loads((root / successor_id / "freeze-manifest.json").read_text())
        immediate = {
            "cse-causal-study-v30": "cse-causal-study-v31",
            "cse-causal-study-pilot-v16": "cse-causal-study-pilot-v17",
        }[current_id]
        predecessor = json.loads((root / immediate / "freeze-manifest.json").read_text())
        assert predecessor["declaration"]["superseded"].startswith(f"{current_id} (")
        assert successor["declaration"]["superseded"].startswith(f"{immediate} (")
        latest_id = {
            "cse-causal-study-v32": "cse-causal-study-v33",
            "cse-causal-study-pilot-v18": "cse-causal-study-pilot-v19",
        }[successor_id]
        latest = json.loads((root / latest_id / "freeze-manifest.json").read_text())
        assert latest["declaration"]["superseded"].startswith(f"{successor_id} (")
        _assert_validator_successor_current(latest_id)
    elif current_id == "bnd-task-band-calibration-v17":
        # the SO-101 SPEC manifests moved the registry hash; v18 binds the current bytes
        test_spec_so101_registry_successor_preserves_protocol_and_gates()
    else:
        # flt v8 and sfe v5: the G1 frozen-set change moved their bound bytes
        _assert_g1_successor_current(current_id)


def test_spec_so101_registry_successor_preserves_protocol_and_gates():
    """BND-12/BND-13, CAP-7: three SO-101 SPEC manifests entered the registry, so
    BND needs a successor that changes only identity and binds the new bytes."""
    root = REPO_ROOT / "analysis/freeze"
    previous_id, current_id = "bnd-task-band-calibration-v17", "bnd-task-band-calibration-v18"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    assert current["seed_commitment"] == previous["seed_commitment"]
    assert current["pending_gates"] == previous["pending_gates"]
    assert not current["frozen"] and current["status"] == "registered_pending_review"
    assert current["declaration"]["superseded"].startswith(f"{previous_id} (")
    for key in set(previous["declaration"]) - {
        "campaign_id",
        "superseded",
        "seed_commitment",
        "artifacts",
    }:
        assert current["declaration"][key] == previous["declaration"][key], key
    lineage = "seed_commitment_predecessor"
    assert {k: v for k, v in current["declaration"]["artifacts"].items() if k != lineage} == {
        k: v for k, v in previous["declaration"]["artifacts"].items() if k != lineage
    }
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved == {"registry", lineage}
    # the P3 task-host manifest moved the registry hash again; v19 binds the current bytes
    test_p3_task_host_registry_successor_preserves_protocol_and_gates()


def test_p3_task_host_registry_successor_preserves_protocol_and_gates():
    """BND-12/BND-13, CAP-7: the sandbox P3 task-host manifest entered the registry, so
    BND needs a successor that changes only identity and binds the new bytes."""
    root = REPO_ROOT / "analysis/freeze"
    previous_id, current_id = "bnd-task-band-calibration-v18", "bnd-task-band-calibration-v19"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    assert current["seed_commitment"] == previous["seed_commitment"]
    assert current["pending_gates"] == previous["pending_gates"]
    assert not current["frozen"] and current["status"] == "registered_pending_review"
    assert current["declaration"]["superseded"].startswith(f"{previous_id} (")
    for key in set(previous["declaration"]) - {
        "campaign_id",
        "superseded",
        "seed_commitment",
        "artifacts",
    }:
        assert current["declaration"][key] == previous["declaration"][key], key
    lineage = "seed_commitment_predecessor"
    assert {k: v for k, v in current["declaration"]["artifacts"].items() if k != lineage} == {
        k: v for k, v in previous["declaration"]["artifacts"].items() if k != lineage
    }
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved == {"registry", lineage}
    _assert_g1_successor_current(current_id)


@pytest.mark.parametrize("successors", [GATED_BRIDGE_SUCCESSORS, G1_REGISTRY_SUCCESSORS])
def test_registry_entry_successors_preserve_protocol_and_gates(successors):
    """BND-12/BND-13, CAP-7, ADR-75: agent-authored manifests entered the registry, so
    BND needs a successor that changes only identity and lineage, binds the new registry
    bytes, keeps the seed commitment and every pending gate, and stays unfrozen."""
    root = REPO_ROOT / "analysis/freeze"
    ((previous_id, current_id),) = successors.items()
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    assert current["seed_commitment"] == previous["seed_commitment"]
    assert current["pending_gates"] == previous["pending_gates"]
    assert not current["frozen"] and current["status"] == "registered_pending_review"
    assert current["timestamp"] is None and current["timestamp_source"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved == {"registry", "seed_commitment_predecessor"}
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = (
        _current_after_dora_1_2(current_id)
        if current_id in DORA_1_2_SUCCESSORS
        else _latest(current_id)
    )
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(
    ("previous_id", "current_id"),
    [
        ("cse-causal-study-v30", "cse-causal-study-v31"),
        ("cse-causal-study-pilot-v16", "cse-causal-study-pilot-v17"),
    ],
)
def test_p3_capture_successors_preserve_protocol_and_pending_gates(previous_id, current_id):
    """CSE-15/CON-5: capture source drift needs a pending successor, never a rewritten freeze."""
    root = REPO_ROOT / "analysis/freeze"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    assert current["seed_commitment"] == previous["seed_commitment"]
    assert current["pending_gates"] == previous["pending_gates"]
    assert current["gate_record_hashes"] == previous["gate_record_hashes"]
    assert current["analysis_script_hashes"] == previous["analysis_script_hashes"]
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False
    assert current["timestamp"] is None
    assert new["superseded"].startswith(f"{previous_id} (")
    for key in set(old) - {"campaign_id", "superseded", "seed_commitment", "artifacts", "commands"}:
        assert new[key] == old[key], key
    predecessor = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    assert new["seed_commitment"] == old["seed_commitment"] | {"inherited_from": predecessor}
    helper = "src/aisle/harness/execution_capture.py"
    assert new["artifacts"] == old["artifacts"] | {
        "seed_commitment_predecessor": predecessor,
        f"matched_source:{helper}": helper,
    }
    assert new["commands"] == [
        command.replace(old["seed_commitment"]["inherited_from"], predecessor)
        for command in old["commands"]
    ]
    assert current["artifact_hashes"][f"matched_source:{helper}"] == hash_path(REPO_ROOT, helper)
    latest_id = {
        "cse-causal-study-v31": "cse-causal-study-v32",
        "cse-causal-study-pilot-v17": "cse-causal-study-pilot-v18",
    }[current_id]
    latest = json.loads((root / latest_id / "freeze-manifest.json").read_text())
    assert latest["declaration"]["superseded"].startswith(f"{current_id} (")
    successor_id = {
        "cse-causal-study-v32": "cse-causal-study-v33",
        "cse-causal-study-pilot-v18": "cse-causal-study-pilot-v19",
    }[latest_id]
    successor = json.loads((root / successor_id / "freeze-manifest.json").read_text())
    assert successor["declaration"]["superseded"].startswith(f"{latest_id} (")
    _assert_validator_successor_current(successor_id)
    drift = check_manifest(REPO_ROOT, previous, require_seed_sources=False)
    assert drift["ok"] is False
    assert {entry.split(": sha256:", 1)[0] for entry in drift["drift"]} == {
        "artifact_hashes.matched_source:src/aisle/harness/rollout.py",
        "artifact_hashes.matched_source:src/aisle/harness/validate.py",
        "artifact_hashes.public_observation_source:analysis/monolithic-control/experts-t1-l2-v1.json",
        "artifact_hashes.public_observation_source:analysis/monolithic-control/treatment-table-t1-l2-v1.json",
        "artifact_hashes.treatment_table",
        # moved by Unitree G1 support; bound again by the G1 successors
        "artifact_hashes.matched_source:env/limits.toml",
        "artifact_hashes.matched_source:src/aisle/embodiment.py",
        "artifact_hashes.matched_source:src/aisle/harness/cli.py",
        "artifact_hashes.matched_source:src/aisle/kinematics.py",
        "artifact_hashes.matched_source:src/aisle/monolith/confinement.py",
        "artifact_hashes.matched_source:src/aisle/nodes/budget_guard.py",
        "artifact_hashes.matched_source:src/aisle/scenes/pharmacy.py",
        "artifact_hashes.matched_source:src/aisle/scenes/physics.toml",
        "artifact_hashes.research_prompt",
        "artifact_hashes.simulator_bridge",
        # moved by the robot's friction (#721); bound again by v50 and pilot v36
        "artifact_hashes.matched_source:src/aisle/scenes/store.py",
        # moved by the picture age limit (#716); bound again by v49 and pilot v35
        "artifact_hashes.matched_source:src/aisle/nodes/l2_pose.py",
        # moved by the issue #519 helper removal; bound again by v37 and pilot v23
        "artifact_hashes.matched_source:src/aisle/harness/monolithic.py",
        "artifact_hashes.monolithic_validators",
        # moved by the Dora 1.2.0 upgrade; bound again by v38 and pilot v24
        "artifact_hashes.dependency_declaration",
        "artifact_hashes.dependency_lock",
        "artifact_hashes.dora_runtime_selection",
        # moved by the token-count fix (#723); bound again by v45 and pilot v31
        "artifact_hashes.matched_source:tools/campaign.py",
        "artifact_hashes.session_runner",
        # moved by the process-cleanup fix; bound again by v39 and pilot v25
        "artifact_hashes.matched_source:src/aisle/harness/code_mode_runner.py",
        "artifact_hashes.matched_source:src/aisle/harness/frontend_app_server.py",
        # moved by the run-identity fix; bound again by v41 and pilot v27
        "artifact_hashes.matched_source:src/aisle/harness/rollout_client.py",
    }


@pytest.mark.parametrize(
    ("previous_id", "current_id"),
    [
        ("cse-causal-study-v31", "cse-causal-study-v32"),
        ("cse-causal-study-pilot-v17", "cse-causal-study-pilot-v18"),
    ],
)
def test_p3_sequence_successors_preserve_study_and_pending_gates(previous_id, current_id):
    """CSE-15/CON-5: sequencing source updates never rewrite a historical registration."""
    root = REPO_ROOT / "analysis/freeze"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    assert new["superseded"].startswith(f"{previous_id} (")
    for key in set(old) - {"campaign_id", "superseded", "seed_commitment", "artifacts", "commands"}:
        assert new[key] == old[key], key
    predecessor = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    assert new["seed_commitment"] == old["seed_commitment"] | {"inherited_from": predecessor}
    assert new["artifacts"] == old["artifacts"] | {"seed_commitment_predecessor": predecessor}
    assert new["commands"] == [
        command.replace(old["seed_commitment"]["inherited_from"], predecessor)
        for command in old["commands"]
    ]
    successor_id = {
        "cse-causal-study-v32": "cse-causal-study-v33",
        "cse-causal-study-pilot-v18": "cse-causal-study-pilot-v19",
    }[current_id]
    successor = json.loads((root / successor_id / "freeze-manifest.json").read_text())
    assert successor["declaration"]["superseded"].startswith(f"{current_id} (")
    _assert_validator_successor_current(successor_id)
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False


@pytest.mark.parametrize(
    ("previous_id", "current_id"),
    [
        ("cse-causal-study-v32", "cse-causal-study-v33"),
        ("cse-causal-study-pilot-v18", "cse-causal-study-pilot-v19"),
    ],
)
def test_p3_completion_successors_change_only_source_and_lineage(previous_id, current_id):
    """CSE-15/CON-5: completion source/table bindings preserve study design and pending gates."""
    root = REPO_ROOT / "analysis/freeze"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    assert new["superseded"].startswith(f"{previous_id} (")
    for key in set(old) - {"campaign_id", "superseded", "seed_commitment", "artifacts", "commands"}:
        assert new[key] == old[key], key
    predecessor = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    assert new["seed_commitment"] == old["seed_commitment"] | {"inherited_from": predecessor}
    assert new["artifacts"] == old["artifacts"] | {"seed_commitment_predecessor": predecessor}
    assert new["commands"] == [
        command.replace(old["seed_commitment"]["inherited_from"], predecessor)
        for command in old["commands"]
    ]
    changed = {
        key
        for key in current["artifact_hashes"]
        if current["artifact_hashes"][key] != previous["artifact_hashes"][key]
    }
    assert changed == {
        "seed_commitment_predecessor",
        "matched_source:src/aisle/harness/rollout.py",
        "treatment_table",
    }
    _assert_validator_successor_current(current_id)


@pytest.mark.parametrize(
    ("previous_id", "current_id"),
    [
        ("cse-causal-study-v33", "cse-causal-study-v34"),
        ("cse-causal-study-pilot-v19", "cse-causal-study-pilot-v20"),
    ],
)
def test_validator_safety_successors_preserve_protocol_and_gates(previous_id, current_id):
    """CSE-15, MON-1, VAL-5: validator fixes rebind pending records without changing the study."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous = json.loads((REPO_ROOT / lineage).read_text())
    current = json.loads(
        (REPO_ROOT / "analysis/freeze" / current_id / "freeze-manifest.json").read_text()
    )
    old, new = previous["declaration"], current["declaration"]
    assert new["campaign_id"] == current_id
    assert new["superseded"].startswith(previous_id + " (")
    assert new["seed_commitment"] == {**old["seed_commitment"], "inherited_from": lineage}
    assert new["artifacts"] == {**old["artifacts"], "seed_commitment_predecessor": lineage}
    for key in set(old) - {"campaign_id", "superseded", "seed_commitment", "artifacts", "commands"}:
        assert new[key] == old[key], key
    assert new["commands"] == [
        command.replace(old["seed_commitment"]["inherited_from"], lineage)
        for command in old["commands"]
    ]
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False
    assert current["timestamp"] is None and current["timestamp_source"] is None
    assert current["artifact_hashes"]["seed_commitment_predecessor"] == hash_path(
        REPO_ROOT, lineage
    )
    assert {
        key
        for key in current["artifact_hashes"]
        if current["artifact_hashes"][key] != previous["artifact_hashes"][key]
    } == {
        "seed_commitment_predecessor",
        "matched_source:src/aisle/harness/validate.py",
        "treatment_table",
        # v33/pilot-v19 bound a T1-L2 record already stale against rollout.py.
        "public_observation_source:analysis/monolithic-control/treatment-table-t1-l2-v1.json",
    }
    _assert_g1_successor_current(current_id)


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(G1_SUCCESSORS.items()))
def test_g1_successors_change_only_identity_lineage_and_bound_bytes(previous_id, current_id):
    """CSE-15, FLT-9, SFE-9, SEM-9, BND-12, CON-7: Unitree G1 support changed the frozen
    set and shared sources, so each registration that bound those bytes has a successor.
    It changes identity and lineage only, keeps the seed commitment and every pending
    gate, stays unfrozen, and binds the current bytes."""
    root = REPO_ROOT / "analysis/freeze"
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    assert new["campaign_id"] == current_id
    assert new["superseded"].startswith(previous_id + " (")
    expected = {**old, "campaign_id": current_id, "superseded": new["superseded"]}
    if "inherited_from" in old["seed_commitment"]:
        expected["seed_commitment"] = {**old["seed_commitment"], "inherited_from": lineage}
    if "seed_commitment_predecessor" in old["artifacts"]:
        expected["artifacts"] = {**old["artifacts"], "seed_commitment_predecessor": lineage}
    assert new == expected
    assert current["seed_commitment"] == previous["seed_commitment"]
    assert current["pending_gates"] == previous["pending_gates"]
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False
    assert current["timestamp"] is None and current["timestamp_source"] is None
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    _assert_g1_successor_current(previous_id)


@pytest.mark.parametrize(
    ("previous_id", "current_id"),
    sorted(item for item in SPEC_APPROVAL_SUCCESSORS.items() if not item[0].startswith("flt-")),
)
def test_spec_approval_successors_move_only_the_spec_bytes(previous_id, current_id):
    """SFE-9, SEM-9, CON-14: the owner's acceptance of SPEC 470 and SPEC 480 changes
    each spec's status line, so the registration that bound those bytes has a successor.
    It changes identity, lineage and the spec hash only, keeps every pending gate
    (including the CON-14 gate, which a registration cannot attest for itself), and
    stays unfrozen."""
    root = REPO_ROOT / "analysis/freeze"
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    expected = {**old, "campaign_id": current_id, "superseded": new["superseded"]}
    if "inherited_from" in old["seed_commitment"]:
        expected["seed_commitment"] = {**old["seed_commitment"], "inherited_from": lineage}
    if "seed_commitment_predecessor" in old["artifacts"]:
        expected["artifacts"] = {**old["artifacts"], "seed_commitment_predecessor": lineage}
    assert new == expected
    assert new["superseded"].startswith(previous_id + " (")
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert any("CON-14" in gate for gate in current["pending_gates"])
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved - {"seed_commitment_predecessor"} == {"spec"}
    assert check_manifest(REPO_ROOT, _latest(current_id), require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(SPEC_460_TABLE_SUCCESSORS.items()))
def test_spec_460_approval_successors_move_only_the_treatment_tables(previous_id, current_id):
    """CSE-15, MON-1, CON-14: the owner's acceptance of SPEC 460 changes the spec's
    status line, and the MON-1 treatment tables carry that spec's hash, so each
    causal-study registration that bound the tables has a successor. It changes identity
    and lineage only, binds the regenerated tables, keeps the seed commitment and every
    pending gate, and stays unfrozen."""
    root = REPO_ROOT / "analysis/freeze"
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    expected = {**old, "campaign_id": current_id, "superseded": new["superseded"]}
    expected["seed_commitment"] = {**old["seed_commitment"], "inherited_from": lineage}
    expected["artifacts"] = {**old["artifacts"], "seed_commitment_predecessor": lineage}
    assert new == expected
    assert new["superseded"].startswith(previous_id + " (")
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved - {"seed_commitment_predecessor"} == {
        "treatment_table",
        "public_observation_source:analysis/monolithic-control/treatment-table-t1-l2-v1.json",
    }
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    _assert_g1_successor_current(next(k for k, v in G1_SUCCESSORS.items() if v == previous_id))


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(UNUSED_HELPER_SUCCESSORS.items()))
def test_unused_helper_removal_successors_move_only_the_monolithic_source(previous_id, current_id):
    """CSE-15, MON-8, CON-7: issue #519 removes the unused validate_common_evidence
    helper from the hash-pinned monolithic.py, so each causal-study registration that
    bound it has a successor. It changes identity and lineage only, binds the new source
    bytes, keeps the seed commitment and every pending gate (including the MON-8/MON-12
    matched-session acceptance gate) and stays unfrozen."""
    root = REPO_ROOT / "analysis/freeze"
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    expected = {**old, "campaign_id": current_id, "superseded": new["superseded"]}
    expected["seed_commitment"] = {**old["seed_commitment"], "inherited_from": lineage}
    expected["artifacts"] = {**old["artifacts"], "seed_commitment_predecessor": lineage}
    assert new == expected
    assert new["superseded"].startswith(previous_id + " (")
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert any("#519" in gate for gate in current["pending_gates"])
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved - {"seed_commitment_predecessor"} == {
        "matched_source:src/aisle/harness/monolithic.py",
        "monolithic_validators",
    }
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _current_after_dora_1_2(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(DORA_1_2_SUCCESSORS.items()))
def test_dora_1_2_successors_move_only_the_dependency_pins(previous_id, current_id):
    """BND-12/BND-13/CSE-15, CON-7: the Dora 1.2.0 upgrade changes the dependency pins, so
    each registration that bound them has a successor. It changes identity and lineage
    only, binds the new pins, keeps the seed commitment and every pending gate, and stays
    unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _dora_1_2_successor(previous_id)
    old, new = previous["declaration"], current["declaration"]
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    pins = (
        {"lock"}
        if current_id.startswith("bnd-")
        else {"dependency_declaration", "dependency_lock", "dora_runtime_selection"}
    )
    assert moved == pins | {"seed_commitment_predecessor"}
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _current_after_dora_1_2(previous_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(PROCESS_CLEANUP_SUCCESSORS.items()))
def test_process_cleanup_successors_move_only_the_frontend_runners(previous_id, current_id):
    """CSE-15, MON-13, CON-7: the process-cleanup fix changes two hash-pinned sources, so
    each causal-study registration has a successor. It changes identity and lineage only,
    binds the new source bytes, keeps the seed commitment and every pending gate, and
    stays unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved == {
        "matched_source:src/aisle/harness/code_mode_runner.py",
        "matched_source:src/aisle/harness/frontend_app_server.py",
        "seed_commitment_predecessor",
    }
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(NEXUS_0_3_SUCCESSORS.items()))
def test_nexus_0_3_successors_move_only_the_dependency_pins(previous_id, current_id):
    """BND-12/BND-13/CSE-15, CON-7, ADR-70: the Nexus 0.3.0 wheel changes the dependency
    pins, so each registration that bound them has a successor. It changes identity and
    lineage only, binds the new pins, keeps the seed commitment and every pending gate,
    and stays unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    pins = (
        {"lock"} if current_id.startswith("bnd-") else {"dependency_declaration", "dependency_lock"}
    )
    assert moved == pins | {"seed_commitment_predecessor"}
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(RUN_IDENTITY_SUCCESSORS.items()))
def test_run_identity_successors_move_only_the_rollout_sources(previous_id, current_id):
    """CSE-15, CON-7, HAR-1: the run-identity fix changes two hash-pinned sources, so each
    causal-study registration has a successor. It changes identity and lineage only,
    binds the new source bytes, keeps the seed commitment and every pending gate, and
    stays unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved == {
        "matched_source:src/aisle/harness/rollout.py",
        "matched_source:src/aisle/harness/rollout_client.py",
        "seed_commitment_predecessor",
        *TREATMENT_TABLE_KEYS,
    }
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(BUDGET_LIFECYCLE_SUCCESSORS.items()))
def test_budget_lifecycle_successors_move_only_the_runner_and_the_cli(previous_id, current_id):
    """BND-12, CSE-15, CON-7, HAR-5: the budget-lifecycle fix changes two hash-pinned
    sources, so each registration that binds one has a successor. It changes identity and
    lineage only, binds the new source bytes, keeps the seed commitment and every pending
    gate, and stays unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    sources = (
        {"perception_cli"}
        if current_id.startswith("bnd-")
        else {
            "matched_source:src/aisle/harness/cli.py",
            "matched_source:src/aisle/harness/rollout.py",
            *TREATMENT_TABLE_KEYS,
        }
    )
    assert moved == sources | {"seed_commitment_predecessor"}
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(
    ("previous_id", "current_id"), sorted(RECORDER_DELIVERY_SUCCESSORS.items())
)
def test_recorder_delivery_successors_move_only_the_runner(previous_id, current_id):
    """CSE-15, CON-7, HAR-4: the recorder delivery fix changes one hash-pinned source,
    so each causal-study registration has a successor. It changes identity and
    lineage only, binds the new source bytes, keeps the seed commitment and every pending
    gate, and stays unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    sources = {"matched_source:src/aisle/harness/rollout.py", *TREATMENT_TABLE_KEYS}
    assert moved == sources | {"seed_commitment_predecessor"}
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(DEPTH_HOLE_SUCCESSORS.items()))
def test_depth_hole_successors_move_only_the_t1_treatment_table(previous_id, current_id):
    """CSE-15, CON-7, TC-9: the pose estimate that both arms share ignores pixels
    without a depth. The registrations bind it through the T1 treatment table. They
    change identity and lineage only, keep the seed commitment and every pending gate,
    and stay unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved == {"treatment_table", "seed_commitment_predecessor"}
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(TOKEN_COUNT_SUCCESSORS.items()))
def test_token_count_successors_move_only_the_campaign_runner(previous_id, current_id):
    """CSE-15, CON-7, HAR-5: the campaign runner counts a Claude message once. The
    registrations bind the runner. They change identity and lineage only, keep the seed
    commitment and every pending gate, and stay unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved == {
        "matched_source:tools/campaign.py",
        "session_runner",
        "seed_commitment_predecessor",
    }
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(
    ("previous_id", "current_id"),
    sorted([*GUARD_START_SUCCESSORS.items(), *FINGER_ALLOWANCE_SUCCESSORS.items()]),
)
def test_guard_successors_move_only_the_guard_and_what_carries_its_hash(previous_id, current_id):
    """BG-6, BG-7, CON-7, CSE-15, FLT-9, SFE-9, SEM-9, BND-12: the guard's start check
    and its finger allowance change the frozen set, so each registration that bound it
    has a successor. It changes identity and lineage only, keeps the seed commitment and
    every pending gate, and stays unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    expected = {**old, "campaign_id": current_id, "superseded": new["superseded"]}
    if "inherited_from" in old["seed_commitment"]:
        expected["seed_commitment"] = {**old["seed_commitment"], "inherited_from": lineage}
    if "seed_commitment_predecessor" in old["artifacts"]:
        expected["artifacts"] = {**old["artifacts"], "seed_commitment_predecessor": lineage}
    assert new == expected
    for key in ("seed_commitment", "pending_gates", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for kind in ("artifact_hashes", "gate_record_hashes")
        for name, value in current[kind].items()
        if previous[kind].get(name) != value
    }
    allowed = {
        "budget_guard",
        "matched_source:src/aisle/nodes/budget_guard.py",
        "registry",
        "seed_commitment_predecessor",
        "CON-7 frozen set",
        *TREATMENT_TABLE_KEYS,
    }
    assert moved and moved <= allowed, moved - allowed
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


def test_spec_450_approval_successor_corrects_three_gate_entries_only():
    """FLT-9, CON-14: the owner's acceptance of SPEC 450 changes the spec's status line,
    so FLT v10 succeeds v9. Beyond identity, lineage and the spec bytes it corrects three
    gate entries that still described bank v1: the coverage gate names the v2 commitment,
    the FLT-8 text records the existing leakage probe, and the FLT-4 text records that
    the bank is an unsealed calibration draft. The instrument note is inherited
    unchanged because seed-commitment inheritance forbids changing it. No gate changes
    status, the seed commitment is kept, and the registration stays unfrozen."""
    root = REPO_ROOT / "analysis/freeze"
    previous_id, current_id = "flt-bank-calibration-v9", "flt-bank-calibration-v10"
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous = json.loads((root / previous_id / "freeze-manifest.json").read_text())
    current = json.loads((root / current_id / "freeze-manifest.json").read_text())
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(previous_id + " (")
    old_gates = {gate["gate"]: gate for gate in old["integrity_checks"]}
    new_gates = {gate["gate"]: gate for gate in new["integrity_checks"]}
    assert [g["gate"] for g in new["integrity_checks"]] == [
        g["gate"] for g in old["integrity_checks"]
    ]
    changed = {name for name in new_gates if new_gates[name] != old_gates[name]}
    assert changed == {
        "FLT-1/2/3/11 bank coverage",
        "FLT-4 sealed location denial",
        "FLT-8 sham parity",
    }
    assert {name: gate["status"] for name, gate in new_gates.items()} == {
        name: gate["status"] for name, gate in old_gates.items()
    }
    assert new_gates["FLT-1/2/3/11 bank coverage"]["record"] == (
        "analysis/fault-bank/commitment-v2.json"
    )
    assert new_gates["FLT-8 sham parity"]["record"] is None
    denial = new_gates["FLT-4 sealed location denial"]
    assert "unsealed calibration draft" in denial["owner_role"]
    assert denial["status"] == "pending" and denial["record"] is None
    commitment = json.loads((REPO_ROOT / "analysis/fault-bank/commitment-v2.json").read_text())
    assert commitment["lifecycle_state"] == "calibration"
    # seed-commitment inheritance forbids changing instrument_set, so its note is inherited
    assert new["instrument_set"] == old["instrument_set"]
    assert "not a statement of current state" in new["superseded"]
    expected = {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "integrity_checks": new["integrity_checks"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    assert new == expected
    for key in ("seed_commitment", "pending_gates", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    assert moved == {"spec", "seed_commitment_predecessor"}
    assert check_manifest(REPO_ROOT, _latest(current_id), require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(TAKEOVER_HOLD_SUCCESSORS.items()))
def test_takeover_hold_successors_move_only_the_treatment_tables(previous_id, current_id):
    """CSE-15, CON-7, G1H-3: the motion node both arms share can hold still at the start.
    The registrations bind it through the treatment tables. They change identity and
    lineage only, keep the seed commitment and every pending gate, and stay unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    experts = "public_observation_source:analysis/monolithic-control/experts-t1-l2-v1.json"
    assert moved == {*TREATMENT_TABLE_KEYS, experts, "seed_commitment_predecessor"}
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(PICTURE_AGE_SUCCESSORS.items()))
def test_picture_age_successors_move_only_the_pose_node_and_its_table(previous_id, current_id):
    """CSE-15, CON-7, HWP-7: the L2 pose node can skip old pictures. The registrations
    bind it directly and through the L2 treatment table. They change identity and lineage
    only, keep the seed commitment and every pending gate, and stay unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    assert new == {
        **old,
        "campaign_id": current_id,
        "superseded": new["superseded"],
        "seed_commitment": {**old["seed_commitment"], "inherited_from": lineage},
        "artifacts": {**old["artifacts"], "seed_commitment_predecessor": lineage},
    }
    for key in ("seed_commitment", "pending_gates", "gate_record_hashes", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for name, value in current["artifact_hashes"].items()
        if previous["artifact_hashes"].get(name) != value
    }
    tables = "public_observation_source:analysis/monolithic-control/"
    assert moved == {
        "matched_source:src/aisle/nodes/l2_pose.py",
        f"{tables}experts-t1-l2-v1.json",
        f"{tables}treatment-table-t1-l2-v1.json",
        "seed_commitment_predecessor",
    }
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(GRIP_FRICTION_SUCCESSORS.items()))
def test_grip_friction_successors_move_only_the_scene_and_the_frozen_set(previous_id, current_id):
    """SCN-2, SCN-4, CON-7, CSE-15, FLT-9, SFE-9, BND-12: the robot's friction
    changes the frozen set, so each registration that bound it has a successor. It
    changes identity and lineage only, keeps the seed commitment and every pending
    gate, and stays unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    expected = {**old, "campaign_id": current_id, "superseded": new["superseded"]}
    if "inherited_from" in old["seed_commitment"]:
        expected["seed_commitment"] = {**old["seed_commitment"], "inherited_from": lineage}
    if "seed_commitment_predecessor" in old["artifacts"]:
        expected["artifacts"] = {**old["artifacts"], "seed_commitment_predecessor": lineage}
    assert new == expected
    for key in ("seed_commitment", "pending_gates", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for kind in ("artifact_hashes", "gate_record_hashes")
        for name, value in current[kind].items()
        if previous[kind].get(name) != value
    }
    scenes = "matched_source:src/aisle/scenes/"
    allowed = {
        *(f"{scenes}{name}" for name in ("pharmacy.py", "physics.toml", "store.py")),
        "seed_commitment_predecessor",
        "CON-7 frozen set",
    }
    assert moved and moved <= allowed, moved - allowed
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(("previous_id", "current_id"), sorted(DRIVER_HALT_SUCCESSORS.items()))
def test_driver_halt_successors_move_only_the_validator_and_the_registry(previous_id, current_id):
    """HLT-3, CAP-1, CSE-15, BND-12: the halt rule changes the validator and the G1 driver
    manifests, so each registration that bound them has a successor. It changes identity
    and lineage only, keeps the seed commitment and every pending gate, and stays
    unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    expected = {**old, "campaign_id": current_id, "superseded": new["superseded"]}
    if "inherited_from" in old["seed_commitment"]:
        expected["seed_commitment"] = {**old["seed_commitment"], "inherited_from": lineage}
    if "seed_commitment_predecessor" in old["artifacts"]:
        expected["artifacts"] = {**old["artifacts"], "seed_commitment_predecessor": lineage}
    assert new == expected
    for key in ("seed_commitment", "pending_gates", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for kind in ("artifact_hashes", "gate_record_hashes")
        for name, value in current[kind].items()
        if previous[kind].get(name) != value
    }
    allowed = {
        "matched_source:src/aisle/harness/validate.py",
        # the tables pin the validator's hash
        "treatment_table",
        "public_observation_source:analysis/monolithic-control/treatment-table-t1-l2-v1.json",
        "registry",
        "seed_commitment_predecessor",
    }
    assert moved and moved <= allowed, moved - allowed
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True


@pytest.mark.parametrize(
    ("previous_id", "current_id"),
    sorted(
        {
            **OPERATOR_RESET_SUCCESSORS,
            **OPERATOR_ARM_SUCCESSORS,
            **SO101_HALT_SUCCESSORS,
            **GATED_SO101_SUCCESSORS,
        }.items()
    ),
)
def test_operator_successors_move_only_validator_and_registry(previous_id, current_id):
    """HLT-4, HLT-7, CAP-1, CSE-15, BND-12: the operator reset, then the arming by the
    operator, and the halt of the SO-101 driver change the validator or the
    registry, so each registration that bound them has a successor. It changes identity
    and lineage only, keeps the seed commitment and every pending gate, and stays
    unfrozen."""
    lineage = f"analysis/freeze/{previous_id}/freeze-manifest.json"
    previous, current = _load_registration(previous_id), _load_registration(current_id)
    old, new = previous["declaration"], current["declaration"]
    assert new["superseded"].startswith(f"{previous_id} (")
    expected = {**old, "campaign_id": current_id, "superseded": new["superseded"]}
    if "inherited_from" in old["seed_commitment"]:
        expected["seed_commitment"] = {**old["seed_commitment"], "inherited_from": lineage}
    if "seed_commitment_predecessor" in old["artifacts"]:
        expected["artifacts"] = {**old["artifacts"], "seed_commitment_predecessor": lineage}
    assert new == expected
    for key in ("seed_commitment", "pending_gates", "analysis_script_hashes"):
        assert current[key] == previous[key], key
    assert current["status"] == "registered_pending_review"
    assert current["frozen"] is False and current["timestamp"] is None
    moved = {
        name
        for kind in ("artifact_hashes", "gate_record_hashes")
        for name, value in current[kind].items()
        if previous[kind].get(name) != value
    }
    allowed = {
        "matched_source:src/aisle/harness/validate.py",
        # the tables pin the validator's hash
        "treatment_table",
        "public_observation_source:analysis/monolithic-control/treatment-table-t1-l2-v1.json",
        "registry",
        "seed_commitment_predecessor",
    }
    assert moved and moved <= allowed, moved - allowed
    assert check_manifest(REPO_ROOT, previous, require_seed_sources=False)["ok"] is False
    latest = _latest(current_id)
    assert check_manifest(REPO_ROOT, latest, require_seed_sources=False)["ok"] is True
