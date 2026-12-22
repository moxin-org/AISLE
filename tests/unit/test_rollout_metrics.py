"""SPEC 070 rollout metrics and instrumentation (HAR-1, HAR-3, HAR-4) —
pure pieces, no dora, no sim (CON-12)."""

import json
from pathlib import Path

import pytest
import yaml

from aisle.harness.rollout import compute_metrics, instrumented_graph, parse_seed_range

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]


def episode(status, failure=None, retries=0):
    return {"status": status, "failure": failure, "retries": retries, "t_end": 10.0}


def test_pass8_is_in_context_retries_never_best_of_8():
    """HAR-3: pass@8 counts an episode that succeeded within <=8 IN-CONTEXT
    retries; a first-attempt success counts toward both; a success after
    retries counts toward pass8 only. It is NEVER best-of-8 independent
    episodes: the metric is per-episode, so N episodes contribute exactly
    N samples to both denominators."""
    episodes = [
        episode("success"),  # pass1 and pass8
        episode("success", retries=3),  # pass8 only
        episode("fail", "timeout"),
        episode("fail", "dropped", retries=8),
    ]
    metrics = compute_metrics(episodes)
    assert metrics["pass1"] == pytest.approx(1 / 4)
    assert metrics["pass8"] == pytest.approx(2 / 4)
    assert metrics["failures"] == {"timeout": 1, "dropped": 1}


def test_failure_histogram_covers_ver3_classes():
    episodes = [episode("fail", c) for c in ("wrong_object", "dropped", "timeout")]
    assert compute_metrics(episodes)["failures"] == {
        "wrong_object": 1,
        "dropped": 1,
        "timeout": 1,
    }


def test_seed_range_forms():
    assert parse_seed_range("0..3") == [0, 1, 2, 3]
    assert parse_seed_range("7") == [7]
    assert parse_seed_range("1,4,9") == [1, 4, 9]


def test_instrumented_graph_adds_recorder_and_absolutizes(tmp_path):
    """HAR-4: the executable copy gains a trace-recorder wired to every
    traceable topic that exists in the graph, node paths are absolute
    (dora cwd = the run dir), and the ORIGINAL graph file is untouched."""
    original = (REPO_ROOT / "graphs" / "expert_t0.yaml").read_text()
    out = instrumented_graph(REPO_ROOT / "graphs" / "expert_t0.yaml", REPO_ROOT, tmp_path)
    doc = yaml.safe_load(out.read_text())
    recorder = next(n for n in doc["nodes"] if n["id"] == "trace-recorder")
    sources = {port: spec["source"] for port, spec in recorder["inputs"].items()}
    assert sources["dora-genesis__joint_state"] == "dora-genesis/joint_state"
    assert sources["dora-genesis__oracle_state"] == "dora-genesis/oracle_state"
    # EVERY declared node/output endpoint is wired (HAR-4), including both
    # reset_done producers and the image topics (PR #11 review)
    declared = {
        f"{n['id']}__{topic}" for n in doc["nodes"][:-1] for topic in (n.get("outputs") or [])
    }
    assert set(sources) == declared
    assert "dora-genesis__reset_done" in sources and "reset__reset_done" in sources
    assert "dora-genesis__rgb_wrist" in sources
    for node in doc["nodes"]:
        assert Path(node["path"]).is_absolute()
    assert (REPO_ROOT / "graphs" / "expert_t0.yaml").read_text() == original


def test_rollout_relative_root_pins_absolute_paths_for_dora(tmp_path, monkeypatch):
    """HAR-1: rollout() itself must resolve a relative root BEFORE spawning
    dora (whose cwd is the run dir): otherwise AISLE_RESULTS and
    AISLE_TRACE_DIR are relative strings the nodes resolve against dora's
    cwd, sending passing episodes into a nested runs/<id>/runs/<id>/ tree
    the stall watcher never sees (T18 live shakeout, 600 s stall kill).
    Removing root.resolve() in rollout() must fail THIS test, not only the
    instrumented_graph one."""
    from aisle.harness import rollout as ro

    root = tmp_path / "proj"
    (root / "graphs").mkdir(parents=True)
    (root / "graphs" / "g.yaml").write_text(
        "nodes:\n- id: n\n  path: ../src/n.py\n  outputs: [t]\n"
    )
    (root / "harness").mkdir()
    (root / "harness" / "budget.toml").write_text(
        "[campaign]\ntokens = 1\nepisodes = 1\nwall_h = 1\n"
    )
    captured = {}

    class FakeProc:
        pid = 2**22  # nonexistent pgid: the kill path raises ProcessLookupError
        returncode = 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def communicate(self, input=None, timeout=None):
            return ("", "")

    def fake_popen(cmd, cwd=None, env=None, **kwargs):
        # subprocess.run (the git calls) rides the same Popen; only the
        # dora spawn is under test
        if cmd[0] == "dora":
            captured["cwd"] = Path(cwd)
            captured["env"] = env
        proc = FakeProc()
        proc.args = cmd
        return proc

    monkeypatch.setattr(ro.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        ro,
        "run_gates",
        lambda *a, **k: {
            "ok": True,
            "env_hash": "x",
            "sim_extra": "sim",
            # ADR-67: the gate always resolves an engine; the runner now
            # requires the key rather than defaulting to genesis
            "sim_engine": "genesis",
            "sim_backend": "metal",
            "sim_device": "mps",
        },
    )
    monkeypatch.setattr(ro, "reap_orphans", lambda *a, **k: None)
    monkeypatch.chdir(root)
    report = ro.rollout(
        root=Path("."),
        graph=Path("graphs/g.yaml"),
        tier="T0",
        episodes=1,
        seeds=[0],
        reset_mode="teleport",
        verifier="oracle",
        run_id="rootnorm",
        branch="test",
        no_idea_gate=True,
        env_baseline="local",
    )
    assert report["ok"] is False  # the fake dora ran zero episodes
    assert captured["cwd"].is_absolute()
    assert Path(captured["env"]["AISLE_RESULTS"]).is_absolute()
    doc = yaml.safe_load((root / "runs" / "rootnorm" / "graph.yaml").read_text())
    recorder = next(n for n in doc["nodes"] if n["id"] == "trace-recorder")
    assert Path(recorder["env"]["AISLE_TRACE_DIR"]).is_absolute()


