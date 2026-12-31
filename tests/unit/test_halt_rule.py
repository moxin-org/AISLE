"""HLT-3, HLT-4, HLT-7 (SPEC 560): who may halt a hardware driver and who must hear the
answer. The bad-corpus graphs `halt_*` check the same rule through the CLI."""

import copy

import pytest
import yaml
from cli_helpers import REPO_ROOT, run_json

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
    "gated-so101": {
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


FROM_OPERATOR = ("operator_reset", "operator_present", "operator_arm")


def operated(driver: str, **inputs) -> list[dict]:
    """A driver and the operator's console, wired as HLT-7 asks."""
    wired = {port: {"source": f"operator-stop/{port}"} for port in FROM_OPERATOR}
    return [
        {
            "id": driver,
            "inputs": {**wired, "halt_2": {"source": "operator-stop/halt"}, **inputs},
            "outputs": ["halt_done", "bridge_info"],
        },
        {
            "id": "operator-stop",
            "path": "dynamic",
            "inputs": {port: f"{driver}/{port}" for port in ("halt_done", "bridge_info")},
            "outputs": ["halt", *FROM_OPERATOR],
        },
    ]


GOOD = [*operated("g1-driver", halt_1="actuation-gateway/halt"), producer("actuation-gateway")]


def codes(nodes, manifests=MANIFESTS) -> list[str]:
    return [e["code"] for e in halt_errors(nodes, manifests)]


def test_several_producers_that_hear_the_answer_pass():
    """HLT-3: one input per producer."""
    assert halt_errors(GOOD, MANIFESTS) == []


@pytest.mark.parametrize("driver", ["gated-g1", "gated-so101"])
def test_a_driver_with_the_gateway_inside_needs_no_edge_but_must_answer(driver):
    """HLT-3, ADR-77: it runs the gateway in its own process."""
    nodes = operated(driver)
    assert codes(nodes) == []
    nodes[0]["outputs"] = []
    assert codes(nodes) == ["HALT_UNWIRED"]


def test_claiming_to_be_a_gated_driver_is_not_enough():
    """HLT-3: the exemption goes by id, which the validator ties to the source
    (PATH_MANIFEST_MISMATCH), and not by anything a manifest may say."""
    claims = {**MANIFESTS["gated-g1"], "provides": ["hw_bridge", "actuation_gateway"]}
    nodes = operated("my-driver")
    assert codes(nodes, {**MANIFESTS, "my-driver": claims}) == ["HALT_UNWIRED"]


@pytest.mark.parametrize(
    "node, expected", [(1, ["OPERATOR_UNWIRED", "HALT_UNWIRED"]), (2, ["HALT_UNWIRED"])]
)
def test_a_producer_that_does_not_hear_the_answer_is_refused(node, expected):
    """HLT-3: HLT-2 makes a missing answer a failed stop, so it has to listen."""
    nodes = copy.deepcopy(GOOD)
    nodes[node]["inputs"]["halt_done"] = "elsewhere/halt_done"
    assert codes(nodes) == expected


def test_another_producer_does_not_stand_in_for_the_gateway():
    """HLT-3: at least one of them is the actuation gateway."""
    nodes = copy.deepcopy(GOOD)
    del nodes[0]["inputs"]["halt_1"]
    assert codes(nodes) == ["HALT_UNWIRED"]


def test_a_stamped_node_id_does_not_escape_the_rule():
    """HLT-3: `<id>-a<int>` is an instance of the same manifest."""
    for name in ("g1-driver-a0", "gated-g1-a1"):
        assert "HALT_UNWIRED" in codes([{"id": name, "outputs": []}])
    assert codes(operated("gated-g1-a1")) == []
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
    nodes[0]["inputs"]["halt_3"] = source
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
    assert codes(nodes) == ["HALT_RESET_FORBIDDEN", "OPERATOR_UNWIRED"]
    nodes[0]["inputs"]["operator_reset"] = {"source": "operator-stop/operator_reset"}
    assert codes(nodes) == []


@pytest.mark.parametrize("port", ["operator_present", "operator_arm"])
def test_only_the_operator_node_may_arm_or_say_that_it_is_there(port):
    """HLT-7: in every graph, by the topic and by the wire."""
    for name in ("my-skill", "budget-guard", "actuation-gateway", "unknown"):
        assert codes([{"id": name, "outputs": [port]}]) == ["OPERATOR_INPUT_FORBIDDEN"], name
    nodes = [*copy.deepcopy(GOOD), {"id": "my-skill", "outputs": ["plan"]}]
    nodes[0]["inputs"][port] = "my-skill/plan"
    assert codes(nodes) == ["OPERATOR_INPUT_FORBIDDEN", "OPERATOR_UNWIRED"]


@pytest.mark.parametrize("port", ["halt_2", *FROM_OPERATOR])
def test_a_driver_the_operator_cannot_reach_is_refused(port):
    """HLT-7: each of the four, and it says which."""
    nodes = copy.deepcopy(GOOD)
    del nodes[0]["inputs"][port]
    errors = halt_errors(nodes, MANIFESTS)
    assert [e["code"] for e in errors] == ["OPERATOR_UNWIRED"]
    assert f"operator-stop/{port.removesuffix('_2')} -> g1-driver" in errors[0]["detail"]


def test_an_operator_who_does_not_hear_the_state_is_refused():
    """HLT-7: `bridge_info` names the release that an `operator_arm` is for."""
    nodes = copy.deepcopy(GOOD)
    del nodes[1]["inputs"]["bridge_info"]
    assert codes(nodes) == ["OPERATOR_UNWIRED"]


@pytest.mark.parametrize("port", ["halt_done", "bridge_info"])
def test_an_operator_who_hears_it_under_another_name_is_refused(port):
    """HLT-7: the console listens to these two names only."""
    nodes = copy.deepcopy(GOOD)
    nodes[1]["inputs"]["other"] = nodes[1]["inputs"].pop(port)
    assert codes(nodes) == ["OPERATOR_UNWIRED"]


def test_one_console_does_not_serve_two_drivers():
    """HLT-7: it would hear only one of them."""
    second = {**copy.deepcopy(GOOD[0]), "id": "g1-driver-a1"}
    assert "OPERATOR_UNWIRED" in codes([*copy.deepcopy(GOOD), second])


def test_a_console_that_dora_starts_is_refused():
    """HLT-7, ADR-77: it has no keyboard and ends at once."""
    nodes = copy.deepcopy(GOOD)
    nodes[1]["path"] = "src/aisle/nodes/operator_stop.py"
    assert codes(nodes) == ["OPERATOR_UNWIRED"]


def test_a_hardware_graph_without_an_operator_is_refused():
    """HLT-7: a gateway of its own does not replace one."""
    alone = [{"id": "gated-g1", "outputs": ["halt_done", "bridge_info"]}]
    assert codes(alone) == ["OPERATOR_UNWIRED"]


@pytest.mark.parametrize(
    "driver, errors", [("gated-so101", set()), ("so101-driver", {"HALT_UNWIRED"})]
)
def test_the_validator_accepts_an_so101_graph_only_with_the_gateway(tmp_path, driver, errors):
    """HLT-3, VAL-2: the registered nodes, wired as graphs/g1_calibration.yaml does."""
    text = (REPO_ROOT / "graphs" / "g1_calibration.yaml").read_text()
    text = text.replace("gated-g1", driver).replace("gated_g1", driver.replace("-", "_"))
    nodes = [n for n in yaml.safe_load(text)["nodes"] if n["id"] in ("operator-stop", driver)]
    del nodes[1]["inputs"]["joint_cmd"]  # the calibration motion is for the G1
    nodes[1].pop("path")
    graph = tmp_path / "graph.yaml"
    graph.write_text(yaml.safe_dump({"nodes": nodes}, sort_keys=False))
    _, report = run_json("aisle.harness.cli", "validate", str(graph), "--embodiment", "so101")
    assert {e["code"] for e in report["errors"]} == errors, report
