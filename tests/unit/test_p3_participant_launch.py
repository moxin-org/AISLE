"""Confined launch of one P3 participant: policy, pinned binary, reserved relay port."""

import hashlib
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import p3_participant_launch  # noqa: E402
from p3_participant_launch import CODEX_VERSION, launch_participant  # noqa: E402

pytestmark = pytest.mark.unit

PROMPT = "Read evidence with `{evidence} OPERATION JSON`, check with `{python} FILE`."


class Reservation:
    def __init__(self, port, log):
        self.port, self.log = port, log

    def __enter__(self):
        self.log.append(("held", self.port))
        return self

    def __exit__(self, *_):
        self.log.append(("released", self.port))

    def record(self):
        return {"port": self.port}


def stand_ins(monkeypatch, *, version=CODEX_VERSION, port=41000, fail=None):
    """Replace the binary probe, audit, wrapper and reservation; keep the real policy compiler.

    `fail` names one step that raises. An unpinned reservation yields `port`;
    a pinned one yields the port it was asked for."""
    seen = dict(log=[], policies=[], calls=[])
    monkeypatch.setattr(p3_participant_launch, "SHELL_EXECUTABLES", ())
    monkeypatch.setattr(p3_participant_launch, "SYSTEM_READ", ())

    def step(name):
        seen["log"].append(name)
        if fail == name:
            raise RuntimeError(f"{name} failed")

    def reserve(**named):
        if "port" in named:
            step("pin")
        return Reservation(named.get("port", port), seen["log"])

    def audit(policy, *, sentinel_homes, widen_probes):
        step("audit")
        seen["policies"].append(policy)
        assert widen_probes and all(home.is_dir() for home in sentinel_homes)
        return {"capability_pass": True}

    def wrap(command, compiled, profile, attestation, *, policy):
        step("wrap")
        assert Path(profile).read_text() == compiled.text and attestation["capability_pass"]
        return ["/adapter", "-f", str(profile), *command]

    def probe(wrapped, env, cwd):
        step("probe")
        return version

    def participant(**options):
        step("participant")
        seen["calls"].append(options)
        return dict(ok=True, stop="agent_done")

    return seen, dict(reserve=reserve, audit=audit, wrap=wrap, participant=participant, probe=probe)


def options(tmp_path, name="a", **changes):
    root = tmp_path.resolve()
    codex = root / "frontend" / "codex"
    if not codex.exists():
        codex.parent.mkdir()
        codex.write_bytes(b"#!/bin/sh\n")
        codex.chmod(0o755)
        (root / "bundle").mkdir()
    work = root / f"work-{name}"
    work.mkdir()
    return {
        **dict(
            work=work,
            private=root / f"private-{name}",
            bundle=root / "bundle",
            arm="trace",
            session_id=f"session-{name}",
            scratch=root / f"scratch-{name}",
            launch=root / f"launch-{name}",
            codex=codex,
            codex_sha256=hashlib.sha256(codex.read_bytes()).hexdigest(),
            upstream="http://127.0.0.1:18080/v1",
            prompt=PROMPT,
            model="local-model",
            token_ceiling=1000,
            wall_s=60,
            tool_ceiling=8,
            evidence_calls=8,
        ),
        **changes,
    }


def retained(chosen):
    return json.loads((chosen["launch"] / "launch.json").read_text())


def test_launch_confines_the_front_end_to_the_reserved_relay_port(tmp_path, monkeypatch):
    """TRT-5, MON-8: the profile's one network grant is the port the relay is pinned to."""
    seen, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path)
    result = launch_participant(**chosen, **seams)
    assert result == dict(ok=True, stop="agent_done")
    (policy,), (call,) = seen["policies"], seen["calls"]
    assert policy.network_policy == "loopback" and policy.loopback_port == 41000
    assert call["binding"] == {
        "base_url": "http://127.0.0.1:18080/v1",
        "requires_openai_auth": False,
        "relay_port": 41000,
    }
    assert 'remote tcp "localhost:41000"' in (chosen["launch"] / "profile.sb").read_text()
    assert call["reservation"].port == 41000
    assert call["argv"][:3] == ["/adapter", "-f", str(chosen["launch"] / "profile.sb")]
    assert call["argv"][3:] == [str(chosen["codex"]), "app-server"]


