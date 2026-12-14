"""Skill scaffolding (ADR-75 stage 3, issue #682).

An agent that writes its own node states the node's id and typed ports and
gets a skill directory the existing registration path accepts unchanged
(`harness skill register`, skill.py): `skill.yaml` (a CAP-1 manifest,
agent-authored, eval null), a node module with typed decode/encode helpers
and one pure `step` function to fill in, and `eval.yaml`.

Everything that can be refused is refused here, before a file is written:
schema names outside the closed vocabulary (CAP-2), a manifest that fails
the capability schema (CAP-3), a curated-core or already-registered id
(CAP-5), and an actuation output on a node not declared `motion` (ADR-5,
the rule registry lint applies at registration).

Not covered: clock and turn-driven nodes (`is_clock`, `turn_edge`) and
`params`; add those to the generated manifest by hand.

Pure: no clock, no network, no registry write (CON-5, CON-12).
"""

from __future__ import annotations

import math
import re
import shutil
import sys
from pathlib import Path

import yaml

from aisle.harness.registry import (
    ACTUATION_PORTS,
    load_capability_schema,
    load_manifests,
    load_vocabulary,
    manifest_schema_errors,
)
from aisle.harness.rollout import parse_seed_range
from aisle.harness.skill import REGISTRY_MIN_PASS_RATE, RegistrationError, curated_ids

LATENCY_CLASSES = ("hard_rt", "soft_rt", "best_effort")
# a node file named like a module it imports would import itself
RESERVED_MODULES = frozenset(sys.stdlib_module_names) | {
    "numpy",
    "pyarrow",
    "dora",
    "aisle",
    "yaml",
}
ID_PATTERN = re.compile(r"[a-z][a-z0-9-]*")
NUMPY_DTYPES = {
    "Float32": "float32",
    "Int32": "int32",
    "UInt8": "uint8",
    "UInt32": "uint32",
    "UInt64": "uint64",
}


class ScaffoldError(RuntimeError):
    """A refused scaffold; the reason is the message (CON-8)."""


def _parse_input(spec: str) -> tuple[str, dict]:
    parts = spec.split(":")
    if len(parts) != 3 or not all(parts):
        raise ScaffoldError(f"input {spec!r} must be name:schema:rate_hz")
    try:
        rate = float(parts[2])
    except ValueError:
        raise ScaffoldError(f"input {spec!r}: rate_hz must be a number") from None
    if not math.isfinite(rate) or rate <= 0:
        raise ScaffoldError(f"input {spec!r}: rate_hz must be a positive finite number")
    return parts[0], {"schema": parts[1], "rate_hz": int(rate) if rate.is_integer() else rate}


def _parse_output(spec: str) -> tuple[str, dict]:
    parts = spec.split(":")
    if len(parts) != 3 or not all(parts):
        raise ScaffoldError(f"output {spec!r} must be name:schema:latency_class")
    if parts[2] not in LATENCY_CLASSES:
        raise ScaffoldError(f"output {spec!r}: latency_class must be one of {LATENCY_CLASSES}")
    return parts[0], {"schema": parts[1], "latency_class": parts[2]}


def module_name(skill_id: str) -> str:
    return skill_id.replace("-", "_")


def _ports(specs: list[str], parse, kind: str) -> dict:
    parsed = [parse(spec) for spec in specs]
    names = [name for name, _ in parsed]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ScaffoldError(f"{kind} port names repeat: {duplicates}")
    return dict(parsed)