def test_instrumented_graph_absolutizes_with_relative_root(tmp_path, monkeypatch):
    """HAR-4: a RELATIVE root (e.g. `--root .`) must still yield absolute
    node paths — dora's cwd is the run dir, so a relative trace-recorder
    path kills the dataflow at startup with zero episodes and no
    diagnostics (live T18 registration shakeout)."""
    monkeypatch.chdir(REPO_ROOT)
    out = instrumented_graph(Path("graphs/expert_t0.yaml"), Path("."), tmp_path)
    doc = yaml.safe_load(out.read_text())
    for node in doc["nodes"]:
        assert Path(node["path"]).is_absolute(), node["id"]


def test_rollout_refuses_unsafe_or_reused_run_ids(tmp_path):
    """PR #11 review: a traversal-shaped run_id must never touch paths
    outside runs/, and an existing run must never be overwritten. Also:
    non-T0 tiers refuse rather than run mislabeled."""
    from aisle.harness.rollout import rollout

    common = dict(
        root=tmp_path,
        graph=REPO_ROOT / "graphs" / "expert_t0.yaml",
        episodes=1,
        seeds=[0],
        reset_mode="teleport",
        verifier="oracle",
        branch="b",
        no_idea_gate=True,
    )
    bad = rollout(tier="T0", run_id="../escape", **common)
    assert bad["ok"] is False and "unsafe run_id" in bad["error"]
    (tmp_path / "runs" / "taken").mkdir(parents=True)
    reused = rollout(tier="T0", run_id="taken", **common)
    assert reused["ok"] is False and "already exists" in reused["error"]
    # tiers propagate to the graph env rather than refusing (HAR-1): the
    # gate stack still refuses this call earlier (no committed env hash in
    # the fake root), proving tier is no longer a refusal cause
    tiered = rollout(tier="T1", run_id="fresh", **common)
    assert "Phase 2" not in str(tiered.get("error", ""))


def test_tier_budgets_scale_for_retail_tiers():
    """RS-6/HAR-1 (PR #21): `harness rollout` is the public path for EVERY
    tier, so retail tiers (S1..S3, store-sim rtf ~0.1) get episode/wall
    budgets a healthy ~25-wall-minute episode fits inside, while desk tiers
    keep the tight ADR-11 budgets."""
    from aisle.harness.rollout import (
        EPISODE_TIMEOUT_S,
        PER_EPISODE_BUDGET_S,
        RETAIL_EPISODE_TIMEOUT_S,
        RETAIL_PER_EPISODE_BUDGET_S,
        T2_EPISODE_TIMEOUT_S,
        T2_PER_EPISODE_BUDGET_S,
        tier_budgets,
    )

    for tier in ("S1", "S2", "S3"):
        assert tier_budgets(tier) == (RETAIL_EPISODE_TIMEOUT_S, RETAIL_PER_EPISODE_BUDGET_S)
    for tier in ("T0", "T1"):
        assert tier_budgets(tier) == (EPISODE_TIMEOUT_S, PER_EPISODE_BUDGET_S)
    # T2's scan tour: up to six ~8-10 sim-s read cycles before a ~30 s
    # grasp — the 60 s desk cap timed out MID-TOUR on every non-trivial
    # episode of the first acceptance probe (run 20260811-161222-dda648);
    # the observed successful episode closed at t_end 49.2 s WITH the
    # target found at the fourth candidate
    assert tier_budgets("T2") == (T2_EPISODE_TIMEOUT_S, T2_PER_EPISODE_BUDGET_S)
    assert T2_EPISODE_TIMEOUT_S >= 6 * 10 + 30 + 30
    # the S1 gate's observed shape: ~101.5 sim s episode, ~28:39 wall total
    # (ADR-18) — the retail budgets must clear both with headroom
    assert RETAIL_EPISODE_TIMEOUT_S > 102
    assert RETAIL_PER_EPISODE_BUDGET_S > 25 * 60