def test_the_relay_port_is_released_for_the_audit_then_held_for_the_participant(
    tmp_path, monkeypatch
):
    """TRT-5: the audit runs with the port free; the same port is then held to the end."""
    seen, seams = stand_ins(monkeypatch, port=41234)
    launch_participant(**options(tmp_path), **seams)
    assert seen["log"] == [
        ("held", 41234),
        ("released", 41234),
        "audit",
        "wrap",
        "probe",
        "pin",
        ("held", 41234),
        "participant",
        ("released", 41234),
    ]
    call = seen["calls"][0]
    assert seen["policies"][0].loopback_port == 41234 == call["binding"]["relay_port"]
    assert call["reservation"].port == 41234


def test_the_policy_hides_controller_records_and_grants_only_session_output(tmp_path, monkeypatch):
    """TRT-5, TRT-7: launch records and evidence are hidden; writes go to work and home."""
    seen, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path)
    launch_participant(**chosen, **seams)
    policy = seen["policies"][0]
    assert set(policy.hidden_roots) == {chosen["launch"], chosen["bundle"]}
    assert policy.output_roots == (chosen["work"], chosen["scratch"] / "home")
    assert policy.visible_roots == (chosen["scratch"] / "visible",)
    assert policy.allowed_executables[0] == chosen["codex"]


def test_both_arms_get_the_same_prompt_policy_shape_and_record(tmp_path, monkeypatch):
    """TRT-10: apart from the arm handed to the evidence session, the arms are launched alike."""
    seen, seams = stand_ins(monkeypatch)
    for name, arm in (("a", "trace"), ("b", "history")):
        launch_participant(**options(tmp_path, name, arm=arm, session_id="s"), **seams)
    first, second = seen["calls"]
    assert first["prompt"] == second["prompt"] and "{evidence}" not in first["prompt"]
    assert " evidence.py OPERATION JSON" in first["prompt"] and "{python}" not in first["prompt"]
    interpreter = first["prompt"].split(" evidence.py")[0].split("`")[-1]
    assert f"check with `{interpreter} FILE`" in first["prompt"]
    assert (first["arm"], second["arm"]) == ("trace", "history")
    texts = []
    for name in "ab":
        launch = tmp_path / f"launch-{name}"
        text = "".join(
            (launch / f).read_text() for f in ("launch.json", "policy.json", "profile.sb")
        )
        assert "trace" not in text and "history" not in text
        texts.append(text.replace(f"-{name}", "-N"))
    # the same launch apart from the per-session directory names and the environment's home
    records = [json.loads((tmp_path / f"launch-{n}/launch.json").read_text()) for n in "ab"]
    same = set(records[0]) - {"environment_sha256", "policy_id", "profile_sha256"}
    assert {k: records[0][k] for k in same} == {k: records[1][k] for k in same}
    assert set(records[0]) == set(records[1])


@pytest.mark.parametrize("field", ["session_id", "scratch", "launch", "private"])
def test_an_arm_name_in_a_path_or_identity_is_refused(tmp_path, monkeypatch, field):
    """TRT-10: nothing the participant can see may name its arm."""
    seen, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path)
    chosen[field] = "history-1" if field == "session_id" else tmp_path.resolve() / "trace-x"
    with pytest.raises(ValueError, match="names an arm"):
        launch_participant(**chosen, **seams)
    assert seen["calls"] == [] and not chosen["launch"].exists()


def test_launch_record_binds_the_front_end_profile_and_environment(tmp_path, monkeypatch):
    """TRT-7, CON-5: the retained launch names the binary, profile, environment and reservation."""
    _, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path)
    launch_participant(**chosen, **seams)
    record = retained(chosen)
    assert record["launched"] and record["error"] is None and record["measured_session"] is False
    assert record["frontend"] == dict(version=CODEX_VERSION, sha256=chosen["codex_sha256"])
    assert record["reservation"] == {"port": 41000}
    assert record["participant_ok"] is True and record["stop"] == "agent_done"
    for key in ("profile_sha256", "policy_id", "environment_sha256", "interpreter_sha256"):
        assert len(record[key]) == 64
    for name in ("policy.json", "environment.json", "attestation.json", "profile.sb"):
        assert (chosen["launch"] / name).is_file()