def build_manifest(
    root: Path,
    *,
    skill_id: str,
    provides: list[str],
    requires: list[str],
    inputs: list[str],
    outputs: list[str],
    safety_class: str,
    arms: list[str],
    gripper: str,
) -> dict:
    """The CAP-1 manifest for a new agent-authored node, or a refusal."""
    if not isinstance(skill_id, str) or not ID_PATTERN.fullmatch(skill_id):
        raise ScaffoldError(f"id {skill_id!r} must match [a-z][a-z0-9-]* (CAP-3)")
    if module_name(skill_id) in RESERVED_MODULES:
        raise ScaffoldError(
            f"id {skill_id!r} gives a node file named like the module {module_name(skill_id)!r} "
            "it would import; choose another id"
        )
    manifest = {
        "id": skill_id,
        "kind": "node",
        "provides": list(provides),
        "requires": list(requires),
        "inputs": _ports(inputs, _parse_input, "input"),
        "outputs": _ports(outputs, _parse_output, "output"),
        "embodiment": {"arm": list(arms), "gripper": gripper},
        "safety_class": safety_class,
        "eval": None,
        "origin": "agent-authored",
        "source": f"skills/{skill_id}/{module_name(skill_id)}.py",
    }
    errors = manifest_schema_errors(load_capability_schema(root), manifest)
    if errors:
        raise ScaffoldError(f"manifest fails the capability schema (CAP-3): {errors[:3]}")
    vocabulary = load_vocabulary(root)
    ports = {**manifest["inputs"], **manifest["outputs"]}
    unknown = sorted({p["schema"] for p in ports.values()} - set(vocabulary))
    if unknown:
        raise ScaffoldError(
            f"schema names outside the closed vocabulary (CAP-2): {unknown}; "
            f"known: {sorted(vocabulary)}"
        )
    try:
        curated = curated_ids(root)
    except RegistrationError as bad:
        raise ScaffoldError(str(bad)) from bad
    if skill_id in curated:
        raise ScaffoldError(f"id {skill_id!r} is a curated-core capability (CAP-5)")
    manifests, load_errors = load_manifests(root)
    if load_errors:
        raise ScaffoldError(
            f"the registry does not load, so ids cannot be checked: {load_errors[:2]}"
        )
    taken = {m.get("id") for _, m in manifests} | {path.stem for path, _ in manifests}
    if skill_id in taken:
        raise ScaffoldError(f"id {skill_id!r} is already registered; choose another id")
    commands = sorted(set(manifest["outputs"]) & ACTUATION_PORTS)
    if commands and safety_class != "motion":
        raise ScaffoldError(
            f"outputs {commands} are actuation commands: declare safety_class motion "
            "(ADR-5; a motion node then needs an evalcard, CAP-6)"
        )
    return manifest


def _node_source(manifest: dict, vocabulary: dict) -> str:
    def port_table(ports: dict) -> str:
        rows = [f"    {name!r}: {port['schema']!r}," for name, port in ports.items()]
        return "{\n" + "\n".join(rows) + "\n}" if rows else "{}"

    used = sorted({p["schema"] for p in {**manifest["inputs"], **manifest["outputs"]}.values()})
    arrow = "\n".join(f"    {name!r}: {vocabulary[name]['arrow']!r}," for name in used)
    dtypes = "\n".join(f"    {k!r}: {v!r}," for k, v in NUMPY_DTYPES.items())
    return f'''"""{manifest["id"]}: agent-authored node (scaffolded; ADR-75).

Fill in `step`. Keep it pure: everything it needs arrives as an argument or
lives in `state`, so it can be unit-tested without dora or the simulator.
The ports below are the manifest's (skills/{manifest["id"]}/skill.yaml);
change both together.
"""

from __future__ import annotations

import json

import numpy as np
import pyarrow as pa

INPUTS = {port_table(manifest["inputs"])}
OUTPUTS = {port_table(manifest["outputs"])}
ARROW = {{
{arrow}
}}
DTYPES = {{
{dtypes}
}}


def decode(port: str, value):
    """An input's Arrow payload as a numpy array, or parsed JSON for
    `json_utf8` (None when empty), or a list of strings for other text
    schemas."""
    schema = INPUTS[port]
    kind = ARROW[schema]
    if kind == "Utf8":
        items = [item.as_py() for item in value]
        if schema != "json_utf8":
            return items
        return json.loads(items[0]) if items else None
    return np.asarray(value.to_numpy(zero_copy_only=False), dtype=DTYPES[kind])


def encode(port: str, value) -> pa.Array:
    """A value for one declared output, in that output's Arrow type. An
    undeclared port is a KeyError, never a silent extra topic."""
    schema = OUTPUTS[port]
    kind = ARROW[schema]
    if kind == "Utf8":
        if schema == "json_utf8":
            return pa.array([json.dumps(value, default=_plain)])
        return pa.array([value] if isinstance(value, str) else list(value))
    return pa.array(np.asarray(value, dtype=DTYPES[kind]).reshape(-1))


def _plain(value):
    """numpy values inside a JSON report."""
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"not JSON serialisable: {{type(value).__name__}}")


def step(port: str, value, state: dict) -> dict:
    """One input in, zero or more outputs out: {{output_port: value}}.
    `state` is this node's memory between inputs. As generated it emits
    nothing."""
    return {{}}


def main() -> None:
    from dora import Node

    from aisle.topics import make_sender

    node = Node()
    send = make_sender(node)
    state: dict = {{}}
    for event in node:
        if event["type"] != "INPUT" or event["id"] not in INPUTS:
            continue
        outputs = step(event["id"], decode(event["id"], event["value"]), state)
        # outputs carry the triggering input's metadata (stamps, goal ids)
        for port, value in outputs.items():
            send(port, encode(port, value), event.get("metadata") or {{}})


if __name__ == "__main__":
    main()
'''