def test_per_episode_wall_clamp_records_and_relaunches(tmp_path, monkeypatch):
    """W/S2 holdout wedge (H3 campaign 2): one episode ran 4 h with
    traces still GROWING (ffmpeg), so the stall detector never fired and
    the wedged episode ate the whole scoring window, masking the
    remaining seeds. rollout() must clamp an episode whose WALL time
    exceeds the tier's per-episode budget: kill the graph, record a
    synthetic wall_clamp failure for that seed, and relaunch for the
    remaining seeds so they still get scored (HAR-1; ADR-23)."""
    from aisle.harness import rollout as ro

    # CON-5: this runner-internal relaunch offset must not leak in from a
    # developer shell and renumber the initial launch.
    monkeypatch.setenv("AISLE_EPISODE_BASE", "999")

    root = tmp_path / "proj"
    (root / "graphs").mkdir(parents=True)
    (root / "graphs" / "g.yaml").write_text("nodes:\n- id: n\n  path: n.py\n  outputs: [t]\n")
    (root / "harness").mkdir()
    (root / "harness" / "budget.toml").write_text(
        "[campaign]\ntokens = 1\nepisodes = 100\nwall_h = 100\n"
    )

    class FakeClock:
        t = 0.0

        def monotonic(self):
            return self.t

        def time(self):
            return self.t

        def sleep(self, s):
            self.t += s

    class FakeProc:
        pid = 2**22  # nonexistent pgid: kill paths raise ProcessLookupError
        returncode = 0

        def __init__(self, alive=False):
            self._alive = alive

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def poll(self):
            return None if self._alive else 0

        def wait(self, timeout=None):
            return 0

        def communicate(self, input=None, timeout=None):
            return ("", "")

    spawns = []
    episode_bases = []
    stdout_logs = []
    stderr_logs = []

    def fake_popen(cmd, cwd=None, env=None, **kwargs):
        # subprocess.run (the git calls) rides the same Popen; only the
        # dora spawns are under test
        if cmd[0] != "dora":
            proc = FakeProc()
            proc.args = cmd
            return proc
        spawns.append(env["AISLE_SEEDS"])
        episode_bases.append(env.get("AISLE_EPISODE_BASE"))
        # issue #201: dora's tracing subscriber writes the daemon stream to
        # stdout, so DEVNULL would discard the launch diagnostics entirely.
        stdout_logs.append(Path(kwargs["stdout"].name).name)
        # issue #183: the stderr sink is opened per launch in "w" mode
        stderr_logs.append(Path(kwargs["stderr"].name).name)
        results = Path(env["AISLE_RESULTS"])
        with open(results, "a") as f:
            if len(spawns) == 1:  # first launch: seed 0 lands, then wedges
                f.write(
                    '{"episode": 0, "seed": 0, "goal_id": "ep-0000", '
                    '"status": "success", "success": true}\n'
                )
            else:  # relaunch: every remaining seed lands
                # the real client offsets by AISLE_EPISODE_BASE — the fixture
                # must too, or the test's own data contains the duplicate
                # indices this PR exists to prevent (PR #177 review)
                base = int(env["AISLE_EPISODE_BASE"])
                for i, s in enumerate(env["AISLE_SEEDS"].split(",")):
                    f.write(
                        f'{{"episode": {base + i}, "seed": {s}, "goal_id": "ep-{base + i:04d}", '
                        f'"status": "success", "success": true}}\n'
                    )
        proc = FakeProc(alive=len(spawns) == 1)
        proc.args = cmd
        return proc

    monkeypatch.setattr(ro, "time", FakeClock())
    monkeypatch.setattr(ro.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        ro,
        "run_gates",
        lambda *a, **k: {
            "ok": True,
            "env_hash": "x",
            "sim_extra": "sim",
            # ADR-67: the gate always resolves an engine; the runner now
            # requires the key rather than defaulting to genesis
            "sim_engine": "genesis",
            "sim_backend": "metal",
            "sim_device": "mps",
        },
    )
    monkeypatch.setattr(ro, "reap_orphans", lambda *a, **k: None)
    report = ro.rollout(
        root=root,
        graph=root / "graphs" / "g.yaml",
        tier="T0",
        episodes=3,
        seeds=[0, 1, 2],
        reset_mode="teleport",
        verifier="oracle",
        run_id="clamp",
        branch="test",
        no_idea_gate=True,
        env_baseline="local",
    )
    assert spawns == ["0,1,2", "2"]  # relaunched with only the remaining seed
    # issue #160 item 5: the relaunched client continues the RUN-GLOBAL
    # numbering (episode 0 succeeded + episode 1 clamped -> next is 2), so
    # goal_ids never repeat and fidelity.load_sidecar's duplicate refusal
    # cannot void a relaunched A7/both run.
    #
    # The FIRST launch carries no offset at all: AISLE_EPISODE_BASE is in
    # SCRUBBED_ENV, so the ambient 999 set above is stripped and the client
    # falls back to its documented default of 0. `None` here is therefore
    # the assertion that the ambient value did NOT survive (PR #177
    # review: scrubbing also covers the fleet and h4 paths, which an
    # explicit set inside rollout() did not).
    assert episode_bases == [None, "2"]
    # HAR-4 / issue #201: dora emits its daemon INFO/WARN stream on stdout.
    # A file sink is non-blocking with respect to PIPE capacity and preserves
    # the scheduler/startup/exit evidence for the launch that wedged.
    assert stdout_logs == ["dora.stdout.log", "dora.stdout.relaunch-1.log"], stdout_logs
    assert len(set(stdout_logs)) == len(stdout_logs), "two launches shared one stdout sink"
    # issue #183: each launch gets its OWN stderr sink. Popen opens these in
    # "w" mode, so one shared path meant the relaunch truncated the stderr
    # of the launch that had just wedged — deleting the only file that
    # explains why the clamp fired. Same isolation traces/relaunch-N/ has.
    assert stderr_logs == ["dora.stderr.log", "dora.stderr.relaunch-1.log"], stderr_logs
    assert len(set(stderr_logs)) == len(stderr_logs), "two launches shared one stderr sink"
    # and they really are on disk, not just named apart
    run_dir = root / "runs" / "clamp"
    for name in [*stdout_logs, *stderr_logs]:
        assert (run_dir / name).exists(), f"{name} was never opened"
    # the PROPERTY, not just the env var: no two attempts in the run share
    # an episode index, which is what keeps goal_ids unambiguous
    indices = [e["episode"] for e in report["episodes"]]
    assert len(indices) == len(set(indices)), indices
    assert report["failures"] == {"wall_clamp": 1}
    clamped = [e for e in report["episodes"] if e.get("failure") == "wall_clamp"]
    assert [e["seed"] for e in clamped] == [1]  # the wedged seed, recorded
    assert report["pass1"] == pytest.approx(2 / 3)  # remaining seeds still scored
    manifest = json.loads((root / "runs" / "clamp" / "manifest.json").read_text())
    assert manifest["wall_clamped"] == [1] and manifest["relaunches"] == 1


