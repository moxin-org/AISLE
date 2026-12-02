"""Offline P3 graph preparation; no launch or collection admission."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import sys
import traceback
from pathlib import Path

import yaml

from aisle.harness.p3_dora_host import load_config
from aisle.harness.p3_dora_transport import OUTPUTS
from aisle.harness.p3_task_boundary import _require
from aisle.harness.registry import load_manifests
from aisle.harness.validate import compile_turn_plan, validate

BASELINE = "graphs/expert_t4_inc2.yaml"
BASELINE_SHA256 = "d2e002cd6bb70f0df3bc1264c767a8ab1423ab1f6401088737099dd559a0d4a7"
HOST = "p3-task-host"
ARTIFACTS = frozenset(
    {
        "baseline.yaml",
        "host-config.json",
        "graph.yaml",
        "turn-plan.json",
        "validation.json",
        "source-hashes.json",
    }
)


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _json(value):
    return json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"


def compose(root, baseline, config, config_sha256, plan):
    """Transform only the pinned baseline; the ordinary validator still decides topology."""
    root = Path(root).resolve()
    _require(_digest(baseline) == BASELINE_SHA256, "qualified baseline graph differs")
    graph = yaml.safe_load(baseline)
    for node in graph["nodes"]:
        node["path"] = str((root / "graphs" / node["path"]).resolve())
        if node["id"] == "task-state-machine":
            node["id"] = HOST
            node["path"] = str(root / "src/aisle/harness/p3_dora_host.py")
            node["args"] = shlex.join(["--config", str(config), "--config-sha256", config_sha256])
            node["env"] = dict(
                PYTHONPATH=str(root / "src"),
                AISLE_LOCKSTEP="1",
                AISLE_TURN_NODE=HOST,
                AISLE_TURN_OUTPUTS=",".join(sorted(OUTPUTS)),
                AISLE_TASK_TIER="T4",
            )
            node["inputs"].pop("tick")
            node["inputs"].pop("episode_result")
            node["inputs"]["reset_done"] = dict(source="reset/reset_done", queue_size=100)
            node["outputs"] = sorted(OUTPUTS)
        if node["id"] == "turn-barrier":
            node["env"]["AISLE_TURN_PLAN"] = str(plan)
        for name, edge in node.get("inputs", {}).items():
            source = edge["source"] if isinstance(edge, dict) else edge
            if source.startswith("task-state-machine/"):
                renamed = HOST + source.removeprefix("task-state-machine")
                if isinstance(edge, dict):
                    edge["source"] = renamed
                else:
                    node["inputs"][name] = renamed
    return graph


def _canonical(path):
    path = Path(path).absolute()
    _require(path.resolve() == path, "stage paths must be canonical")
    return path


def _read(path):
    path = _canonical(path)
    _require(path.is_file(), "stage input must be a regular file")
    return path.read_bytes()


def _write(path, raw):
    # Create private files with their final mode, rather than chmod after exposure.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(raw)


def _private(path, mode, message):
    """Owner-only and owned by this controller; lstat so a link never qualifies."""
    status = path.lstat()
    _require(stat.S_IMODE(status.st_mode) == mode and status.st_uid == os.geteuid(), message)


def _persist(output, artifacts, result):
    """Write the whole stage or leave nothing; a partial stage would retain the token."""
    output.mkdir(mode=0o700, exist_ok=False)
    try:
        for name, raw in artifacts.items():
            _write(output / name, raw)
        report_raw = _json(result).encode()
        _write(output / "report.json", report_raw)
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        raise
    return _digest(report_raw)


def _sources(root, graph, binding):
    """Conservative trusted repository inventory, never a participant-visible bundle.

    All package Python is included so helper imports cannot drift behind direct
    node hashes. Installed distributions, native libraries and runtime assets
    still need the separate runtime/environment admission gate.
    """
    paths = {Path(node["path"]) for node in graph["nodes"]}
    paths.update(root / "src/aisle/harness" / rel for rel in binding["source_hashes"])
    paths = {p.resolve() for p in paths}
    paths.update((root / "src/aisle").rglob("*.py"))
    for directory in ("registry/manifests", "registry/schema", "env"):
        paths.update(p for p in (root / directory).rglob("*") if p.is_file())
    paths.update(
        root / name
        for name in (
            BASELINE,
            "pyproject.toml",
            "uv.lock",
            "dora-runtime.json",
            "tools/env_hash.py",
        )
    )
    _require(all(p.is_relative_to(root) for p in paths), "source outside repository")
    return {str(p.relative_to(root)): _digest(_read(p)) for p in sorted(paths)}


def _turn_plan(root, graph):
    manifests, errors = load_manifests(root)
    _require(not errors, "registry could not be loaded")
    return compile_turn_plan(graph["nodes"], {m["id"]: m for _, m in manifests})


def stage_graph(*, root, output, config, config_sha256):
    """Capture and validate the fixed graph; retain a digest for later rechecking."""
    root, output, config = (_canonical(p) for p in (root, output, config))
    _require(root == Path(__file__).resolve().parents[3], "graph root differs from loaded source")
    _private(config, 0o600, "host config is not private")
    binding = load_config(config, config_sha256)
    _require(
        not any(Path(binding[name]).is_relative_to(output) for name in ("socket", "output")),
        "host socket and receipt must stay outside the stage",
    )
    raw_config = _read(config)
    _require(_digest(raw_config) == config_sha256, "host config changed during staging")
    baseline = _read(root / BASELINE)
    graph = compose(
        root, baseline, output / "host-config.json", config_sha256, output / "turn-plan.json"
    )
    sources = _sources(root, graph, binding)
    plan = _turn_plan(root, graph)
    graph_raw = yaml.safe_dump(graph, sort_keys=False).encode()
    validation = validate(output / "graph.yaml", root, "franka", False, graph_raw)
    _require(_sources(root, graph, binding) == sources, "source changed during staging")
    artifacts = {
        "baseline.yaml": baseline,
        "host-config.json": raw_config,
        "graph.yaml": graph_raw,
        "turn-plan.json": _json(plan).encode(),
        "validation.json": _json(validation).encode(),
        "source-hashes.json": _json(sources).encode(),
    }
    result = _report(validation, baseline, binding, config_sha256, output, artifacts)
    if not result["ok"]:
        return result
    return {**result, "report_sha256": _persist(output, artifacts, result)}


def _report(validation, baseline, binding, config_sha256, output, artifacts):
    return dict(
        version=1,
        ok=validation["ok"],
        errors=validation["errors"],
        baseline_sha256=_digest(baseline),
        config_sha256=config_sha256,
        candidate_sha256=binding["source_sha256"],
        graph=str(output / "graph.yaml"),
        artifacts={name: _digest(raw) for name, raw in artifacts.items()},
        runtime_admitted=False,
        guard_traversal_verified=False,
        measured_sessions=0,
        provider_calls=0,
        limitations=[
            "Offline graph validation only; runtime/environment admission remains required",
            "Trusted repository inventory is private, not a worker dependency grant",
            "No worker, graph, simulator or provider launched",
            "Private chain shutdown and execution capture remain required",
        ],
    )


def _retained(output, report_sha256):
    """Read the stage exactly as retained: private, complete and digest-bound."""
    _require(
        type(report_sha256) is str and re.fullmatch("[0-9a-f]{64}", report_sha256),
        "invalid retained report digest",
    )
    _private(output, 0o700, "stage directory is not private")
    _private(output / "report.json", 0o600, "stage report is not private")
    report_raw = _read(output / "report.json")
    _require(_digest(report_raw) == report_sha256, "stage report differs")
    report = json.loads(report_raw)
    _require(
        report.get("version") == 1 and report.get("ok") is True,
        "stage report did not pass validation",
    )
    _require(set(report.get("artifacts", {})) == ARTIFACTS, "stage artifact inventory differs")
    _require(
        {p.name for p in output.iterdir()} == ARTIFACTS | {"report.json"},
        "stage directory inventory differs",
    )
    artifacts = {}
    for name in sorted(ARTIFACTS):
        _private(output / name, 0o600, "stage artifact is not private")
        raw = _read(output / name)
        _require(_digest(raw) == report["artifacts"][name], "stage artifact differs: " + name)
        artifacts[name] = raw
    return report, artifacts


def verify_stage(*, root, output, report_sha256):
    """Recheck against a controller-retained digest before any later launch.

    Passing this check does not perform runtime admission or start a graph.
    The caller must keep the digest and stage outside participant authority.
    """
    root, output = (_canonical(p) for p in (root, output))
    _require(root == Path(__file__).resolve().parents[3], "graph root differs from loaded source")
    report, artifacts = _retained(output, report_sha256)
    config = load_config(output / "host-config.json", report["config_sha256"])
    _require(config["source_sha256"] == report["candidate_sha256"], "candidate binding differs")
    _require(artifacts["baseline.yaml"] == _read(root / BASELINE), "baseline source differs")
    graph = compose(
        root,
        artifacts["baseline.yaml"],
        output / "host-config.json",
        report["config_sha256"],
        output / "turn-plan.json",
    )
    expected = yaml.safe_dump(graph, sort_keys=False).encode()
    _require(
        artifacts["graph.yaml"] == expected and report["graph"] == str(output / "graph.yaml"),
        "composed graph differs",
    )
    _require(
        artifacts["source-hashes.json"] == _json(_sources(root, graph, config)).encode(),
        "trusted source inventory differs",
    )
    _require(
        artifacts["turn-plan.json"] == _json(_turn_plan(root, graph)).encode(),
        "compiled turn plan differs",
    )
    validation = validate(output / "graph.yaml", root, "franka", False, artifacts["graph.yaml"])
    _require(
        validation["ok"] and artifacts["validation.json"] == _json(validation).encode(),
        "graph validation differs",
    )
    return {
        **report,
        "report_sha256": report_sha256,
        "verified": True,
        "runtime_admitted": False,
        "guard_traversal_verified": False,
        "measured_sessions": 0,
        "provider_calls": 0,
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid arguments: " + message)


def main(argv=None):
    parser = _Parser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--config-sha256")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--verify", type=Path)
    parser.add_argument("--report-sha256")
    try:
        args = parser.parse_args(argv)
        root = Path(__file__).resolve().parents[3]
        if args.verify is not None:
            _require(
                args.report_sha256 is not None
                and args.config is None
                and args.config_sha256 is None
                and args.out is None,
                "verification requires only --verify and --report-sha256",
            )
            result = verify_stage(root=root, output=args.verify, report_sha256=args.report_sha256)
        else:
            _require(
                args.config is not None
                and args.config_sha256 is not None
                and args.out is not None
                and args.report_sha256 is None,
                "staging requires --config, --config-sha256 and --out",
            )
            result = stage_graph(
                root=root, output=args.out, config=args.config, config_sha256=args.config_sha256
            )
    except Exception as exc:
        expected = isinstance(exc, (OSError, ValueError))
        if not expected:
            traceback.print_exc(file=sys.stderr)
        result = dict(
            ok=False,
            error=str(exc) if expected else "unexpected " + type(exc).__name__,
            runtime_admitted=False,
            provider_calls=0,
            measured_sessions=0,
        )
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
