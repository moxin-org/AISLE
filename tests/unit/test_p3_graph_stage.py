"""Offline graph preparation never grants collection or runtime admission."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from aisle.harness.p3_dora_host import source_hashes

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]


def config(tmp_path):
    path = tmp_path / "host.json"
    value = dict(
        version=2,
        session_id="stage-fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        socket="/private/tmp/p3-stage-fixture-s",
        timeout_s=30,
        startup_timeout_s=30,
        turn_epoch=7,
        source_hashes=source_hashes(),
        output=str(tmp_path / "host-result.json"),
    )
    raw = json.dumps(value).encode()
    path.write_bytes(raw)
    path.chmod(0o600)
    return path, hashlib.sha256(raw).hexdigest()


def test_staged_graph_validates_with_distinct_host_and_no_private_inputs(tmp_path):
    """VAL-1/2/5/6/8; TC-7: fixed T4 routes validate with a distinct public-only host."""
    from aisle.harness.p3_graph_stage import stage_graph

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    result = stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    assert result["ok"], result
    assert result["runtime_admitted"] is False
    assert result["guard_traversal_verified"] is False
    assert result["measured_sessions"] == result["provider_calls"] == 0
    graph = yaml.safe_load((out / "graph.yaml").read_text())
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert "task-state-machine" not in nodes
    task = nodes["p3-task-host"]
    assert task["path"] == str(ROOT / "src/aisle/harness/p3_dora_host.py")
    assert set(task["inputs"]) == {"reset_done", "human_msg", "plan_done", "violation", "turn"}
    assert set(task["outputs"]) == {
        "robot_msg",
        "target_request",
        "return_request",
        "episode_feedback",
        "turn_done",
    }
    assert task["env"]["AISLE_TASK_TIER"] == "T4"
    assert nodes["dora-genesis"]["inputs"]["joint_cmd"]["source"] == "budget-guard/joint_cmd_safe"
    assert (
        nodes["dora-genesis"]["inputs"]["gripper_cmd"]["source"] == "budget-guard/gripper_cmd_safe"
    )
    assert (
        nodes["verifier-oracle"]["inputs"]["episode_goal"]["source"]
        == "rollout-client/episode_goal"
    )
    assert (
        nodes["rollout-client"]["inputs"]["episode_feedback"]["source"]
        == "p3-task-host/episode_feedback"
    )
    plan = json.loads((out / "turn-plan.json").read_text())
    assert "p3-task-host" in plan["participants"]
    assert "task-state-machine" not in json.dumps(plan)
    for rel, sha in result["artifacts"].items():
        assert hashlib.sha256((out / rel).read_bytes()).hexdigest() == sha
    assert (out / "host-config.json").read_bytes() == path.read_bytes()
    assert (out / "host-config.json").stat().st_mode & 0o777 == 0o600
    assert "b" * 64 not in json.dumps(result)
    manifest = yaml.safe_load((ROOT / "registry/manifests/p3-task-host.yaml").read_text())
    assert manifest["origin"] == "agent-authored"
    assert manifest["trust_tier"] == "sandbox" and manifest["eval"] is None
    assert manifest["safety_class"] == "decision"
    sources = json.loads((out / "source-hashes.json").read_text())
    for rel in (
        "src/aisle/harness/p3_task_boundary.py",
        "src/aisle/turn_node.py",
        "registry/manifests/p3-task-host.yaml",
    ):
        assert sources[rel] == hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()


def test_composer_rejects_changed_qualified_graph(tmp_path):
    """CON-5; HAR-2: graph preparation refuses baseline drift instead of qualifying new bytes."""
    from aisle.harness.p3_graph_stage import compose

    path, digest = config(tmp_path)
    raw = (ROOT / "graphs/expert_t4_inc2.yaml").read_bytes() + b"\n# changed\n"
    with pytest.raises(ValueError, match="baseline"):
        compose(ROOT, raw, path, digest, tmp_path / "plan.json")


@pytest.mark.parametrize("change", ["hash", "source", "fields"])
def test_stage_refuses_invalid_host_binding_before_creating_artifacts(tmp_path, change):
    """TRT-5/9; HAR-2: staging retains exact host configuration and source identity."""
    from aisle.harness.p3_graph_stage import stage_graph

    path, digest = config(tmp_path)
    if change == "hash":
        digest = "0" * 64
    else:
        data = json.loads(path.read_text())
        if change == "source":
            data["source_hashes"] = {}
        else:
            data["authored_extra"] = True
        path.write_text(json.dumps(data))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        stage_graph(root=ROOT, output=tmp_path / "staged", config=path, config_sha256=digest)
    assert not (tmp_path / "staged").exists()


def test_stage_does_not_overwrite_an_existing_directory(tmp_path):
    """HAR-4; TRT-9: existing evidence is never overwritten by a repeated stage command."""
    from aisle.harness.p3_graph_stage import stage_graph

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    out.mkdir()
    (out / "sentinel").write_text("preserve")
    with pytest.raises(FileExistsError):
        stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    assert list(out.iterdir()) == [out / "sentinel"]


def test_staged_receipt_rechecks_source_and_artifact_identity(tmp_path):
    """HAR-2, HAR-4, CON-5: a retained digest binds a fresh prelaunch verification."""
    from aisle.harness.p3_graph_stage import stage_graph, verify_stage

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    result = stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    checked = verify_stage(root=ROOT, output=out, report_sha256=result["report_sha256"])
    assert checked["ok"] and not checked["runtime_admitted"]
    assert checked["candidate_sha256"] == "a" * 64
    assert out.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    "artifact",
    [
        "graph.yaml",
        "host-config.json",
        "turn-plan.json",
        "source-hashes.json",
        "validation.json",
        "baseline.yaml",
        "report.json",
    ],
)
def test_reverification_refuses_modified_retained_artifacts(tmp_path, artifact):
    """HAR-2, HAR-4: no retained graph, config, plan or receipt can be silently replaced."""
    from aisle.harness.p3_graph_stage import stage_graph, verify_stage

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    report = stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    (out / artifact).write_bytes((out / artifact).read_bytes() + b"\n")
    with pytest.raises(ValueError, match="differs"):
        verify_stage(root=ROOT, output=out, report_sha256=report["report_sha256"])


@pytest.mark.parametrize(
    "drifted",
    [
        "src/aisle/harness/validate.py",
        "registry/manifests/p3-task-host.yaml",
        "env/limits.toml",
    ],
)
def test_reverification_refuses_trusted_source_drift(tmp_path, monkeypatch, drifted):
    """HAR-2, CON-5: helper code, host manifest and limits cannot change behind a stage."""
    from aisle.harness import p3_graph_stage as stage

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    report = stage.stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    original = Path.read_bytes
    helper = ROOT / drifted

    def changed(self):
        raw = original(self)
        return raw + b"\n# drift" if self == helper else raw

    monkeypatch.setattr(Path, "read_bytes", changed)
    with pytest.raises(ValueError, match="trusted source inventory differs"):
        stage.verify_stage(root=ROOT, output=out, report_sha256=report["report_sha256"])


def test_reverification_recomputes_the_graph_under_a_forged_receipt(tmp_path):
    """HAR-2, VAL-5: a self-consistent forged stage still fails recomposition from source."""
    from aisle.harness.p3_graph_stage import stage_graph, verify_stage

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    graph = yaml.safe_load((out / "graph.yaml").read_text())
    host = next(node for node in graph["nodes"] if node["id"] == "p3-task-host")
    host["inputs"]["episode_result"] = "verifier-oracle/episode_result"
    forged = yaml.safe_dump(graph, sort_keys=False).encode()
    (out / "graph.yaml").write_bytes(forged)
    report = json.loads((out / "report.json").read_text())
    report["artifacts"]["graph.yaml"] = hashlib.sha256(forged).hexdigest()
    raw = json.dumps(report).encode()
    (out / "report.json").write_bytes(raw)
    with pytest.raises(ValueError, match="composed graph differs"):
        verify_stage(root=ROOT, output=out, report_sha256=hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize(
    "unsafe", ["directory_mode", "config_mode", "report_mode", "symlink", "extra"]
)
def test_reverification_refuses_exposed_or_aliased_private_artifacts(tmp_path, unsafe):
    """TRT-5, TRT-9: private staged material stays canonical and owner-only."""
    from aisle.harness.p3_graph_stage import stage_graph, verify_stage

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    report = stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    if unsafe == "directory_mode":
        out.chmod(0o755)
    elif unsafe == "config_mode":
        (out / "host-config.json").chmod(0o644)
    elif unsafe == "report_mode":
        (out / "report.json").chmod(0o644)
    elif unsafe == "symlink":
        raw = (out / "graph.yaml").read_bytes()
        external = tmp_path / "external.yaml"
        external.write_bytes(raw)
        (out / "graph.yaml").unlink()
        (out / "graph.yaml").symlink_to(external)
    else:
        (out / "undeclared").write_text("unexpected")
    with pytest.raises(ValueError):
        verify_stage(root=ROOT, output=out, report_sha256=report["report_sha256"])


@pytest.mark.parametrize(
    "mutation,code",
    [
        ("joint", "MOTION_UNGATED"),
        ("gripper", "MOTION_UNGATED"),
        ("goal", "DIALOGUE_GOAL_LEAK"),
        ("source", "PATH_MANIFEST_MISMATCH"),
    ],
)
def test_composed_graph_still_refuses_invalid_topology(tmp_path, mutation, code):
    """VAL-2, VAL-5: the staged graph preserves ordinary guard/source/private-goal checks."""
    from aisle.harness.p3_graph_stage import stage_graph
    from aisle.harness.validate import validate

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    graph = yaml.safe_load((out / "graph.yaml").read_text())
    nodes = {n["id"]: n for n in graph["nodes"]}
    if mutation in ("joint", "gripper"):
        nodes["dora-genesis"]["inputs"][mutation + "_cmd"]["source"] = (
            "ik-trajectory/" + mutation + "_cmd"
        )
    elif mutation == "goal":
        nodes["p3-task-host"]["inputs"]["episode_goal"] = "rollout-client/episode_goal"
    else:
        nodes["p3-task-host"]["path"] = str(ROOT / "src/aisle/nodes/task_state_machine.py")
    raw = yaml.safe_dump(graph).encode()
    report = validate(out / "graph.yaml", ROOT, "franka", False, raw)
    assert not report["ok"]
    assert code in {e["code"] for e in report["errors"]}


def test_cli_stage_and_verify_emit_single_json_and_fail_closed(tmp_path):
    """CON-8, HAR-2: staging/verification CLI exits agree with machine-readable reports."""
    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    command = [sys.executable, "-m", "aisle.harness.p3_graph_stage"]
    staged = subprocess.run(
        command + ["--config", str(path), "--config-sha256", digest, "--out", str(out)],
        capture_output=True,
        text=True,
    )
    assert staged.returncode == 0, staged.stderr
    report = json.loads(staged.stdout)
    verification = command + ["--verify", str(out), "--report-sha256", report["report_sha256"]]
    checked = subprocess.run(verification, capture_output=True, text=True)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert json.loads(checked.stdout)["ok"]
    (out / "graph.yaml").write_text("nodes: []")
    refused = subprocess.run(verification, capture_output=True, text=True)
    assert refused.returncode == 1
    assert not json.loads(refused.stdout)["ok"]


def test_staging_rejects_symlink_output_parent(tmp_path):
    """TRT-9: graph evidence cannot be redirected through an aliased output root."""
    from aisle.harness.p3_graph_stage import stage_graph

    path, digest = config(tmp_path)
    alias = tmp_path / "alias"
    real = tmp_path / "real"
    real.mkdir()
    alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="canonical"):
        stage_graph(root=ROOT, output=alias / "staged", config=path, config_sha256=digest)
    assert not (real / "staged").exists()


def _session(tmp_path, name, source):
    """A second session binding: only identity, token, socket and receipt differ."""
    directory = tmp_path / name
    directory.mkdir()
    path, _ = config(directory)
    data = json.loads(path.read_text())
    data.update(
        session_id=name,
        source_sha256=source * 64,
        token=("c" if source == "a" else "d") * 64,
        socket="/private/tmp/p3-stage-" + name,
    )
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    return path, hashlib.sha256(raw).hexdigest()


def test_history_and_trace_sessions_stage_the_same_public_graph(tmp_path):
    """VAL-5, CON-5: staging is arm-blind; session identity changes no graph, plan or source."""
    from aisle.harness.p3_graph_stage import stage_graph

    staged = {}
    for name, source in (("history", "a"), ("trace", "e")):
        path, digest = _session(tmp_path, name, source)
        out = tmp_path / name / "staged"
        report = stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
        text = (out / "graph.yaml").read_text()
        assert "history" not in text.replace(str(out), "") and "trace" not in text.replace(
            str(out), ""
        )
        staged[name] = (
            text.replace(str(out), "<stage>").replace(digest, "<config>"),
            (out / "turn-plan.json").read_bytes(),
            (out / "source-hashes.json").read_bytes(),
            report["baseline_sha256"],
        )
    assert staged["history"] == staged["trace"]


def test_staged_host_reads_no_private_verdict_goal_or_scorer_output(tmp_path):
    """VAL-5, TRT-5: private verdicts and final goals never reach the participant host."""
    from aisle.harness.p3_graph_stage import stage_graph

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    graph = yaml.safe_load((out / "graph.yaml").read_text())
    host = next(node for node in graph["nodes"] if node["id"] == "p3-task-host")
    sources = {
        edge["source"] if isinstance(edge, dict) else edge for edge in host["inputs"].values()
    }
    producers = {source.split("/")[0] for source in sources}
    assert not producers & {"verifier-oracle", "rollout-client", "dora-genesis"}
    assert not {source.split("/")[1] for source in sources} & {
        "episode_goal",
        "episode_result",
        "episode_meta",
        "oracle_state",
    }
    for artifact in out.iterdir():
        assert ("b" * 64 in artifact.read_text()) == (artifact.name == "host-config.json")
    assert {p.name for p in out.iterdir()} == {
        "baseline.yaml",
        "graph.yaml",
        "host-config.json",
        "report.json",
        "source-hashes.json",
        "turn-plan.json",
        "validation.json",
    }
    inventory = json.loads((out / "source-hashes.json").read_text())
    assert all(len(value) == 64 and int(value, 16) >= 0 for value in inventory.values())


@pytest.mark.parametrize(
    "mutation,code",
    [
        ("result", "SCHEMA_MISMATCH"),
        ("oracle", "ORACLE_LEAK"),
        ("undeclared", "MANIFEST_MISSING"),
        ("producer", "INPUT_NO_PRODUCER"),
        ("duplicate", "NODE_ID_DUPLICATE"),
    ],
)
def test_composed_graph_refuses_private_or_undeclared_wiring(tmp_path, mutation, code):
    """VAL-1, VAL-2, VAL-5: undeclared dependencies and private edges fail before launch."""
    from aisle.harness.p3_graph_stage import stage_graph
    from aisle.harness.validate import validate

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    graph = yaml.safe_load((out / "graph.yaml").read_text())
    nodes = {n["id"]: n for n in graph["nodes"]}
    host = nodes["p3-task-host"]
    if mutation == "result":
        host["inputs"]["episode_result"] = "verifier-oracle/episode_result"
    elif mutation == "oracle":
        host["inputs"]["oracle_state"] = "dora-genesis/oracle_state"
    elif mutation == "undeclared":
        graph["nodes"].append(dict(id="p3-undeclared-helper", path=host["path"], inputs={}))
    elif mutation == "producer":
        host["inputs"]["human_msg"] = "p3-undeclared-helper/human_msg"
    else:
        graph["nodes"].append(dict(host))
    raw = yaml.safe_dump(graph).encode()
    report = validate(out / "graph.yaml", ROOT, "franka", False, raw)
    assert not report["ok"]
    assert code in {e["code"] for e in report["errors"]}


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--unknown-flag"],
        ["--config"],
        ["--config", "{config}", "--config-sha256", "{digest}"],
        ["--config", "{config}", "--out", "{out}"],
        ["--config", "{config}", "--config-sha256", "0" * 64, "--out", "{out}"],
        ["--config", "{missing}", "--config-sha256", "{digest}", "--out", "{out}"],
        ["--config", "{config}", "--config-sha256", "{digest}", "--out", "{out}"]
        + ["--report-sha256", "0" * 64],
        ["--verify", "{out}"],
        ["--verify", "{out}", "--report-sha256", "not-a-digest"],
        ["--verify", "{out}", "--report-sha256", "0" * 64],
        ["--verify", "{out}", "--report-sha256", "0" * 64, "--out", "{out}"],
    ],
)
def test_cli_refuses_incomplete_mixed_or_unbound_requests(tmp_path, capsys, arguments):
    """CON-8, HAR-2: every refusal is one JSON object, exit 1, and stages nothing."""
    from aisle.harness.p3_graph_stage import main

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    values = dict(config=path, digest=digest, out=out, missing=tmp_path / "absent.json")
    assert main([argument.format(**values) for argument in arguments]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False and report["error"]
    assert report["runtime_admitted"] is False
    assert report["provider_calls"] == report["measured_sessions"] == 0
    assert not out.exists()


@pytest.mark.parametrize("fault", ["exposed_config", "socket_inside", "receipt_inside"])
def test_stage_refuses_exposed_config_or_host_paths_inside_the_stage(tmp_path, fault):
    """TRT-5, TRT-9: the token-bearing config is owner-only; host files stay outside."""
    from aisle.harness.p3_graph_stage import stage_graph

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    if fault == "exposed_config":
        path.chmod(0o644)
    else:
        data = json.loads(path.read_text())
        data["socket" if fault == "socket_inside" else "output"] = str(out / "host-file")
        path.write_text(json.dumps(data))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="private|outside the stage"):
        stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    assert not out.exists()


@pytest.mark.parametrize("fault", ["invalid_graph", "write_failure"])
def test_failed_stage_retains_no_token_bearing_directory(tmp_path, monkeypatch, fault):
    """TRT-9, HAR-4: an unvalidated or partially written stage leaves nothing behind."""
    from aisle.harness import p3_graph_stage as stage

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    if fault == "invalid_graph":
        refusal = dict(ok=False, errors=[dict(code="GRAPH_INVALID")], warnings=[])
        monkeypatch.setattr(stage, "validate", lambda *args: refusal)
        result = stage.stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
        assert result["ok"] is False and "report_sha256" not in result
    else:
        original = stage._write

        def failing(target, raw):
            if target.name == "report.json":
                raise OSError("disk full")
            original(target, raw)

        monkeypatch.setattr(stage, "_write", failing)
        with pytest.raises(OSError, match="disk full"):
            stage.stage_graph(root=ROOT, output=out, config=path, config_sha256=digest)
    assert not out.exists()


def test_cli_stdout_never_contains_the_private_token(tmp_path, capsys):
    """TRT-5, CON-8: the stage and verify reports expose digests and paths only."""
    from aisle.harness.p3_graph_stage import main

    path, digest = config(tmp_path)
    out = tmp_path / "staged"
    assert main(["--config", str(path), "--config-sha256", digest, "--out", str(out)]) == 0
    staged = capsys.readouterr().out
    assert main(["--verify", str(out), "--report-sha256", json.loads(staged)["report_sha256"]]) == 0
    assert "b" * 64 not in staged + capsys.readouterr().out