def test_relaunch_reaps_orphans_and_isolates_trace_dirs(tmp_path, monkeypatch):
    """PR #58 review P1s: (a) stale dora nodes from the killed launch are
    CONCURRENT WRITERS (dora-rs/dora#2856) — orphans must be reaped
    between terminate and respawn; (b) the relaunch recorder truncates
    the first launch's Arrow/video files (pa.ipc.new_stream / imageio
    open write-mode) — each relaunch gets its own instrumented graph
    pointing at a fresh relaunch-N trace dir (HAR-4: prior evidence
    survives); (c) consecutive wedges each add build grace to the
    deadline, so every seed still gets a record instead of the tail
    being cut by the original budget."""
    from aisle.harness import rollout as ro

    root = tmp_path / "proj"
    (root / "graphs").mkdir(parents=True)
    (root / "graphs" / "g.yaml").write_text("nodes:\n- id: n\n  path: n.py\n  outputs: [t]\n")
    (root / "harness").mkdir()
    (root / "harness" / "budget.toml").write_text(
        "[campaign]\ntokens = 1\nepisodes = 100\nwall_h = 100\n"
    )

    class FakeClock:
        t = 0.0
        grow = None  # trace file the live launch keeps appending to

        def monotonic(self):
            return self.t

        def time(self):
            return self.t

        def sleep(self, s):
            self.t += s
            if self.grow is not None:
                # the W/S2 signature: traces GROW while the episode wedges
                with open(self.grow, "ab") as f:
                    f.write(b"x")

    clock = FakeClock()

    class FakeProc:
        pid = 2**22
        returncode = 0

        def __init__(self, alive=False):
            self._alive = alive

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def poll(self):
            return None if self._alive else 0

        def wait(self, timeout=None):
            return 0

        def communicate(self, input=None, timeout=None):
            return ("", "")

    events = []

    def fake_popen(cmd, cwd=None, env=None, **kwargs):
        if cmd[0] != "dora":
            proc = FakeProc()
            proc.args = cmd
            return proc
        graph_doc = yaml.safe_load(Path(cmd[2]).read_text())
        recorder = next(n for n in graph_doc["nodes"] if n["id"] == "trace-recorder")
        events.append(("spawn", env["AISLE_SEEDS"], recorder["env"]["AISLE_TRACE_DIR"]))
        launches = len([e for e in events if e[0] == "spawn"])
        if launches == 1:
            # launch 1's traces grow while it wedges (the whole reason the
            # stall detector cannot catch a wedged episode) and its bytes
            # REMAIN after the kill: the stall watcher must key its
            # pre-data grace on the CURRENT launch's dir, or the relaunch
            # build (no new bytes for >STALL_S while the prior total sits
            # nonzero) is falsely stall-killed (PR #58 self-review)
            tdir = Path(recorder["env"]["AISLE_TRACE_DIR"])
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "topic.arrow").write_bytes(b"x" * 64)
            clock.grow = tdir / "topic.arrow"
        if launches == 3:  # third launch: the remaining seed lands
            with open(env["AISLE_RESULTS"], "a") as f:
                f.write(
                    # the relaunched client continues the run's numbering
                    '{"episode": 2, "seed": 2, "goal_id": "ep-0002", '
                    '"status": "success", "success": true}\n'
                )
        proc = FakeProc(alive=launches < 3)  # first two launches wedge
        proc.args = cmd
        return proc

    monkeypatch.setattr(ro, "time", clock)
    monkeypatch.setattr(ro.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        ro,
        "run_gates",
        lambda *a, **k: {
            "ok": True,
            "env_hash": "x",
            "sim_extra": "sim",
            # ADR-67: the gate always resolves an engine; the runner now
            # requires the key rather than defaulting to genesis
            "sim_engine": "genesis",
            "sim_backend": "metal",
            "sim_device": "mps",
        },
    )

    def fake_reap(*a, **k):
        events.append(("reap",))
        clock.grow = None  # the killed launch's writers stop with the reap

    monkeypatch.setattr(ro, "reap_orphans", fake_reap)
    report = ro.rollout(
        root=root,
        graph=root / "graphs" / "g.yaml",
        tier="T0",
        episodes=3,
        seeds=[0, 1, 2],
        reset_mode="teleport",
        verifier="oracle",
        run_id="wedges",
        branch="test",
        no_idea_gate=True,
        env_baseline="local",
    )
    spawn_dirs = [e[2] for e in events if e[0] == "spawn"]
    assert [e[1] for e in events if e[0] == "spawn"] == ["0,1,2", "1,2", "2"]
    assert len(set(spawn_dirs)) == 3  # per-launch trace dirs: no truncation
    assert "relaunch-1" in spawn_dirs[1] and "relaunch-2" in spawn_dirs[2]
    # a reap sits between every terminate and the next spawn
    kinds = [e[0] for e in events]
    assert kinds[:5] == ["spawn", "reap", "spawn", "reap", "spawn"]
    # every seed recorded despite two consecutive wedges (deadline grew)
    assert report["ok"] is True
    assert report["failures"] == {"wall_clamp": 2}
    assert sorted(e["seed"] for e in report["episodes"]) == [0, 1, 2]


