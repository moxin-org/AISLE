"""SPEC 460 in a live dataflow (ADR-75, issue #682): the T0 expert graph on
the gated bridge still completes its episode, and the gateway's records
account for every command the bridge applied.

Evidence kind: development check on Genesis, one seed. Not a measured
result and not a confinement claim."""

from __future__ import annotations

import importlib.util
import json
import shutil

import pytest
from test_expert_graph import _run_expert_graph

pytestmark = [
    pytest.mark.graph,
    pytest.mark.skipif(
        importlib.util.find_spec("genesis") is None or shutil.which("dora") is None,
        reason="needs the sim extra and the dora CLI",
    ),
]

ENV = {"AISLE_SEEDS": "3,3", "AISLE_TARGET_MEDS": "ibuprofen,ibuprofen", "AISLE_TIMEOUT_S": "60"}
ROUNDING = 1e-6


def _rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_the_expert_episodes_succeed_through_the_gateway(tmp_path):
    """THR-5 / THR-8: two seed-3 ibuprofen episodes of the T0 expert
    close with status=success on `gated_t0.yaml`. Every command the driver
    side admitted has a gateway decision on disk and nothing was refused.
    The gateway changes no guard output by more than a float32 rounding
    error, after a reset included, so it costs the expert nothing. The only
    steps over one rate allowance are the first applied after each reset,
    and the expert never parts the fingers."""
    results, stderr = _run_expert_graph(tmp_path, "gated_t0.yaml", ENV)
    assert results.exists(), f"no results written; stderr tail: {(stderr or '')[-3000:]}"
    records = _rows(results)
    assert [r["status"] for r in records] == ["success", "success"], records

    audit = _rows(tmp_path / "actuation-audit.jsonl")
    receipts = _rows(tmp_path / "actuation-receipts.jsonl")
    settling = {r["correlation_id"] for r in audit if r["decision"] == "unforwarded"}
    decided = {r["correlation_id"] for r in audit if r["decision"] in ("pass", "clamp")} - settling
    kinds = {r["decision"] for r in receipts}
    assert kinds <= {"launch", "receipt", "reset", "not_forwarded", "step_over_allowance"}, kinds
    admitted = [r for r in receipts if r["decision"] == "receipt"]
    assert admitted
    assert {r["correlation_id"] for r in admitted} == decided
    arrived = sorted(r["arrival"] for r in audit if r["decision"] == "arrival")
    closed = sorted(r["arrival"] for r in receipts if "arrival" in r)
    assert closed == arrived, "every arrival ends as a receipt or a not_forwarded row"
    assert not [r for r in audit if r["decision"] in ("refuse", "hold", "stop")]

    resets = [r["monotonic_ns"] for r in receipts if r["decision"] == "reset"]
    assert resets, "the reset boundary must be on record"
    real_clamps = [r for r in audit if r["decision"] == "released" and r["clamp_delta"] > ROUNDING]
    assert not real_clamps, real_clamps[:5]
    assert not [r for r in audit if r["decision"] == "clamp" and r["correlation_id"] in settling]
    steps = [r for r in receipts if r["decision"] == "step_over_allowance"]
    assert {r["reason"] for r in steps} <= {"after_reset"} and len(steps) <= len(resets), steps
    assert not [r for r in audit + receipts if r.get("folded")]
    released = {
        r["correlation_id"]: r["payload_hash"] for r in audit if r["decision"] == "released"
    }
    assert {r["correlation_id"]: r["payload_hash"] for r in admitted} == released
    assert len({r["launch"] for r in audit + receipts}) == 1