@pytest.mark.parametrize(
    "change, message",
    [
        (dict(codex_sha256="0" * 63 + "G"), "binary hash"),
        (dict(arm="control"), "invalid arm"),
        (dict(session_id="a/b"), "session identity"),
        (dict(prompt="no helper named, {python}"), "exactly once each"),
        (dict(prompt="{evidence} and {evidence} {python}"), "exactly once each"),
        (dict(prompt="{evidence} without an interpreter"), "exactly once each"),
        (dict(upstream="https://example.com/v1"), "local provider"),
        (dict(upstream="http://127.0.0.1/v1"), "local provider"),
        (dict(upstream="http://127.0.0.1:0/v1"), "local provider"),
        (dict(upstream="http://127.0.0.1:99999/v1"), "local provider"),
        (dict(upstream="http://u:p@127.0.0.1:18080/v1"), "local provider"),
        (dict(upstream="http://127.0.0.1:18080/v1?x=1"), "local provider"),
    ],
)
def test_malformed_arguments_are_refused_before_anything_is_created(
    tmp_path, monkeypatch, change, message
):
    """TRT-5, TRT-7: a malformed binding creates no directory and starts no participant."""
    seen, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path, **change)
    with pytest.raises(ValueError, match=message):
        launch_participant(**chosen, **seams)
    assert seen["log"] == [] and not chosen["launch"].exists() and not chosen["scratch"].exists()


@pytest.mark.parametrize(
    "change, message",
    [
        (dict(codex_sha256="0" * 64), "pinned hash"),
        (dict(upstream="http://127.0.0.1:41000/v1"), "differ from the provider port"),
    ],
)
def test_a_refused_admission_is_recorded_and_starts_no_participant(
    tmp_path, monkeypatch, change, message
):
    """TRT-5, TRT-7: a wrong binary or a relay port equal to the provider's is retained."""
    seen, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path, **change)
    with pytest.raises(ValueError, match=message):
        launch_participant(**chosen, **seams)
    record = retained(chosen)
    assert seen["calls"] == [] and record["launched"] is False and message in record["error"]


@pytest.mark.parametrize("step", ["audit", "wrap", "probe", "pin", "participant"])
def test_a_failure_at_any_step_leaves_one_record_and_no_held_port(tmp_path, monkeypatch, step):
    """TRT-5, HAR-4: every failing step is retained once and the relay port is not left held."""
    seen, seams = stand_ins(monkeypatch, fail=step)
    chosen = options(tmp_path)
    with pytest.raises(RuntimeError, match=f"{step} failed"):
        launch_participant(**chosen, **seams)
    record = retained(chosen)
    assert f"{step} failed" in record["error"] and "participant_ok" not in record
    assert record["launched"] is (step == "participant")
    held = [e for e in seen["log"] if isinstance(e, tuple)]
    assert len(held) % 2 == 0 and held[-1][0] == "released"
    assert seen["calls"] == []


def test_an_interrupt_is_recorded_and_re_raised(tmp_path, monkeypatch):
    """HAR-4: an operator interrupt during the participant still leaves the launch record."""
    seen, seams = stand_ins(monkeypatch)

    def interrupted(**options):
        raise KeyboardInterrupt

    chosen = options(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        launch_participant(**chosen, **{**seams, "participant": interrupted})
    assert "KeyboardInterrupt" in retained(chosen)["error"] and seen["log"][-1][0] == "released"


def test_a_failed_participant_is_returned_and_distinguished_in_the_record(tmp_path, monkeypatch):
    """HAR-4: a session that ran and failed is a result, not a launch error."""
    _, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path)
    failed = dict(ok=False, stop="wall_deadline")
    result = launch_participant(**chosen, **{**seams, "participant": lambda **_: failed})
    record = retained(chosen)
    assert result is failed and record["launched"] is True and record["error"] is None
    assert record["participant_ok"] is False and record["stop"] == "wall_deadline"


