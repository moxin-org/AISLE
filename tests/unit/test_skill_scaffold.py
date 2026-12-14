"""Skill scaffolding (ADR-75 stage 3, issue #682): an agent states a node's
ports and gets a skill directory that the existing registration path
accepts — a manifest, a node module and a shipped eval config.

Evidence kind: unit. No dora runtime and no simulator."""

from __future__ import annotations

import importlib.util
import json
import shutil

import numpy as np
import pyarrow as pa
import pytest
import yaml
from cli_helpers import REPO_ROOT, run_tool

from aisle.harness.registry import load_capability_schema, manifest_schema_errors
from aisle.harness.skill import register_skill
from aisle.harness.skill_scaffold import ScaffoldError, build_manifest, scaffold, write_scaffold

pytestmark = pytest.mark.unit

SPEC = {
    "skill_id": "shelf-gap-finder",
    "provides": ["stock_detection"],
    "requires": [],
    "inputs": ["poses:posearray7d_f32:30", "episode_goal:json_utf8:1"],
    "outputs": ["stock_report:json_utf8:best_effort"],
    "safety_class": "perception",
    "arms": ["franka"],
    "gripper": "any",
    "eval_graph": "graphs/eval_shelf_gap_finder.yaml",
    "tier": "T1",
    "seeds": "0..3",
}


def _root(tmp_path):
    """A repo-shaped root with the real schema files and registry."""
    root = tmp_path / "root"
    shutil.copytree(REPO_ROOT / "registry", root / "registry")
    (root / "graphs").mkdir()
    return root


def test_the_generated_manifest_passes_the_capability_schema():
    """CAP-1 / CAP-3: the manifest built from a port list is a valid
    capability manifest, agent-authored, with a null evalcard."""
    manifest = build_manifest(REPO_ROOT, **_manifest_args(SPEC))
    assert manifest_schema_errors(load_capability_schema(REPO_ROOT), manifest) == []
    assert manifest["origin"] == "agent-authored" and manifest["eval"] is None
    assert manifest["inputs"]["poses"] == {"schema": "posearray7d_f32", "rate_hz": 30}
    assert manifest["outputs"]["stock_report"] == {
        "schema": "json_utf8",
        "latency_class": "best_effort",
    }
    assert manifest["source"] == "skills/shelf-gap-finder/shelf_gap_finder.py"


def _manifest_args(spec):
    return {k: v for k, v in spec.items() if k not in ("eval_graph", "tier", "seeds")}


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"inputs": ["poses:no_such_schema:30"]}, "CAP-2"),
        ({"outputs": ["stock_report:json_utf8:instant"]}, "latency"),
        ({"inputs": ["poses"]}, "name:schema"),
        ({"inputs": ["poses:posearray7d_f32:fast"]}, "rate"),
        ({"skill_id": "Shelf_Gap"}, "CAP-3"),
        ({"skill_id": "budget-guard"}, "CAP-5"),
        ({"skill_id": "ik-transfer-v2"}, "already"),
        ({"outputs": ["joint_cmd:jointvec_f32:soft_rt"]}, "motion"),
        ({"outputs": ["joint_cmd_safe:jointvec_f32:soft_rt"]}, "motion"),
        ({"provides": []}, "CAP-3"),
        ({"skill_id": "abc\n"}, "CAP-3"),
        ({"skill_id": "../x"}, "CAP-3"),
        ({"skill_id": "json"}, "module"),
        ({"inputs": ["poses:posearray7d_f32:nan"]}, "finite"),
        ({"inputs": ["a:json_utf8:1", "a:labels_utf8:1"]}, "repeat"),
    ],
    ids=[
        "unknown_schema",
        "bad_latency",
        "bad_port",
        "bad_rate",
        "bad_id",
        "curated_id",
        "taken_id",
        "motion_output_not_declared_motion",
        "guarded_output_not_declared_motion",
        "provides_nothing",
        "id_with_newline",
        "id_with_path",
        "id_shadows_a_module",
        "rate_not_finite",
        "repeated_port",
    ],
)
def test_a_bad_request_is_refused_with_the_reason(change, match):
    """CAP-2 / CAP-3 / CAP-5 / ADR-5: an unknown schema name, a malformed or
    repeated port, an invalid, taken or module-shadowing id, a curated-core
    id, and an actuation output on a node not declared `motion` are each
    refused before anything is written."""
    with pytest.raises(ScaffoldError, match=match):
        build_manifest(REPO_ROOT, **{**_manifest_args(SPEC), **change})


