"""A pose must not come from an old picture (issue #716; HWP-7, TC-2). Hardware
graphs only: there the pictures and this node share the host's monotonic clock."""

from pathlib import Path

import pytest
import yaml

from aisle.nodes.l2_pose import max_picture_age_ns, too_old

pytestmark = pytest.mark.unit

GRAPHS = Path(__file__).resolve().parents[2] / "graphs"
HARDWARE_DRIVERS = {"g1_driver.py", "gated_g1.py", "so101_driver.py", "gated_so101.py"}


def test_simulated_graphs_have_no_limit():
    """CON-5: without the setting no picture is skipped, however old it looks."""
    assert max_picture_age_ns({}) is None
    assert not too_old(0, 10**18, None)


def test_a_picture_is_skipped_only_past_the_limit():
    """HWP-7: the age is the time since the picture was taken."""
    limit = max_picture_age_ns({"AISLE_MAX_PICTURE_AGE_S": "0.5"})
    assert not too_old(1_000_000_000, 1_500_000_000, limit)
    assert too_old(1_000_000_000, 1_500_000_001, limit)


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "soon", ""])
def test_a_limit_that_is_not_a_time_is_refused(value):
    """HWP-7: a typo must not mean "no limit"."""
    with pytest.raises(ValueError, match="AISLE_MAX_PICTURE_AGE_S"):
        max_picture_age_ns({"AISLE_MAX_PICTURE_AGE_S": value})


def _has_no_limit(nodes: list[dict]) -> bool:
    """The picture-based pose node next to a hardware driver, without a limit."""
    env = {Path(n.get("path", "")).name: n.get("env", {}) for n in nodes}
    if not env.keys() & HARDWARE_DRIVERS or "l2_pose.py" not in env:
        return False
    return "AISLE_MAX_PICTURE_AGE_S" not in env["l2_pose.py"]


def test_every_hardware_graph_limits_the_age():
    """HWP-7: no committed graph has both nodes yet; this waits for it."""
    pair = [{"path": "a/g1_driver.py"}, {"path": "a/l2_pose.py"}]
    assert _has_no_limit(pair)
    pair[1]["env"] = {"AISLE_MAX_PICTURE_AGE_S": "0.5"}
    assert not _has_no_limit(pair)
    for path in GRAPHS.glob("*.yaml"):
        assert not _has_no_limit(yaml.safe_load(path.read_text())["nodes"]), path.name