def test_files_left_in_the_work_directory_by_admission_refuse_the_launch(tmp_path, monkeypatch):
    """TRT-7: the participant starts in the empty directory the controller prepared."""
    seen, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path)

    def littering(policy, **named):
        (chosen["work"] / "sentinel").write_text("left behind")
        return {"capability_pass": True}

    with pytest.raises(ValueError, match="left files"):
        launch_participant(**chosen, **{**seams, "audit": littering})
    assert seen["calls"] == []


def test_caller_hidden_roots_are_added_once(tmp_path, monkeypatch):
    """TRT-5: the caller may hide more, and the launch records stay hidden."""
    seen, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path)
    extra = tmp_path.resolve() / "repo"
    extra.mkdir()
    launch_participant(**chosen, hidden_roots=[extra, chosen["bundle"]], **seams)
    assert seen["policies"][0].hidden_roots == (extra, chosen["bundle"], chosen["launch"])


def test_the_launch_fits_the_session_orchestrators_participant_seam(tmp_path, monkeypatch):
    """HAR-4: bound with its fixed arguments, the launch is called exactly as run_session calls."""
    import functools
    import inspect

    from p3_session import run_session

    chosen = options(tmp_path)
    session_passes = {"work", "private", "bundle", "arm", "session_id"}
    bound = functools.partial(
        launch_participant, **{k: v for k, v in chosen.items() if k not in session_passes}
    )
    required = {
        name
        for name, parameter in inspect.signature(bound).parameters.items()
        if parameter.default is inspect.Parameter.empty
    }
    assert required == session_passes
    assert "participant" in inspect.signature(run_session).parameters


@pytest.mark.skipif(sys.platform != "darwin", reason="the default grants are macOS paths")
def test_the_default_grants_compile_on_this_host(tmp_path, monkeypatch):
    """TRT-5: the real read roots and shell executables form a valid policy."""
    seen, seams = stand_ins(monkeypatch)
    monkeypatch.undo()
    chosen = options(tmp_path)
    launch_participant(**chosen, **seams)
    policy = seen["policies"][0]
    assert Path("/bin/zsh") in policy.allowed_executables
    assert chosen["codex"] in policy.runtime_read_roots
    assert Path("/private/etc") not in policy.runtime_read_roots


def test_an_unsupported_front_end_revision_is_refused_and_recorded(tmp_path, monkeypatch):
    """TRT-7: only the qualified revision runs; the refusal is retained."""
    seen, seams = stand_ins(monkeypatch, version="codex-cli 0.173.0")
    chosen = options(tmp_path)
    with pytest.raises(ValueError, match="unsupported front-end revision"):
        launch_participant(**chosen, **seams)
    record = retained(chosen)
    assert seen["calls"] == [] and record["launched"] is False
    assert record["frontend"]["version"] == "codex-cli 0.173.0"
    assert "unsupported front-end revision" in record["error"]


def test_launch_directories_must_be_new_canonical_and_separate(tmp_path, monkeypatch):
    """TRT-7, HAR-4: existing, redirected or nested launch directories are refused."""
    seen, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path)
    chosen["launch"].mkdir()
    with pytest.raises(ValueError, match="launch directory must be new"):
        launch_participant(**chosen, **seams)
    nested = options(tmp_path, "n")
    nested["scratch"] = nested["work"] / "scratch"
    with pytest.raises(ValueError, match="overlap"):
        launch_participant(**nested, **seams)
    linked = options(tmp_path, "l")
    (tmp_path / "link").symlink_to(tmp_path)
    linked["launch"] = tmp_path / "link" / "launch-l"
    with pytest.raises(ValueError, match="canonical"):
        launch_participant(**linked, **seams)
    assert seen["calls"] == []