def test_await_realistic_sidecar_counts_distinct_goal_ids(tmp_path):
    """Issue #160 item 5 (PR #168 review): the sidecar wait counted LINES,
    so duplicate goal_ids (the relaunch-numbering bug, or any re-judge)
    could mask a missing episode — three lines with two distinct goals
    must NOT satisfy expected=3. Malformed lines count for nothing."""
    from aisle.harness.rollout import await_realistic_sidecar

    sidecar = tmp_path / "verifier_stages.jsonl"
    sidecar.write_text(
        '{"goal_id": "ep-0000", "verdict": true}\n'
        '{"goal_id": "ep-0000", "verdict": false}\n'  # duplicate
        '{"goal_id": "ep-0001", "verdict": true}\n'
        "not json at all\n"
    )
    assert await_realistic_sidecar(tmp_path, expected=3, timeout_s=0.0) == 2
    assert await_realistic_sidecar(tmp_path, expected=2, timeout_s=0.0) == 2
    # ...and with a real timeout, so the IN-LOOP check runs (PR #177
    # review: timeout_s=0.0 never enters the wait loop, so the two asserts
    # above pass even against the line-counting bug this fix removes)
    assert await_realistic_sidecar(tmp_path, expected=2, timeout_s=5.0) == 2
    assert await_realistic_sidecar(tmp_path, expected=3, timeout_s=1.0) == 2


def test_await_realistic_sidecar_missing_file_is_zero(tmp_path):
    from aisle.harness.rollout import await_realistic_sidecar

    assert await_realistic_sidecar(tmp_path, expected=1, timeout_s=0.0) == 0


def test_a7_wall_budget_covers_full_sim_episode_plus_judge():
    """Issue #160 item 6 (PR #168 review): in A7 nothing ends an episode
    early — the reset/goal are downstream of the verifier's own verdict —
    so EVERY episode runs the full sim budget and is judged at expiry. The
    ADR-23 per-episode wall clamp must exceed full-sim-budget wall time at
    a pessimistic rtf plus the judge, or healthy A7 runs trip the clamp
    and then lose their VER-6 comparison to item 5's refusal."""
    from aisle.harness.rollout import (
        A7_JUDGE_BUDGET_S,
        A7_WALL_PER_SIM,
        EPISODE_TIMEOUT_S,
        PER_EPISODE_BUDGET_S,
        a7_per_episode_budget_s,
        tier_budgets,
    )

    # desk tier: the tier budget (150 s) is BELOW a full 60-sim-s episode
    # at pessimistic rtf + judge — A7 must raise it
    raised = a7_per_episode_budget_s(EPISODE_TIMEOUT_S, PER_EPISODE_BUDGET_S)
    assert raised == EPISODE_TIMEOUT_S * A7_WALL_PER_SIM + A7_JUDGE_BUDGET_S
    assert raised > PER_EPISODE_BUDGET_S
    # NOTE: the pure helper no-ops on retail (600*3+30 = 1830 < 2100), which
    # is exactly why resolve_budgets REFUSES that combination rather than
    # returning this number — see the test below.
    retail_timeout, retail_budget = tier_budgets("S1")
    assert a7_per_episode_budget_s(retail_timeout, retail_budget) == retail_budget


@pytest.mark.parametrize("tier", ["S1", "S2", "S3"])
def test_retail_a7_is_refused_not_silently_clamped(tier):
    """PR #177 review: A7_WALL_PER_SIM encodes a DESK rtf. At the retail rtf
    documented in this module (~101.5 sim s in ~25 wall min) a full 600 sim-s
    A7 episode costs ~8900 wall s against a 2100 s clamp, so every episode
    would clamp at ~24%, relaunch, and clamp again — a scored 0.0 dressed up
    as a budget. Refuse instead."""
    from aisle.harness.rollout import resolve_budgets, tier_budgets

    with pytest.raises(ValueError, match="no measured wall budget"):
        resolve_budgets(tier, "realistic")
    # the sidecar mode never changes control flow, so it stays available
    assert resolve_budgets(tier, "both") == tier_budgets(tier)
    assert resolve_budgets(tier, "oracle") == tier_budgets(tier)


def test_the_verifier_selects_the_budget_not_just_the_tier():
    """PR #177 review: the arithmetic above was tested, the WIRING was not
    — deleting the A7 branch at the rollout() call site left the whole unit
    suite green, because every rollout() test runs --verifier oracle."""
    from aisle.harness.rollout import PER_EPISODE_BUDGET_S, resolve_budgets, tier_budgets

    assert resolve_budgets("T0", "oracle") == tier_budgets("T0")
    assert resolve_budgets("T0", "both") == tier_budgets("T0")
    a7_timeout, a7_budget = resolve_budgets("T0", "realistic")
    assert (a7_timeout, a7_budget) != tier_budgets("T0")
    assert a7_budget > PER_EPISODE_BUDGET_S  # A7 episodes always run to expiry


def test_a7_budget_covers_the_judge_not_just_the_sim():
    """The judge term is the half a pure `wall_per_sim * timeout` formula
    would silently drop (PR #177 review: setting A7_JUDGE_BUDGET_S = 0 left
    the earlier test green)."""
    from aisle.harness.rollout import (
        A7_JUDGE_BUDGET_S,
        A7_WALL_PER_SIM,
        EPISODE_TIMEOUT_S,
        resolve_budgets,
    )

    assert A7_JUDGE_BUDGET_S > 0, "the judge must have real headroom, not zero"
    _, a7_budget = resolve_budgets("T0", "realistic")
    # strictly MORE than the sim time alone: the 3-5 s judge plus drain
    assert a7_budget >= EPISODE_TIMEOUT_S * A7_WALL_PER_SIM + 10


