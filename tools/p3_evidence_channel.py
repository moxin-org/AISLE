#!/usr/bin/env python3
"""File channel that carries the P3 evidence RPC to a participant that only has a shell.

A coding-agent participant cannot be handed a Python object or a pipe. It runs
the fixed helper below, which writes one request file into a channel directory
and waits for the response file. The controller thread here is the only reader:
it passes each request to the arm-bound EvidenceSession, which keeps the
authoritative journal and the call budget outside participant authority
(ADR-p3-codex-participant).
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading

MAX_REQUEST = 4096
# The front end reports a command's output in one protocol line that its reader
# bounds at 64 KiB; JSON escaping can double a response, so stay well under half.
MAX_RESPONSE = 24_000
REFUSED = {"ok": False, "error": "evidence_request_refused"}
_PENDING = object()
_REQUEST = re.compile(r"([a-f0-9]{32})\.request\.json\Z")

# Fixed, stdlib-only, identical for both arms. It learns nothing but the channel path.
HELPER_SOURCE = b'''#!/usr/bin/env python3
"""Usage: evidence.py OPERATION [JSON_ARGUMENTS]. Prints one JSON response."""
import json, os, sys, time, uuid
channel = os.environ.get("P3_EVIDENCE_CHANNEL", "channel")
operation = sys.argv[1] if len(sys.argv) > 1 else ""
try:
    arguments = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
except ValueError:
    print(json.dumps({"ok": False, "error": "evidence_arguments_not_json"}))
    sys.exit(2)
identity = uuid.uuid4().hex
request = {"id": identity, "request": {"operation": operation, "arguments": arguments}}
partial = os.path.join(channel, identity + ".partial")
with open(partial, "x") as stream:
    stream.write(json.dumps(request) + "\\n")
os.rename(partial, os.path.join(channel, identity + ".request.json"))
answer = os.path.join(channel, identity + ".response.json")
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    if os.path.exists(answer):
        with open(answer) as stream:
            text = stream.read()
        if text.endswith("\\n"):
            print(json.dumps(json.loads(text)["response"]))
            sys.exit(0)
    time.sleep(0.05)
print(json.dumps({"ok": False, "error": "evidence_response_timeout"}))
sys.exit(1)
'''


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate request field")
        value[key] = item
    return value


class EvidenceChannel:
    """Serve one participant's channel directory from one EvidenceSession.

    The directory is participant-writable, so nothing in it is trusted: entries
    are opened without following links, must be single-link regular files within
    the size limit, and are each handled once. A malformed request still costs
    one call of the session's budget. A request file that does not yet end in a
    newline is left for a later scan. Once the session's budget is spent or the
    session is closed, further requests are answered with a refusal and nothing
    else. A response that cannot be written (the participant took its name) is
    counted in `dropped`; the call stays spent. A response longer than
    `max_response` bytes is replaced by a refusal that names both sizes, so the
    participant can ask again for less; that call stays spent too and is
    counted in `oversized`. The session's own journal still holds what it
    answered. Exceeding the directory's entry
    budget stops the service; the caller reads why from `error` after leaving.

    The channel bounds entries, not bytes: the directory must sit under the
    participant's own storage limit. Participant and controller share a uid;
    confinement is by sandbox profile.
    """

    def __init__(self, directory, session, *, poll_s=0.02, max_response=MAX_RESPONSE):
        self.directory, self.session, self.poll_s = os.fspath(directory), session, poll_s
        # every call may leave a partial, a request and a response
        self.max_entries = 3 * session.max_calls + 8
        self.max_response, self.oversized = max_response, 0
        self.seen, self.served, self.dropped, self.error = set(), 0, 0, None
        self.stop, self.thread, self.fd = threading.Event(), None, None

    def __enter__(self):
        self.fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.listdir(self.fd):
                raise ValueError("evidence channel must be fresh and empty")
            self.thread = threading.Thread(target=self._serve, name="p3-evidence-channel")
            self.thread.start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        self.stop.set()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join()
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _serve(self):
        try:
            while not self.stop.is_set():
                names = sorted(os.listdir(self.fd))
                if len(names) > self.max_entries:
                    raise ValueError("evidence channel entry budget exhausted")
                for name in names:
                    match = _REQUEST.fullmatch(name)
                    if match and name not in self.seen:
                        request = self._read(match.group(1), name)
                        if request is not _PENDING:
                            self.seen.add(name)
                            self._answer(match.group(1), request)
                self.stop.wait(self.poll_s)
        except Exception as exc:  # the participant must not be able to crash the controller
            self.error = f"{type(exc).__name__}: {exc}"

    def _read(self, identity, name):
        """The request this file carries; None if unacceptable, _PENDING if unfinished."""
        try:
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
            with os.fdopen(handle, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return None
                raw = stream.read(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST:
                return None
            if not raw.endswith(b"\n"):
                return _PENDING
            value = json.loads(raw, object_pairs_hook=_unique)
            if type(value) is not dict or set(value) != {"id", "request"}:
                return None
            return value["request"] if value["id"] == identity else None
        except (OSError, ValueError, RecursionError):
            return None

    @staticmethod
    def _encode(identity, response):
        return json.dumps({"request_id": identity, "response": response}, allow_nan=False) + "\n"

    def _answer(self, identity, request):
        try:
            response = self.session.call(request)
        except ValueError:
            # closed or out of budget: the session has already retained why
            response = dict(REFUSED)
        data = self._encode(identity, response)
        if len(data.encode()) > self.max_response:
            self.oversized += 1
            refusal = dict(
                ok=False,
                error="evidence_response_too_large",
                bytes=len(data.encode()),
                limit=self.max_response,
            )
            data = self._encode(identity, refusal)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        try:
            handle = os.open(f"{identity}.response.json", flags, 0o600, dir_fd=self.fd)
            with os.fdopen(handle, "w") as stream:
                stream.write(data)
        except OSError:
            self.dropped += 1
        else:
            self.served += 1