def test_the_draft_prompt_fits_the_launch_and_names_no_arm():
    """TRT-10: one prompt for both arms; it names the helper once and neither arm."""
    text = (Path(p3_participant_launch.__file__).parent / "p3_participant_prompt.txt").read_text()
    assert text.count("{evidence}") == 1 and text.count("{python}") == 1
    assert len(text.encode()) <= 32768 - 1024
    # `history` appears only as the name of an evidence operation, offered to both arms
    assert not re.search(r"\b(arms?|trace|treatment)\b", text.lower())


def arguments(tmp_path, **changes):
    root = tmp_path.resolve()
    (root / "bundle").mkdir(exist_ok=True)
    codex = root / "codex"
    codex.write_bytes(b"#!/bin/sh\n")
    chosen = {
        "--out": root / "out",
        "--bundle": root / "bundle",
        "--arm": "history",
        "--session-id": "s1",
        "--codex": codex,
        "--codex-sha256": "0" * 64,
        "--upstream": "http://127.0.0.1:18080/v1",
        "--model": "local-model",
        **changes,
    }
    return [str(item) for pair in chosen.items() for item in pair]


def test_the_command_line_launches_one_participant_and_reports_json(tmp_path, monkeypatch, capsys):
    """CON-8, HAR-4: JSON on stdout, exit 0 iff the participant reported ok; planned defaults."""
    calls = []

    def launch(**options):
        calls.append(options)
        return dict(ok=True, stop="agent_done", error=None, worker_sha256="a" * 64)

    monkeypatch.setattr(p3_participant_launch, "launch_participant", launch)
    assert p3_participant_launch.main(arguments(tmp_path)) == 0
    report = json.loads(capsys.readouterr().out)
    out = tmp_path.resolve() / "out"
    assert report == dict(
        ok=True,
        stop="agent_done",
        error=None,
        worker_sha256="a" * 64,
        session_id="s1",
        measured_session=False,
        out=str(out),
    )
    (call,) = calls
    assert (call["work"], call["private"]) == (out / "work", out / "private")
    assert (call["scratch"], call["launch"]) == (out / "scratch", out / "launch")
    assert call["work"].is_dir() and not any(call["work"].iterdir())
    assert call["arm"] == "history" and call["hidden_roots"] == []
    assert call["prompt"] == p3_participant_launch.DEFAULT_PROMPT.read_text()
    assert (call["token_ceiling"], call["wall_s"]) == (400_000, 4500)
    assert (call["tool_ceiling"], call["evidence_calls"]) == (200, 32)


def test_the_command_line_exits_nonzero_for_a_failed_or_refused_participant(
    tmp_path, monkeypatch, capsys
):
    """CON-8: a failed session and a refused launch both exit 1 with the reason in the JSON."""
    failed = dict(ok=False, stop="wall_deadline", error="TimeoutError: ")
    monkeypatch.setattr(p3_participant_launch, "launch_participant", lambda **_: failed)
    assert p3_participant_launch.main(arguments(tmp_path)) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False and report["stop"] == "wall_deadline"

    def refuse(**_):
        raise ValueError("front-end binary differs from the pinned hash")

    monkeypatch.setattr(p3_participant_launch, "launch_participant", refuse)
    again = arguments(tmp_path, **{"--out": tmp_path.resolve() / "second"})
    assert p3_participant_launch.main(again) == 1
    assert "pinned hash" in json.loads(capsys.readouterr().out)["error"]


def test_the_command_line_refuses_an_existing_output_directory(tmp_path, monkeypatch, capsys):
    """HAR-4: an earlier participant's directory is never reused."""
    called = []
    monkeypatch.setattr(p3_participant_launch, "launch_participant", called.append)
    (tmp_path / "out").mkdir()
    assert p3_participant_launch.main(arguments(tmp_path)) == 1
    assert "FileExistsError" in json.loads(capsys.readouterr().out)["error"] and called == []


def test_the_command_line_reaches_the_real_launch_checks(tmp_path, capsys):
    """TRT-7: through the command line a wrong binary hash is refused by the launch itself."""
    assert p3_participant_launch.main(arguments(tmp_path)) == 1
    report = json.loads(capsys.readouterr().out)
    assert "pinned hash" in report["error"]
    assert json.loads((tmp_path / "out/launch/launch.json").read_text())["launched"] is False