class TestEpisodeBaseConfig:
    """ADR-23 run-global numbering offset (PR #178 review): the runner
    always sets AISLE_EPISODE_BASE, but the documented dev path
    `dora run graphs/expert_t0.yaml --uv` does not, so the client must
    refuse junk loudly instead of dying on an uncaught ValueError."""

    def test_absent_defaults_to_zero(self):
        from aisle.harness.rollout_client import parse_episode_base

        assert parse_episode_base({}) == 0

    def test_runner_supplied_offset_is_read(self):
        from aisle.harness.rollout_client import parse_episode_base

        assert parse_episode_base({"AISLE_EPISODE_BASE": "2"}) == 2
        assert parse_episode_base({"AISLE_EPISODE_BASE": " 7 "}) == 7

    @pytest.mark.parametrize("raw", ["x", "1.5", "", "0x10", "1e3"])
    def test_malformed_refuses_loudly(self, raw):
        from aisle.harness.rollout_client import parse_episode_base

        with pytest.raises(SystemExit, match="AISLE_EPISODE_BASE"):
            parse_episode_base({"AISLE_EPISODE_BASE": raw})

    def test_negative_offset_refuses_rather_than_aliasing(self):
        """A negative base mints `ep--005` and aliases earlier episodes —
        the exact collision the offset exists to prevent."""
        from aisle.harness.rollout_client import parse_episode_base

        with pytest.raises(SystemExit, match="AISLE_EPISODE_BASE"):
            parse_episode_base({"AISLE_EPISODE_BASE": "-5"})


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_dora_runtime_log_is_per_launch(tmp_path, stream):
    """HAR-4 (issues #183/#201): runtime evidence must survive. `Popen`
    opens each sink in write mode, so every launch and stream needs its own
    path — a shared one meant a wall-clamp relaunch (ADR-23) truncated the
    wedged launch's diagnostics, while DEVNULL discarded stdout entirely.

    Launch 1 keeps the bare name so existing docs and habits still find it."""
    from aisle.harness import rollout as ro

    run = tmp_path / "run"
    runtime_log = getattr(ro, f"dora_{stream}_log")
    assert runtime_log(run).name == f"dora.{stream}.log"
    assert runtime_log(run, 0).name == f"dora.{stream}.log"
    names = [runtime_log(run, n).name for n in range(4)]
    assert len(set(names)) == 4, names
    # all at the run root, beside each other, and sortable
    assert all(runtime_log(run, n).parent == run for n in range(4))
    assert names[1:] == [f"dora.{stream}.relaunch-{n}.log" for n in (1, 2, 3)]


def _gaps_for(name):
    from aisle.harness.validate import behavioral_reset_gaps

    doc = yaml.safe_load((REPO_ROOT / "graphs" / f"{name}.yaml").read_text())
    return behavioral_reset_gaps(doc["nodes"])


def test_behavioral_reset_is_refused_on_a_graph_that_cannot_serve_it():
    """RST-2 (issue #196): most graphs wire the reset node with
    `{reset, reset_done}` only. `--reset behavioral` on one of those is
    accepted today, burns all three attempts on a frame that never arrives,
    and falls back to teleport EVERY episode — reporting `fallback: true,
    behavioral_attempts: 3` with no error anywhere. An A6 ablation run that
    way is a teleport run that measures nothing.

    Checked against the real graphs, so a future graph that gains the RST-2
    wiring is recognised without editing this test."""
    from aisle.harness.validate import behavioral_reset_gaps

    # the graph named for behavioral resets can serve one
    assert _gaps_for("expert_t1_behavioral") == []
    # its teleport twin cannot, and says exactly what is missing
    gaps = _gaps_for("expert_t1")
    assert gaps, "expert_t1 has no RST-2 wiring but was reported capable"
    assert any("rgb_overhead" in g for g in gaps), gaps
    assert any("reset_joint_cmd" in g for g in gaps), gaps
    # a graph with no reset service at all is refused, not crashed
    assert behavioral_reset_gaps([{"id": "other"}]) == [
        "no node running reset/service.py in the graph"
    ]


def test_declaring_the_command_ports_is_not_being_wired_for_them():
    """The check is a CAPABILITY check, not a spelling check (round-2
    review). The reset has no private channel to the arm (VAL-5): a
    `reset_joint_cmd` no budget guard consumes is exactly as inert as one
    never declared, and `validate` has no rule against an unconsumed
    output — so without this, a graph could pass the gate and still burn
    every attempt, the precise failure the gate exists to refuse."""
    from aisle.harness.validate import behavioral_reset_gaps

    wired = yaml.safe_load((REPO_ROOT / "graphs" / "expert_t1_behavioral.yaml").read_text())
    assert behavioral_reset_gaps(wired["nodes"]) == []

    # same reset node, guard no longer listening: still refused
    orphaned = [n if n["id"] != "budget-guard" else {**n, "inputs": {}} for n in wired["nodes"]]
    gaps = behavioral_reset_gaps(orphaned)
    assert gaps == [
        "output 'reset_joint_cmd' reaches no consumer",
        "output 'reset_gripper_cmd' reaches no consumer",
    ], gaps


