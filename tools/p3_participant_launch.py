#!/usr/bin/env python3
"""Confine and launch one P3 participant on the pinned Codex app server.

The launch step of ADR-p3-codex-participant for a locally hosted provider. It
compiles a default-deny macOS profile whose only network grant is the relay
port, audits that exact profile, holds the port on every host address
(ADR-69), wraps the pinned binary and hands the wrapped command to
`run_participant`. No credential is provisioned: the upstream is a loopback
server the operator started. Nothing here edits a matched source.

Running it executes the real front end, so it needs the owner's authorization;
the tests replace the binary probe, the audit, the wrapper and the reservation.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p3_evidence import digest  # noqa: E402
from p3_participant import run_participant  # noqa: E402

from aisle.harness.matched_runtime import worker_interpreter  # noqa: E402
from aisle.harness.p3_task_boundary import write_once  # noqa: E402
from aisle.harness.relay_reservation import reserve_relay_port  # noqa: E402
from aisle.harness.treatment_ambient import build_declared_environment  # noqa: E402
from aisle.harness.treatment_confinement import (  # noqa: E402
    MacOSPolicy,
    compile_macos_profile,
    run_macos_capability_audit,
    wrap_verified_command,
)

CODEX_VERSION = "codex-cli 0.153.4"
ARMS = ("history", "trace")
#: the prompt names the helper invocation through this token, so both arms get
#: the same text and neither needs a `python3` on a search path
HELPER_TOKEN = "{evidence}"
#: what the front end and its shell tool read besides their own files
SYSTEM_READ = tuple(Path(p) for p in ("/System", "/usr/lib", "/usr/share", "/bin", "/usr/bin"))
#: the only programs the front end may start besides itself and the helper's
#: interpreter: shells and plain file tools, all confined to the same write roots
SHELL_EXECUTABLES = tuple(
    Path(p)
    for p in (
        "/bin/zsh",
        "/bin/bash",
        "/bin/sh",
        "/bin/cat",
        "/bin/ls",
        "/bin/cp",
        "/bin/mv",
        "/bin/rm",
        "/bin/mkdir",
        "/usr/bin/sed",
        "/usr/bin/grep",
        "/usr/bin/head",
        "/usr/bin/tail",
        "/usr/bin/wc",
        "/usr/bin/diff",
    )
)
_HASH = re.compile(r"[0-9a-f]{64}")
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _probe_version(wrapped, env, cwd):
    done = subprocess.run(
        [*wrapped, "--version"], env=env, cwd=cwd, capture_output=True, text=True, timeout=30
    )
    return done.stdout.strip() if done.returncode == 0 else f"exit {done.returncode}"


def _upstream_port(upstream):
    try:
        url = urlsplit(upstream)
        port = url.port
    except (ValueError, AttributeError, TypeError):
        url = port = None
    _require(
        url is not None
        and url.scheme == "http"
        and url.hostname == "127.0.0.1"
        and url.netloc == f"127.0.0.1:{port}"
        and type(port) is int
        and 0 < port < 65536
        and url.path == "/v1"
        and not url.query
        and not url.fragment,
        "the local provider must be http://127.0.0.1:<port>/v1",
    )
    return port


def _validate(codex, codex_sha256, work, private, bundle, scratch, launch, arm, session_id, prompt):
    _require(
        type(codex_sha256) is str and _HASH.fullmatch(codex_sha256),
        "invalid front-end binary hash",
    )
    _require(codex.is_absolute() and codex.resolve() == codex, "front-end path must be canonical")
    _require(arm in ARMS, "invalid arm")
    _require(type(session_id) is str and _SESSION.fullmatch(session_id), "invalid session identity")
    _require(
        work.is_dir() and work.resolve() == work and not any(work.iterdir()),
        "work must be an empty canonical directory",
    )
    for name, path in (("private", private), ("scratch", scratch), ("launch", launch)):
        _require(
            path.parent.is_dir() and path.parent.resolve() / path.name == path,
            f"{name} directory must be canonical",
        )
        _require(not path.exists() and not path.is_symlink(), f"{name} directory must be new")
    roots = (work, private, bundle, scratch, launch)
    _require(
        not any(
            a == b or a.is_relative_to(b) or b.is_relative_to(a)
            for i, a in enumerate(roots)
            for b in roots[i + 1 :]
        ),
        "launch directories overlap",
    )
    # the arms must be indistinguishable to the participant apart from its evidence grant
    _require(
        not any(name in str(value) for name in ARMS for value in (*roots, session_id)),
        "a path or identity names an arm",
    )
    _require(
        type(prompt) is str and prompt.count(HELPER_TOKEN) == 1,
        "the prompt must name the evidence helper exactly once",
    )


def launch_participant(
    *,
    work,
    private,
    bundle,
    arm,
    session_id,
    scratch,
    launch,
    codex,
    codex_sha256,
    upstream,
    prompt,
    model,
    token_ceiling,
    wall_s,
    tool_ceiling,
    evidence_calls,
    hidden_roots=(),
    participant=run_participant,
    audit=run_macos_capability_audit,
    wrap=wrap_verified_command,
    reserve=reserve_relay_port,
    probe=_probe_version,
):
    """Run one confined participant and return its record.

    `scratch` (new) receives the front end's private home and an empty visible
    directory; `launch` (new, hidden from the front end) receives the profile,
    attestation and `launch.json`. `work`, `private`, `bundle`, `arm` and
    `session_id` are what `run_session` passes its participant.

    Malformed arguments raise before anything is created. After that every
    outcome, including a refusal, leaves one `launch.json`; `launched` says the
    participant was started and `participant_ok` what it reported. Launches
    must not overlap: the relay port is released for the audit and taken again,
    and a port lost in between refuses the launch.
    """
    work, private, bundle = Path(work), Path(private), Path(bundle)
    scratch, launch, codex = Path(scratch), Path(launch), Path(codex)
    _validate(codex, codex_sha256, work, private, bundle, scratch, launch, arm, session_id, prompt)
    upstream_port = _upstream_port(upstream)
    launch.mkdir(mode=0o700)
    record = dict(
        schema_version="aisle.p3-participant-launch.v1",
        session_id=session_id,
        launched=False,
        error=None,
        frontend=dict(version=None, sha256=codex_sha256),
        measured_session=False,
    )
    try:
        scratch.mkdir(mode=0o700)
        home, visible = scratch / "home", scratch / "visible"
        home.mkdir()
        visible.mkdir()
        _require(digest(codex) == codex_sha256, "front-end binary differs from the pinned hash")
        python, runtime = worker_interpreter(), Path(sys.base_prefix).resolve()
        _require(python.is_relative_to(runtime), "the helper interpreter is outside its runtime")
        read_roots = (runtime, codex, *SYSTEM_READ)
        # `private` cannot be declared hidden (it does not exist yet), so it
        # must at least lie outside everything the front end may read
        _require(
            not any(p.is_relative_to(r) for p in (private, launch, bundle) for r in read_roots),
            "a controller directory lies inside a readable root",
        )
        environment, environment_record = build_declared_environment(
            home, source_env={"PATH": "/usr/bin:/bin"}
        )
        with reserve() as chosen:
            port = chosen.port
        _require(port != upstream_port, "the relay port must differ from the provider port")
        policy = MacOSPolicy(
            visible_roots=(visible,),
            output_roots=(work, home),
            runtime_read_roots=read_roots,
            allowed_executables=(codex, python, *SHELL_EXECUTABLES),
            hidden_roots=tuple(dict.fromkeys([*map(Path, hidden_roots), launch, bundle])),
            network_policy="loopback",
            loopback_port=port,
        )
        compiled = compile_macos_profile(policy)
        profile = launch / "profile.sb"
        profile.write_text(compiled.text)
        write_once(launch / "policy.json", json.dumps(policy.canonical_dict(), indent=1) + "\n")
        write_once(launch / "environment.json", json.dumps(environment_record, indent=1) + "\n")
        attestation = audit(policy, sentinel_homes=(visible, home, launch), widen_probes=True)
        write_once(launch / "attestation.json", json.dumps(attestation, indent=1) + "\n")
        wrapped = wrap([str(codex)], compiled, profile, attestation, policy=policy)
        version = probe(wrapped, environment, str(work))
        record["frontend"]["version"] = version
        _require(version == CODEX_VERSION, "unsupported front-end revision")
        _require(not any(work.iterdir()), "the audit left files in the work directory")
        _require(digest(codex) == codex_sha256, "front-end binary changed during admission")
        resolved = prompt.replace(HELPER_TOKEN, f"{shlex.quote(str(python))} evidence.py")
        record.update(
            profile_sha256=compiled.sha256,
            policy_id=compiled.policy_id,
            environment_sha256=environment_record["environment_sha256"],
            interpreter_sha256=digest(python),
        )
        with reserve(port=port) as reservation:
            record.update(reservation=reservation.record(), launched=True)
            result = participant(
                argv=[*wrapped, "app-server"],
                env=environment,
                work=work,
                private=private,
                binding={"base_url": upstream, "requires_openai_auth": False, "relay_port": port},
                bundle=bundle,
                arm=arm,
                session_id=session_id,
                prompt=resolved,
                model=model,
                token_ceiling=token_ceiling,
                wall_s=wall_s,
                tool_ceiling=tool_ceiling,
                evidence_calls=evidence_calls,
                reservation=reservation,
            )
        _require(type(result) is dict, "the participant returned no record")
        record.update(participant_ok=result.get("ok") is True, stop=result.get("stop"))
        return result
    except BaseException as error:
        record["error"] = f"{type(error).__name__}: {error}"[:500]
        raise
    finally:
        write_once(launch / "launch.json", json.dumps(record, indent=1, default=str) + "\n")