def scaffold(
    root: Path,
    *,
    eval_graph: str,
    tier: str,
    seeds: str,
    min_pass_rate: float = 0.75,
    **manifest_args,
) -> dict[str, str]:
    """Relative path -> file text for the new skill directory."""
    manifest = build_manifest(root, **manifest_args)
    skill_id = manifest["id"]
    try:
        seed_list = parse_seed_range(seeds)
    except ValueError:
        raise ScaffoldError(f"seeds {seeds!r} must be like '0..7', '3' or '1,4,7'") from None
    if not seed_list:
        raise ScaffoldError(f"seeds {seeds!r} name no episode")
    if not REGISTRY_MIN_PASS_RATE <= min_pass_rate <= 1.0:
        raise ScaffoldError(
            f"min_pass_rate must be between the registry floor {REGISTRY_MIN_PASS_RATE} and 1.0"
        )
    eval_cfg = {
        "suite": f"{skill_id}-eval",
        "graph": eval_graph,
        "tier": tier,
        "embodiment": manifest["embodiment"]["arm"][0],
        "episodes": len(seed_list),
        "seeds": seeds,
        "min_pass_rate": min_pass_rate,
    }
    base = f"skills/{skill_id}"
    header = (
        f"# {skill_id}: agent-authored node (scaffolded; ADR-75).\n"
        "# Say here what the node is for and when to use it.\n"
    )
    eval_header = (
        f"# Shipped eval suite (CAP-6) for {skill_id}. The graph must contain a node\n"
        f"# with id {skill_id}; `harness skill register` runs it and records the rate.\n"
    )
    return {
        f"{base}/skill.yaml": header + yaml.safe_dump(manifest, sort_keys=False),
        f"{base}/{module_name(skill_id)}.py": _node_source(manifest, load_vocabulary(root)),
        f"{base}/eval.yaml": eval_header + yaml.safe_dump(eval_cfg, sort_keys=False),
    }


def write_scaffold(root: Path, files: dict[str, str]) -> list[Path]:
    """Write a scaffold. An existing skill directory is never touched."""
    targets = {root / rel: text for rel, text in files.items()}
    (directory,) = {path.parent for path in targets}
    try:
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.mkdir()  # exclusive: a concurrent or earlier scaffold wins
    except FileExistsError:
        raise ScaffoldError(f"{directory.relative_to(root)} exists; nothing was written") from None
    except OSError as bad:
        raise ScaffoldError(f"cannot create {directory.relative_to(root)}: {bad}") from bad
    try:
        for path, text in targets.items():
            path.write_text(text)
    except OSError as bad:
        shutil.rmtree(directory, ignore_errors=True)  # no half-written skill is left behind
        raise ScaffoldError(f"cannot write {directory.relative_to(root)}: {bad}") from bad
    return sorted(targets)
