"""HLT-3 (SPEC 560): who may halt a hardware driver and who must hear the
answer. The bad-corpus graphs `halt_*` check the same rule through the CLI."""

import copy

import pytest

from aisle.harness.validate import halt_errors

pytestmark = pytest.mark.unit

MANIFESTS = {
    "g1-driver": {
        "provides": ["hw_bridge"],
        "origin": "hub",
        "inputs": {"halt": {}},
        "outputs": {"halt_done": {}},
    },
    "gated-g1": {
        "provides": ["hw_bridge"],
        "origin": "agent-authored",
        "inputs": {"halt": {}},
        "outputs": {"halt_done": {}},
    },
    "dora-genesis": {"provides": ["sim_bridge"], "origin": "hub"},
    "actuation-gateway": {"provides": ["actuation_gateway"], "origin": "hub"},
    "operator-stop": {"provides": ["operator_stop"], "origin": "hub"},
    "my-skill": {"provides": ["task_planning"], "origin": "agent-authored"},
}


def producer(name: str) -> dict:
    return {
        "id": name,
        "inputs": {"halt_done": {"source": "g1-driver/halt_done", "queue_size": 10}},
        "outputs": ["halt"],
    }


GOOD = [
    {
        "id": "g1-driver",
        "inputs": {"halt_1": "actuation-gateway/halt", "halt_2": {"source": "operator-stop/halt"}},
        "outputs": ["halt_done"],
    },
    producer("actuation-gateway"),
    producer("operator-stop"),
]


def codes(nodes, manifests=MANIFESTS) -> list[str]:
    return [e["code"] for e in halt_errors(nodes, manifests)]


def test_several_producers_that_hear_the_answer_pass():
    """HLT-3: one input per producer."""
    assert halt_errors(GOOD, MANIFESTS) == []


def test_a_driver_with_the_gateway_inside_needs_no_edge_but_must_answer():
    """HLT-3, ADR-77: `gated-g1` runs the gateway in its own process."""
    assert codes([{"id": "gated-g1", "outputs": ["halt_done"]}]) == []
    assert codes([{"id": "gated-g1", "outputs": []}]) == ["HALT_UNWIRED"]


def test_claiming_to_be_a_gated_driver_is_not_enough():
    """HLT-3: the exemption goes by id, which the validator ties to the source
    (PATH_MANIFEST_MISMATCH), and not by anything a manifest may say."""
    claims = {**MANIFESTS["gated-g1"], "provides": ["hw_bridge", "actuation_gateway"]}
    nodes = [{"id": "my-driver", "outputs": ["halt_done"]}]
    assert codes(nodes, {**MANIFESTS, "my-driver": claims}) == ["HALT_UNWIRED"]


@pytest.mark.parametrize("node, key", [(1, "inputs"), (2, "inputs")])
def test_a_producer_that_does_not_hear_the_answer_is_refused(node, key):
    """HLT-3: HLT-2 makes a missing answer a failed stop, so it has to listen."""
    nodes = copy.deepcopy(GOOD)
    nodes[node][key] = {"halt_done": "elsewhere/halt_done"}
    assert codes(nodes) == ["HALT_UNWIRED"]


def test_another_producer_does_not_stand_in_for_the_gateway():
    """HLT-3: at least one of them is the actuation gateway."""
    nodes = copy.deepcopy(GOOD)
    del nodes[0]["inputs"]["halt_1"]
    assert codes(nodes) == ["HALT_UNWIRED"]


def test_a_stamped_node_id_does_not_escape_the_rule():
    """HLT-3: `<id>-a<int>` is an instance of the same manifest."""
    for name in ("g1-driver-a0", "gated-g1-a1"):
        assert "HALT_UNWIRED" in codes([{"id": name, "outputs": []}])
    assert codes([{"id": "gated-g1-a1", "outputs": ["halt_done"]}]) == []
    skill = [{"id": "my-skill-a2", "outputs": ["halt"]}]
    assert codes(skill) == ["HALT_PRODUCER_FORBIDDEN"]


def test_a_registered_node_outside_the_list_cannot_pass_a_halt_on():
    """HLT-1: it could relay what an agent-authored node told it."""
    nodes = [*copy.deepcopy(GOOD), {**producer("dora-genesis"), "outputs": ["event"]}]
    nodes[0]["inputs"]["halt_3"] = "dora-genesis/event"
    assert codes(nodes) == ["HALT_UNWIRED"]


@pytest.mark.parametrize("source", ["dora/timer/millis/10", "ghost/halt", 7])
def test_a_halt_from_nowhere_is_refused(source):
    """HLT-3."""
    nodes = copy.deepcopy(GOOD)
    nodes[0]["inputs"]["halt_2"] = source
    assert codes(nodes) == ["HALT_UNWIRED"]


def test_an_agent_authored_producer_is_refused_under_any_name():
    """HLT-1, HLT-3: in every graph, and also when its output is not called halt."""
    skill = {**producer("my-skill"), "outputs": ["plan"]}
    nodes = [*copy.deepcopy(GOOD), skill]
    nodes[0]["inputs"]["halt_3"] = "my-skill/plan"
    assert codes(nodes) == ["HALT_PRODUCER_FORBIDDEN"]
    simulated = [{"id": "dora-genesis"}, {"id": "my-skill", "outputs": ["halt"]}]
    assert codes(simulated) == ["HALT_PRODUCER_FORBIDDEN"]


def test_a_simulated_graph_needs_no_halt():
    """HLT-3, ADR-30."""
    assert codes([{"id": "dora-genesis", "outputs": ["joint_state"]}]) == []


def test_a_hardware_driver_without_the_ports_is_refused():
    """HLT-3: the SO-101 driver has no halt yet, so no graph may use it."""
    bare = {"provides": ["hw_bridge"], "origin": "hub", "inputs": {}, "outputs": {}}
    nodes = [{"id": "so101-driver", "outputs": ["halt_done"]}]
    assert codes(nodes, {**MANIFESTS, "so101-driver": bare}) == ["HALT_UNWIRED"]


def test_only_the_operator_node_may_produce_an_operator_reset():
    """HLT-4: by the topic it writes, in every graph, stamped ids included."""
    for name in ("my-skill", "my-skill-a1", "budget-guard", "actuation-gateway", "unknown"):
        nodes = [{"id": name, "outputs": ["operator_reset"]}]
        assert codes(nodes) == ["HALT_RESET_FORBIDDEN"], name
    assert codes([{"id": "operator-stop", "outputs": ["operator_reset"]}]) == []


@pytest.mark.parametrize(
    "source", ["my-skill/plan", "ghost/operator_reset", "dora/timer/millis/9", 7]
)
def test_the_drivers_operator_reset_comes_from_the_operator_node_only(source):
    """HLT-4: also when the output has another name."""
    nodes = [*copy.deepcopy(GOOD), {"id": "my-skill", "outputs": ["plan"]}]
    nodes[0]["inputs"]["operator_reset"] = source
    assert codes(nodes) == ["HALT_RESET_FORBIDDEN"]
    nodes[0]["inputs"]["operator_reset"] = {"source": "operator-stop/operator_reset"}
    assert codes(nodes) == []
