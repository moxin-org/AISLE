#!/usr/bin/env python3
"""One P3 participant on the admitted app-server path: evidence in, worker source out.

This is the participant half of a P3 session (ADR-p3-codex-participant). It
calls the arm-agnostic provider runner directly and edits none of the matched
sources. It does not confine the front end or provision credentials: the caller
supplies an already wrapped command and a declared environment. Running it with
a real front end or provider needs the owner's authorization; the tests use a
scripted app server and no upstream.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p3_evidence import digest  # noqa: E402
from p3_evidence_channel import HELPER_SOURCE, EvidenceChannel  # noqa: E402
from p3_isolated_mock import capture_generated_source  # noqa: E402
from p3_mock_session import EvidenceSession  # noqa: E402

from aisle.harness.frontend_dispatch import DispatchBudget  # noqa: E402
from aisle.harness.p3_task_boundary import write_once  # noqa: E402
from aisle.harness.provider_runner import run_provider_app_server  # noqa: E402

MAX_PROMPT = 32768
MAX_WALL_S = 9000  # the draft's 2.5 hours including acceptance
MAX_TOKENS = 400_000  # the draft's per-session ceiling
MAX_WORK_BYTES = 64 * 1024 * 1024
#: thread parameters this adapter fixes; a caller may not restate them
FIXED_THREAD = ("cwd", "ephemeral", "model", "approvalPolicy", "sandbox", "dynamicTools")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _no_dynamic_tools(call, source):
    raise ValueError("the P3 participant has no controller tools")


def _work_bytes(work):
    def refuse(error):
        raise error

    total = 0
    for root, _, names in os.walk(work, onerror=refuse):
        for name in names:
            total += os.lstat(os.path.join(root, name)).st_size
    return total


def _stop(error):
    if error is None:
        return "agent_done"
    if not isinstance(error, Exception):
        return "interrupted"
    # the relay reports its own deadline by exception name only
    if isinstance(error, TimeoutError) or "relay failed: TimeoutError" in str(error):
        return "wall_deadline"
    if "token budget exhausted" in str(error):
        return "token_budget"
    return "failure"


def _validate(work, private, bundle, arm, session_id, prompt, model, ceilings, thread):
    token_ceiling, wall_s, tool_ceiling, evidence_calls = ceilings
    _require(
        work.resolve() == work and work.is_dir() and not any(work.iterdir()),
        "participant work directory must be canonical, fresh and empty",
    )
    _require(
        private.is_absolute()
        and private.parent.resolve() / private.name == private
        and not private.exists()
        and not private.is_symlink(),
        "controller directory must be a fresh canonical path",
    )
    _require(
        not any(
            a.is_relative_to(b) or b.is_relative_to(a)
            for a, b in ((work, private), (work, bundle.resolve()), (private, bundle.resolve()))
        ),
        "participant, controller and evidence directories must be separate",
    )
    _require(
        arm in ("history", "trace")
        and type(session_id) is str
        and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", session_id) is not None,
        "invalid session binding",
    )
    _require(
        type(prompt) is str and 0 < len(prompt.encode()) <= MAX_PROMPT, "invalid participant prompt"
    )
    _require(type(model) is str and 0 < len(model) <= 128, "invalid participant model")
    _require(
        type(token_ceiling) is int and 0 < token_ceiling <= MAX_TOKENS, "invalid token ceiling"
    )
    _require(
        type(wall_s) in (int, float) and 0 < wall_s <= MAX_WALL_S, "invalid participant deadline"
    )
    _require(type(tool_ceiling) is int and tool_ceiling > 0, "invalid tool ceiling")
    _require(
        type(evidence_calls) is int and 0 < evidence_calls <= 100, "invalid evidence call budget"
    )
    _require(not set(thread) & set(FIXED_THREAD), "thread parameters restate a fixed binding")


def _after(record, work, error, service, dispatch, session):
    """Everything read once the front end is gone; each step may fail without losing the rest."""
    problems = []
    record.update(
        stop=_stop(error), error=None if error is None else f"{type(error).__name__}: {error}"
    )
    if service is not None:
        record["channel"] = dict(served=service.served, dropped=service.dropped)
        if service.error is not None:
            problems.append("evidence channel: " + service.error)
    try:
        if dispatch is not None:
            record["dispatch"] = dispatch.reference()
    except Exception as exc:
        problems.append(f"dispatch record: {exc}")
    source = None
    try:
        # The front end's process group has been killed. A descendant that left the
        # group could still write here: preventing that is the confinement's job.
        source = capture_generated_source(work)
        record.update(worker_sha256=_sha(source), worker_bytes=len(source))
    except Exception as exc:
        record["worker_error"] = str(exc)
    try:
        record["helper_intact"] = (work / "evidence.py").read_bytes() == HELPER_SOURCE
        record["work_bytes"] = _work_bytes(work)
        if record["work_bytes"] > MAX_WORK_BYTES:
            problems.append("work directory exceeds its storage bound")
    except Exception as exc:
        problems.append(f"work directory unreadable: {type(exc).__name__}")
    try:
        if session is not None:
            session.close()
            record["evidence"] = dict(
                calls=session.calls, refused=session.refused, budget_stopped=session.budget_stopped
            )
    except Exception as exc:
        problems.append(f"evidence record: {exc}")
    record["problems"] = problems
    record["ok"] = error is None and source is not None and not problems


def run_participant(
    *,
    argv,
    env,
    work,
    private,
    binding,
    bundle,
    arm,
    session_id,
    prompt,
    model,
    token_ceiling,
    wall_s,
    tool_ceiling,
    evidence_calls,
    approval="never",
    thread=None,
    reservation=None,
    run=run_provider_app_server,
):
    """Run one participant and return its private record; a failed session is not raised.

    `work` is the participant's fresh directory: it receives the fixed helper
    and the channel, and `worker.py` is captured from it afterwards. `private`
    is a fresh controller directory outside `work` for every retained record.
    The arms differ only in `arm`, which the evidence session alone reads; the
    caller must not put the arm in any path or identity it passes here.

    Invalid bindings raise before anything is created. After that every outcome
    is written to `private/participant.json`; only an interrupt is re-raised,
    after the record is written.
    """
    work, private, bundle, thread = Path(work), Path(private), Path(bundle), dict(thread or {})
    ceilings = (token_ceiling, wall_s, tool_ceiling, evidence_calls)
    _validate(work, private, bundle, arm, session_id, prompt, model, ceilings, thread)
    private.mkdir(mode=0o700)
    record = dict(
        schema_version="aisle.p3-participant.v1",
        session_id=session_id,
        arm=arm,
        ok=False,
        stop=None,
        error=None,
        model=model,
        prompt_sha256=_sha(prompt.encode()),
        helper_sha256=_sha(HELPER_SOURCE),
        budgets=dict(
            token_ceiling=token_ceiling,
            wall_s=wall_s,
            tool_ceiling=tool_ceiling,
            evidence_calls=evidence_calls,
        ),
        worker_sha256=None,
        measured_session=False,
    )
    references, frontend, error = {}, None, None
    session = dispatch = service = None
    try:
        with (work / "evidence.py").open("xb") as stream:
            stream.write(HELPER_SOURCE)
        (work / "evidence.py").chmod(0o444)
        (work / "channel").mkdir()
        session = EvidenceSession(
            bundle=bundle,
            manifest_sha256=digest(bundle / "manifest.json"),
            arm=arm,
            session_id=session_id,
            output=private / "evidence",
            max_calls=evidence_calls,
        )
        with (
            DispatchBudget(
                private / "dispatch", session_id=session_id, ceiling=tool_ceiling
            ) as dispatch,
            EvidenceChannel(work / "channel", session) as service,
        ):
            frontend = run(
                binding=binding,
                dispatch=dispatch,
                delegated_tools=set(),
                provider_output=private / "provider",
                references=references,
                argv=list(argv),
                timeout_s=wall_s,
                reservation=reservation,
                cwd=work,
                env=dict(env),
                output=private / "protocol",
                thread_params={
                    **thread,
                    "cwd": str(work),
                    "ephemeral": True,
                    "model": model,
                    "approvalPolicy": approval,
                    "sandbox": "danger-full-access",
                    "dynamicTools": [],
                },
                input_items=[{"type": "text", "text": prompt, "text_elements": []}],
                handle_call=_no_dynamic_tools,
                token_ceiling=token_ceiling,
                on_reference=lambda reference: references.update(protocol=reference),
            )
    except BaseException as exc:  # retained below; only an interrupt is raised again
        error = exc
    _after(record, work, error, service, dispatch, session)
    record.update(frontend=frontend if isinstance(frontend, dict) else None, references=references)
    try:
        text = json.dumps(record, allow_nan=False)
    except (TypeError, ValueError):
        record.update(frontend=None, references={}, ok=False)
        record["problems"].append("front-end record was not retainable")
        text = json.dumps(record, allow_nan=False)
    write_once(private / "participant.json", text + "\n")
    if error is not None and not isinstance(error, Exception):
        raise error
    return record