def test_the_reset_service_is_found_by_source_not_by_node_id():
    """`graphs/` ids the node `reset`; `tests/conftest.py` ids the same
    source `reset-service`. Keying on the id would refuse a fully wired
    graph for naming it differently, so the node is resolved by the path it
    runs — the same convention test_episode_boundary_wiring uses."""
    from aisle.harness.validate import behavioral_reset_gaps

    wired = yaml.safe_load((REPO_ROOT / "graphs" / "expert_t1_behavioral.yaml").read_text())
    renamed = []
    for node in wired["nodes"]:
        node = dict(node)
        if node["id"] == "reset":
            node["id"] = "reset-service"
        elif isinstance(node.get("inputs"), dict):
            node["inputs"] = {
                port: (
                    {**raw, "source": raw["source"].replace("reset/", "reset-service/")}
                    if isinstance(raw, dict) and str(raw.get("source", "")).startswith("reset/")
                    else raw.replace("reset/", "reset-service/")
                    if isinstance(raw, str) and raw.startswith("reset/")
                    else raw
                )
                for port, raw in node["inputs"].items()
            }
        renamed.append(node)
    assert behavioral_reset_gaps(renamed) == []


def test_a_malformed_graph_never_raises_out_of_the_capability_check():
    """CON-8: `cli.py` calls `rollout()` unwrapped, so a TypeError here
    would exit on a traceback with NO JSON on stdout — on the graph typo an
    author is likeliest to make. `load_graph` owns the GRAPH_INVALID verdict
    on every shape below; this one only has to not crash (round-2 review)."""
    from aisle.harness.validate import behavioral_reset_gaps

    for shape in (
        [],
        ["not-a-node"],
        [{"id": "reset", "inputs": [{"source": "a/b"}], "outputs": [{"x": 1}]}],
        [{"id": "reset", "inputs": "rgb_overhead", "outputs": "reset_joint_cmd"}],
        [{"id": "reset"}, {"id": "reset", "inputs": None, "outputs": None}],
    ):
        assert isinstance(behavioral_reset_gaps(shape), list), shape


def test_exactly_one_graph_is_behavioral_capable_today():
    """Pins the graph INVENTORY, not the capability check (a weakened check
    is caught by the sibling tests, not by this one): if a second graph
    gains RST-2 wiring, that is a deliberate act and this test should be
    updated to say so."""
    from aisle.harness.validate import behavioral_reset_gaps

    capable = [
        p.stem
        for p in sorted((REPO_ROOT / "graphs").glob("*.yaml"))
        if not behavioral_reset_gaps(yaml.safe_load(p.read_text()).get("nodes") or [])
    ]
    assert capable == ["expert_t1_behavioral"], capable


def test_rollout_refuses_behavioral_before_reserving_any_episodes(tmp_path, monkeypatch):
    """The gate itself, not just the predicate behind it (round-2 review):
    mutating `if reset_mode == "behavioral":` to `if False:` left the whole
    suite green, because every other test called the pure function directly.
    That is the PR #177 lesson repeating — the arithmetic was tested, the
    WIRING was not.

    The teleport arm is the positive control: same graph, same everything,
    and it must get PAST this gate — it stops later, somewhere else, which
    is the point. Without it, a mutation that fires the gate unconditionally
    would still pass."""
    from aisle.harness import rollout as ro

    monkeypatch.setattr(
        ro,
        "run_gates",
        lambda *a, **k: {"ok": True, "sim_engine": "genesis", "sim_backend": "genesis"},
    )

    def run(mode):
        return ro.rollout(
            root=tmp_path,
            graph=REPO_ROOT / "graphs" / "expert_t1.yaml",
            tier="T1",
            episodes=1,
            seeds=[0],
            reset_mode=mode,
            verifier="oracle",
            run_id=f"reset-gate-{mode}",
            branch="b",
            no_idea_gate=True,
            env_baseline="local",
        )

    refused = run("behavioral")
    assert refused["ok"] is False
    assert refused["refused"]["gate"] == "reset_mode"
    entry = refused["refused"]["detail"][0]
    assert entry["code"] == "BEHAVIORAL_RESET_UNSUPPORTED"
    # machine-readable, not only interpolated into the prose (CON-8)
    assert any("rgb_overhead" in m for m in entry["missing"]), entry
    # refused BEFORE anything is written or reserved
    assert not (tmp_path / "runs" / "reset-gate-behavioral").exists()

    control = run("teleport")
    assert control["refused"]["gate"] != "reset_mode", control


def test_work_binding_is_in_executed_graph_and_only_on_trusted_bridge(tmp_path):
    """MON-12/MON-13: a launch's hashed graph binds accounting only to the simulator."""
    from aisle.harness.simulator_work import launch_binding

    out = instrumented_graph(
        REPO_ROOT / "graphs/expert_t0.yaml", REPO_ROOT, tmp_path, work_launch=2
    )
    nodes = yaml.safe_load(out.read_text())["nodes"]
    expected = launch_binding(tmp_path / "simulator-work", run_id=tmp_path.name, launch=2)
    for node in nodes:
        selected = {k: v for k, v in node.get("env", {}).items() if k.startswith("AISLE_SIM_WORK_")}
        assert selected == (expected if node["id"] == "dora-genesis" else {})


def test_authored_work_binding_is_refused(tmp_path):
    """MON-13: participant graph fields cannot redirect trusted accounting writes."""
    graph = REPO_ROOT / "graphs/expert_t0.yaml"
    doc = yaml.safe_load(graph.read_text())
    doc["nodes"][0]["env"]["AISLE_SIM_WORK_PATH"] = "/untrusted/work"
    with pytest.raises(RuntimeError, match="accounting"):
        instrumented_graph(
            graph, REPO_ROOT, tmp_path, graph_snapshot=yaml.safe_dump(doc).encode(), work_launch=0
        )


