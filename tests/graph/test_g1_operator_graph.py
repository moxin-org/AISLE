"""The operator's keyboard in a live G1 graph, from a terminal of its own (SPEC
560 HLT-1, HLT-4 to HLT-6). The arm is the driver's loopback double: `hardware_dry_run`."""

import fcntl
import json
import os
import pty
import select
import subprocess
import sys
import termios
import threading
import time

import numpy as np
import pytest
import yaml
from test_g1_loopback_graph import NODES, _arm, _graph, _q

pytestmark = pytest.mark.graph


def _own_the_terminal() -> None:
    """So that closing the terminal reaches the program, as closing a window does."""
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


class Terminal(threading.Thread):
    """An operator who acts on what the screen says."""

    def __init__(self, killed: bool = False) -> None:
        super().__init__(daemon=True)
        self.killed = killed
        self.screen = ""
        self.failure: Exception | None = None
        self.closing = threading.Event()

    def wait_for(self, text: str, deadline_s: float = 20.0) -> None:
        end = time.monotonic() + deadline_s
        while text not in self.screen:
            assert time.monotonic() < end, f"no {text!r} on the screen: {self.screen}"
            time.sleep(0.02)

    def read(self) -> None:
        """With a timeout: a blocked read would keep the terminal from closing."""
        while not self.closing.is_set():
            if select.select([self.master], [], [], 0.05)[0]:
                try:
                    self.screen += os.read(self.master, 4096).decode(errors="replace")
                except OSError:  # nobody has it open any more
                    return

    def open_console(self) -> bool:
        """In a new window; False when the graph is not up yet."""
        self.closing.clear()
        self.master, slave = pty.openpty()
        self.child = subprocess.Popen(
            [sys.executable, str(NODES / "operator_stop.py")],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env={**os.environ, "AISLE_OPERATOR": "tester"},
            preexec_fn=_own_the_terminal,
        )
        os.close(slave)
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        while self.child.poll() is None and "ready" not in self.screen:
            time.sleep(0.05)
        return self.child.poll() is None

    def close_window(self) -> None:
        self.closing.set()
        self.reader.join()
        os.close(self.master)

    def run(self) -> None:
        try:
            while not self.open_console():
                self.close_window()
                time.sleep(0.5)
            self.wait_for("not halted, disarmed")
            time.sleep(0.5)  # commands are coming, and nothing may move yet
            self.armed_ns = time.monotonic_ns()
            os.write(self.master, b"arm\n")
            self.wait_for("not halted, armed")
            time.sleep(0.5)  # the arm is on its way
            if self.killed:
                self.child.kill()
                self.killed_ns = time.monotonic_ns()
                self.child.wait(timeout=10)
                return
            os.write(self.master, b"\x1a")  # Ctrl-Z would suspend another program
            self.wait_for("HELD")
            time.sleep(0.5)
            seen = self.screen.count("not halted, disarmed")
            os.write(self.master, b"reset\n")
            end = time.monotonic() + 20
            while self.screen.count("not halted, disarmed") == seen:
                assert time.monotonic() < end, self.screen
                time.sleep(0.02)
            time.sleep(1.0)
            self.close_window()
            self.child.wait(timeout=10)
        except Exception as exc:  # noqa: BLE001 - shown by the test
            self.failure = exc


def _run(tmp_path, dataflow, terminal: Terminal, halts: int) -> list[dict]:
    """The script never stops sending commands."""
    out = tmp_path / "records.jsonl"
    path = _graph(tmp_path, out, "gated_g1.py", operator=False)
    graph = yaml.safe_load(path.read_text())
    nodes = {node["id"]: node for node in graph["nodes"]}
    driver = nodes["g1-driver"]
    driver["inputs"]["halt"] = _q("operator-stop/halt")
    for port in ("operator_reset", "operator_arm"):
        driver["inputs"][port] = _q(f"operator-stop/{port}")
    present = {"source": "operator-stop/operator_present", "queue_size": 1}
    driver["inputs"]["operator_present"] = present
    driver["outputs"].append("halt_done")
    nodes["recorder"]["inputs"]["halt_done"] = _q("g1-driver/halt_done")
    nodes["recorder"]["env"]["RECORDER_DURATION_S"] = "1"
    nodes["recorder"]["env"]["RECORDER_AWAIT"] = f"halt_done:{halts}"
    nodes["script"]["env"]["SCRIPT_HOLD_TICKS"] = "100000"
    console = {
        "id": "operator-stop",
        "path": "dynamic",
        "inputs": {
            "halt_done": _q("g1-driver/halt_done"),
            "bridge_info": _q("g1-driver/bridge_info"),
        },
        "outputs": ["halt", "operator_reset", "operator_present", "operator_arm"],
    }
    path.write_text(yaml.safe_dump({"nodes": [*graph["nodes"], console]}, sort_keys=False))
    terminal.start()
    try:
        dataflow.run_until_settled(path, out, deadline_s=90)
    except AssertionError as stalled:
        raise AssertionError(f"{terminal.failure}; screen: {terminal.screen}") from stalled
    terminal.join(timeout=15)
    assert terminal.failure is None, terminal.failure
    return dataflow.read(out)


def test_the_operator_arms_halts_resets_and_halts_again_by_leaving(tmp_path, dataflow):
    """HLT-1, HLT-2, HLT-4, HLT-6."""
    terminal = Terminal()
    records = _run(tmp_path, dataflow, terminal, halts=2)
    answers = [json.loads(r["text"]) for r in records if r["id"] == "halt_done"]
    assert answers[0]["outcome"] == "held" and answers[1]["halt_id"] != answers[0]["halt_id"]
    halted = [json.loads(r["text"])["halted"] for r in records if r["id"] == "bridge_info"]
    assert halted[-3:] == [True, False, True]
    times, arm = _arm(records)
    t = times * 1e9
    before = arm[t < terminal.armed_ns]
    assert len(before) > 40 and np.abs(before - before[0]).max() < 1e-6
    held = arm[(t >= answers[0]["t_at_rest_ns"]) & (t <= answers[0]["t_at_rest_ns"] + 4e8)]
    assert len(held) > 20 and np.abs(held - held[0]).max() < 1e-6
    after = arm[(t >= answers[0]["t_at_rest_ns"]) & (t <= answers[1]["t_received_ns"])]
    assert len(after) > 120 and np.abs(after - held[0]).max() < 1e-6  # not taken back
    decisions = [json.loads(line) for line in (tmp_path / "actuation-receipts.jsonl").open()]
    ended = [d for d in decisions if d.get("decision") == "operator_reset"]
    assert [d["reason"] for d in ended] == ["hold_ended"]


def test_a_console_that_is_killed_halts_the_arm(tmp_path, dataflow):
    """HLT-5: SIGKILL, so it can send nothing. The driver misses it."""
    terminal = Terminal(killed=True)
    records = _run(tmp_path, dataflow, terminal, halts=1)
    (answer,) = [json.loads(r["text"]) for r in records if r["id"] == "halt_done"]
    assert answer["halt_id"].startswith("operator-absent-") and answer["outcome"] == "held"
    waited = answer["t_received_ns"] - terminal.killed_ns
    assert 0.8e9 < waited < 1.3e9
    times, arm = _arm(records)
    held = arm[times * 1e9 >= answer["t_at_rest_ns"]]
    assert len(held) > 50 and np.abs(held - held[0]).max() < 1e-6