@pytest.mark.parametrize("seeds", ["5..3", "a..b"], ids=["empty", "malformed"])
def test_seeds_that_name_no_episode_are_refused(tmp_path, seeds):
    """CAP-6: an eval with no episode cannot certify anything, so it is
    refused here and not after the registry was staged."""
    with pytest.raises(ScaffoldError, match="seeds"):
        scaffold(_root(tmp_path), **{**SPEC, "seeds": seeds})


def _scaffolded_root(tmp_path, **changes):
    root = _root(tmp_path)
    spec = {**SPEC, **changes}
    written = write_scaffold(root, scaffold(root, **spec))
    graph = {"nodes": [{"id": spec["skill_id"], "path": "x.py"}]}
    (root / spec["eval_graph"]).write_text(yaml.safe_dump(graph))
    return root, written


@pytest.mark.parametrize("sandbox", [False, True], ids=["evaluated", "sandbox"])
def test_the_scaffold_registers_through_the_existing_path(tmp_path, sandbox):
    """CAP-5 / CAP-6 / ADR-40: the written directory goes through the
    unchanged `register_skill` (validate, stage, registry lint, eval,
    evalcard) with a stubbed rollout, both evaluated and as a sandbox
    entry."""
    root, written = _scaffolded_root(tmp_path)
    assert sorted(p.relative_to(root).as_posix() for p in written) == [
        "skills/shelf-gap-finder/eval.yaml",
        "skills/shelf-gap-finder/shelf_gap_finder.py",
        "skills/shelf-gap-finder/skill.yaml",
    ]
    calls = []

    def rollout(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "pass1": 1.0}

    report = register_skill(
        root / "skills/shelf-gap-finder", root, rollout, now="2026-12-14", sandbox=sandbox
    )
    assert report["ok"] is True, report
    installed = yaml.safe_load((root / "registry/manifests/shelf-gap-finder.yaml").read_text())
    assert installed["origin"] == "agent-authored"
    if sandbox:
        assert calls == [] and installed["trust_tier"] == "sandbox" and installed["eval"] is None
    else:
        assert calls[0]["episodes"] == 4 and calls[0]["seeds"] == [0, 1, 2, 3]
        assert installed["eval"]["pass_rate"] == 1.0


def test_a_motion_scaffold_registers_with_an_evalcard(tmp_path):
    """ADR-5 / CAP-6: a node declared `motion` that emits a command passes
    registry lint at registration and ends with a measured evalcard."""
    root, _ = _scaffolded_root(
        tmp_path,
        skill_id="slow-reach",
        provides=["trajectory_generation"],
        inputs=["joint_state:jointvec_f32:100"],
        outputs=["joint_cmd:jointvec_f32:soft_rt"],
        safety_class="motion",
        eval_graph="graphs/eval_slow_reach.yaml",
    )
    report = register_skill(
        root / "skills/slow-reach", root, lambda **_: {"ok": True, "pass1": 0.75}, now="2026-12-14"
    )
    assert report["ok"] is True, report


def test_an_existing_skill_directory_is_never_overwritten(tmp_path):
    """CON-8: a second scaffold of the same id refuses and leaves the first
    one byte-identical."""
    root = _root(tmp_path)
    write_scaffold(root, scaffold(root, **SPEC))
    node = root / "skills/shelf-gap-finder/shelf_gap_finder.py"
    node.write_text("# edited by the agent\n")
    with pytest.raises(ScaffoldError, match="exists"):
        write_scaffold(root, scaffold(root, **SPEC))
    assert node.read_text() == "# edited by the agent\n"