# -- HAR-1 operator progress ----------------------------------------------------


def test_progress_report_distinguishes_build_from_running_episode():
    """HAR-1 (operator feedback), CON-8 (stdout stays JSON): the periodic
    stderr line names the phase — scene build before the first trace byte,
    the running episode against its wall budget after — plus the last
    verdict and the run deadline, so a long build reads differently from a
    wedged episode."""
    from aisle.harness.rollout import progress_report

    building = progress_report(
        now=100.0,
        started=10.0,
        deadline=1000.0,
        lines=0,
        episodes=2,
        seeds=[0, 1],
        last_line_t=10.0,
        episode_grace_s=660.0,
        traces_size=0,
        last_record=None,
    )
    assert building.startswith("[rollout +1m30s]")
    assert "episode 1/2 (seed 0): building the scene, no traces yet (1m30s)" in building
    assert building.endswith("run deadline in 15m00s")

    running = progress_report(
        now=200.0,
        started=10.0,
        deadline=1000.0,
        lines=1,
        episodes=2,
        seeds=[0, 1],
        last_line_t=150.0,
        episode_grace_s=240.0,
        traces_size=3_100_000,
        last_record={"episode": 0, "seed": 0, "status": "success", "failure": None, "t_end": 20.83},
        relaunches=1,
    )
    assert "episode 2/2 (seed 1) running 50s of 4m00s wall budget, traces 3.1 MB" in running
    assert "last: episode 0 seed 0 success at t=20.8s" in running
    assert "relaunches 1" in running

    failed = progress_report(
        now=200.0,
        started=10.0,
        deadline=1000.0,
        lines=2,
        episodes=2,
        seeds=[0, 1],
        last_line_t=150.0,
        episode_grace_s=240.0,
        traces_size=10,
        last_record={
            "episode": 1,
            "seed": 1,
            "status": "fail",
            "failure": "collision",
            "t_end": 0.3,
        },
    )
    assert "all 2 episodes recorded, waiting for the client to exit" in failed
    assert "fail (collision) at t=0.3s" in failed


def test_progress_interval_env_override():
    """HAR-1: AISLE_ROLLOUT_PROGRESS_S sets the cadence, 0 disables, and a
    malformed value is refused rather than silently muting the report."""
    from aisle.harness.rollout import PROGRESS_INTERVAL_S, progress_interval_s

    assert progress_interval_s({}) == PROGRESS_INTERVAL_S
    assert progress_interval_s({"AISLE_ROLLOUT_PROGRESS_S": "5"}) == 5.0
    assert progress_interval_s({"AISLE_ROLLOUT_PROGRESS_S": "0"}) == 0.0
    with pytest.raises(ValueError, match="AISLE_ROLLOUT_PROGRESS_S"):
        progress_interval_s({"AISLE_ROLLOUT_PROGRESS_S": "soon"})


def test_timing_summary_weights_windows_and_reports_rtf():
    """ADR-67: the manifest's `sim_timing` is the step- and frame-weighted
    aggregate of the bridge's sidecar rows, with the real-time factor as sim
    seconds over the wall seconds of the bridge's ticks. A tick already
    contains the renders it triggered, so they must not be added again (PR
    #594 review); the progress phrase omits what the engine did not report."""
    from aisle.harness.rollout import summarize_timing, timing_phrase

    rows = [
        {
            "engine": "nexus",
            "steps": 100,
            "step_ms_mean": 6.0,
            "step_ms_max": 9.0,
            "frames": 15,
            "tick_ms_mean": 6.3,
            "render_ms_mean": 2.0,
            "gpu_ms_mean": 5.0,
            "sim_window_s": 1.0,
        },
        {
            "engine": "nexus",
            "steps": 100,
            "step_ms_mean": 8.0,
            "step_ms_max": 12.0,
            "frames": 15,
            "tick_ms_mean": 8.6,
            "render_ms_mean": 4.0,
            "gpu_ms_mean": None,
            "sim_window_s": 1.0,
        },
    ]
    summary = summarize_timing(rows)
    assert summary["steps"] == 200 and summary["frames"] == 30
    assert summary["step_ms_mean"] == pytest.approx(7.0)
    assert summary["step_ms_max"] == 12.0
    assert summary["render_ms_mean"] == pytest.approx(3.0)
    assert summary["tick_ms_mean"] == pytest.approx(7.45)
    assert summary["gpu_ms_mean"] == pytest.approx(5.0)  # only the window that reported it
    # 2 sim seconds over 1.49 s of ticks, whose renders are already inside
    assert summary["rtf"] == pytest.approx(2.0 / 1.49, rel=1e-6)
    # an older row with no tick: its renders are outside the step, so they count
    legacy = [{k: v for k, v in rows[0].items() if k != "tick_ms_mean"}]
    assert summarize_timing(legacy)["rtf"] == pytest.approx(1.0 / (0.6 + 0.03), rel=1e-6)
    assert (
        timing_phrase(summary)
        == "physics 7.0 ms/step, tick 7.5 ms, gpu 5.0 ms, render 3.0 ms/frame, rtf 1.34x"
    )
    genesis = summarize_timing(
        [{**rows[1], "engine": "genesis", "frames": 0, "render_ms_mean": None}]
    )
    assert genesis["gpu_ms_mean"] is None and genesis["render_ms_mean"] is None
    assert timing_phrase(genesis) == "physics 8.0 ms/step, tick 8.6 ms, rtf 1.16x"
    assert summarize_timing([]) == {} and timing_phrase({}) == ""