def _load_node(tmp_path):
    root = _root(tmp_path)
    write_scaffold(root, scaffold(root, **SPEC))
    path = root / "skills/shelf-gap-finder/shelf_gap_finder.py"
    spec = importlib.util.spec_from_file_location("shelf_gap_finder", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_generated_node_decodes_and_encodes_its_declared_ports(tmp_path):
    """CON-4 / CAP-2: the node module imports without dora, lists exactly
    the declared ports, decodes each input by its schema's Arrow type and
    refuses to send a port it did not declare."""
    module = _load_node(tmp_path)
    assert module.INPUTS == {"poses": "posearray7d_f32", "episode_goal": "json_utf8"}
    assert module.OUTPUTS == {"stock_report": "json_utf8"}
    poses = module.decode("poses", pa.array(np.arange(7, dtype=np.float32)))
    assert poses.dtype == np.float32 and poses.shape == (7,)
    assert module.decode("episode_goal", pa.array(['{"a": 1}'])) == {"a": 1}
    encoded = module.encode("stock_report", {"empty_slots": []})
    assert json.loads(encoded[0].as_py()) == {"empty_slots": []}
    with pytest.raises(KeyError):
        module.encode("joint_cmd", [0.0])


def test_every_vocabulary_schema_round_trips_through_the_generated_node(tmp_path):
    """CON-4 / CAP-2: with one port per schema in the closed vocabulary, the
    generated module is valid Python and each value survives encode then
    decode in its Arrow type, numpy values inside a JSON report included.
    A port name with quotes stays data, never code."""
    import tomllib

    vocabulary = tomllib.loads((REPO_ROOT / "registry/schema/schemas.toml").read_text())
    root = _root(tmp_path)
    names = sorted(vocabulary)
    spec = {
        **SPEC,
        "inputs": [f"in_{n}:{n}:1" for n in names] + ['it\'s "odd":json_utf8:1'],
        "outputs": [f"in_{n}:{n}:best_effort" for n in names],
    }
    write_scaffold(root, scaffold(root, **spec))
    path = root / "skills/shelf-gap-finder/shelf_gap_finder.py"
    module_spec = importlib.util.spec_from_file_location("round_trip_node", path)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    assert 'it\'s "odd"' in module.INPUTS
    for name in names:
        port, kind = f"in_{name}", vocabulary[name]["arrow"]
        if name == "json_utf8":
            sent = {"n": np.float32(1.5), "v": np.arange(2)}
            assert module.decode(port, module.encode(port, sent)) == {"n": 1.5, "v": [0, 1]}
            assert module.decode(port, pa.array([], type=pa.string())) is None
        elif kind == "Utf8":
            assert module.decode(port, module.encode(port, ["a", "b"])) == ["a", "b"]
            assert module.decode(port, module.encode(port, "ab")) == ["ab"]
        else:
            back = module.decode(port, module.encode(port, [1, 2, 3]))
            assert back.dtype == np.dtype(module.DTYPES[kind]) and back.tolist() == [1, 2, 3]
            assert module.decode(port, module.encode(port, [])).shape == (0,)


def test_the_generated_node_does_nothing_until_the_agent_writes_step(tmp_path):
    """CON-12: the node's logic is one pure function; as generated it emits
    nothing, so an unedited scaffold cannot move or report anything."""
    module = _load_node(tmp_path)
    state: dict = {}
    assert module.step("poses", np.zeros(7, dtype=np.float32), state) == {}


def test_the_cli_writes_the_skill_and_reports_json(tmp_path):
    """CON-8: `tools/new_skill.py` prints one JSON report and exits 0 on
    success; a refusal exits non-zero with the reason and writes nothing."""
    root = _root(tmp_path)
    args = [
        "--root",
        str(root),
        "--id",
        "shelf-gap-finder",
        "--provides",
        "stock_detection",
        "--input",
        "poses:posearray7d_f32:30",
        "--output",
        "stock_report:json_utf8:best_effort",
        "--safety-class",
        "perception",
        "--eval-graph",
        "graphs/eval_shelf_gap_finder.yaml",
        "--tier",
        "T1",
        "--seeds",
        "0..3",
    ]
    proc = run_tool("new_skill.py", *args)
    report = json.loads(proc.stdout)
    assert proc.returncode == 0 and report["ok"] is True, report
    assert (root / "skills/shelf-gap-finder/skill.yaml").is_file()
    again = run_tool("new_skill.py", *args)
    refused = json.loads(again.stdout)
    assert again.returncode != 0 and refused["ok"] is False and "exists" in refused["error"]
    bad = run_tool(
        "new_skill.py", *[a if a != "shelf-gap-finder" else "budget-guard" for a in args]
    )
    assert bad.returncode != 0 and json.loads(bad.stdout)["ok"] is False
    assert not (root / "skills/budget-guard").exists(), "a refusal writes nothing"
    missing = run_tool(
        "new_skill.py", *["/nonexistent-root" if a == str(root) else a for a in args]
    )
    assert missing.returncode != 0 and json.loads(missing.stdout)["ok"] is False
