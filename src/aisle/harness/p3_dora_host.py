"""Private, deadline-bounded IPC between the P3 controller and trusted Dora host.

The controller retains ownership of its separately confined worker. A blocked
Node callback therefore cannot prevent its caller from timing out and reaping
that worker. The caller must also own and clean up the Dora graph process.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import re
import socket
import time
from pathlib import Path

from aisle.harness.p3_task_boundary import _identifier, _require, write_once

MAX_FRAME = 32768
# Startup (graph launch, simulator build, first reset) has its own bound. The
# active bound starts only when the first task event exists (ADR-p3-chain-deadlines).
MAX_STARTUP_S = 600
MAX_ACTIVE_S = 300
# The controller owns both deadlines. The host waits this much longer on each, so a
# controller that timed out can still deliver its close and get it acknowledged.
CLOSE_GRACE_S = 5.0


def _object(pairs):
    value = {}
    for key, item in pairs:
        _require(key not in value, "duplicate IPC field")
        value[key] = item
    return value


def _decode(raw):
    value = json.loads(raw, object_pairs_hook=_object)
    _require(type(value) is dict, "IPC frame must be an object")
    json.dumps(value, allow_nan=False)
    return value


def _digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _timeout(value):
    _require(
        type(value) in (int, float) and math.isfinite(value) and 0 < value <= MAX_ACTIVE_S,
        "host timeout must be in (0, 300]",
    )


def _startup(value):
    _require(
        type(value) in (int, float) and math.isfinite(value) and 0 < value <= MAX_STARTUP_S,
        "host startup bound must be in (0, 600]",
    )


class Channel:
    """One absolute deadline at a time covers all socket reads and writes."""

    def __init__(self, sock, *, deadline, clock=time.monotonic):
        self.sock, self.deadline, self.clock = sock, deadline, clock

    def start_active(self, timeout_s):
        """Replace the startup deadline with the active one, counted from now.

        A startup deadline that already lapsed is not renewed.
        """
        self._remaining()
        self.deadline = self.clock() + timeout_s

    def _remaining(self):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise TimeoutError("P3 host channel deadline exhausted")
        self.sock.settimeout(remaining)

    def send(self, value):
        _require(type(value) is dict, "IPC frame must be an object")
        raw = json.dumps(value, allow_nan=False, separators=(",", ":")).encode()
        _require(0 < len(raw) <= MAX_FRAME, "IPC frame exceeds budget")
        self._remaining()
        self.sock.sendall(len(raw).to_bytes(4, "big") + raw)

    def _read(self, size):
        result = bytearray()
        while len(result) < size:
            self._remaining()
            chunk = self.sock.recv(size - len(result))
            _require(bool(chunk), "partial host IPC frame")
            result.extend(chunk)
        return bytes(result)

    def receive(self):
        size = int.from_bytes(self._read(4), "big")
        _require(0 < size <= MAX_FRAME, "IPC frame exceeds budget")
        return _decode(self._read(size))


class TaskLink:
    """Controller-side TaskSession transport; neither endpoint nor token reaches the worker."""

    def __init__(self, path, *, session_id, source_sha256, token, timeout_s, startup_timeout_s):
        _timeout(timeout_s)
        _startup(startup_timeout_s)
        _require(
            _identifier(session_id) and _digest(source_sha256) and _digest(token),
            "invalid host binding",
        )
        self.path = Path(path).absolute()
        _require(
            self.path.resolve() == self.path and not self.path.exists(),
            "host socket requires a fresh canonical path",
        )
        _require(len(str(self.path).encode()) <= 100, "host socket path is too long")
        self.binding = dict(
            version=1, session_id=session_id, source_sha256=source_sha256, token=token
        )
        # Until the first task event the link is in startup; `ready` flips once.
        self.timeout_s, self.ready = timeout_s, False
        self.deadline = time.monotonic() + startup_timeout_s
        self.closed, self.channel, self.peer, self.calls = False, None, None, 0
        self.abandoned = False
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.server.bind(str(self.path))
            self.identity = (self.path.stat().st_dev, self.path.stat().st_ino)
            self.path.chmod(0o600)
            self.server.listen(1)
        except BaseException:
            self.server.close()
            if hasattr(self, "identity"):
                self.close()
            raise

    def accept(self, *, alive=None):
        """Wait for the host to attach. With `alive`, a host process that has already
        ended is noticed within a second instead of at the startup deadline."""
        _require(
            not self.closed and self.channel is None, "host link is closed or already attached"
        )
        try:
            while self.peer is None:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("P3 host attachment deadline exhausted")
                self.server.settimeout(remaining if alive is None else min(remaining, 1.0))
                try:
                    self.peer, _ = self.server.accept()
                except TimeoutError:
                    if alive is None:
                        raise TimeoutError("P3 host attachment deadline exhausted") from None
                    _require(alive(), "host process ended before attaching")
            self.channel = Channel(self.peer, deadline=self.deadline)
            hello = self.channel.receive()
            _require(
                set(hello) == set(self.binding)
                and all(
                    type(hello[k]) is type(v)
                    and (hmac.compare_digest(hello[k], v) if k == "token" else hello[k] == v)
                    for k, v in self.binding.items()
                ),
                "host binding differs",
            )
        except BaseException:
            self.close()
            raise

    def _call(self, request):
        _require(
            not self.closed and not self.abandoned and self.channel is not None,
            "host link is closed or unattached",
        )
        try:
            _require(self.calls < 2048, "host IPC call budget exhausted")
            self.calls += 1
            self.channel.send(request)
            response = self.channel.receive()
            _require(response.get("ok") is True, "host refused task operation")
            if request["operation"] == "next":
                _require(set(response) == {"ok", "event"}, "invalid host event reply")
                event = response["event"]
                _require(
                    event is None or isinstance(event, list) and len(event) == 3,
                    "invalid host task event",
                )
                if event is not None and not self.ready:
                    self.ready = True
                    self.channel.start_active(self.timeout_s)
                    self.deadline = self.channel.deadline
            else:
                _require(response == {"ok": True}, "invalid host send reply")
            return response
        except TimeoutError:
            # The host may still be alive and mid-reply. No further task traffic is
            # allowed, but the peer stays open so shutdown() can still tell it to stop.
            self.abandoned = True
            raise
        except BaseException:
            self.close()
            raise

    def next_event(self):
        reply = self._call({"operation": "next"})
        value = reply["event"]
        if value is None:
            self.close()
            raise StopIteration
        return tuple(value)

    def send(self, topic, payload, metadata):
        self._call(dict(operation="send", topic=topic, payload=payload, metadata=metadata))

    def shutdown(self, reason, *, timeout_s=5.0):
        """Ask a live host to stop; True only if it acknowledged. Always closes the link.

        Shutdown usually follows an exhausted session deadline, so it gets its own
        short cleanup bound instead of the spent one.
        """
        acknowledged = False
        try:
            _require(
                type(timeout_s) in (int, float) and 0 < timeout_s <= CLOSE_GRACE_S,
                "invalid shutdown bound",
            )
            if not self.closed and self.channel is not None and _identifier(reason):
                channel = Channel(self.peer, deadline=time.monotonic() + timeout_s)
                channel.send(dict(operation="close", reason=reason))
                reply = channel.receive()
                if self.abandoned and reply != dict(ok=True, closed=True):
                    # at most one late reply to the call that timed out precedes the ack
                    reply = channel.receive()
                acknowledged = reply == dict(ok=True, closed=True)
        except (OSError, ValueError):
            acknowledged = False
        finally:
            self.close()
        return acknowledged

    def close(self):
        self.closed = True
        if self.peer is not None:
            self.peer.close()
        self.server.close()
        try:
            current = self.path.lstat()
            if (current.st_dev, current.st_ino) == self.identity:
                self.path.unlink()
        except FileNotFoundError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        # A link left open here did not end by host exhaustion: the controller is
        # stopping first, so a live host is told why before the socket goes away.
        if self.closed or self.channel is None:
            self.close()
        else:
            reason = "controller-timeout" if self.abandoned else "controller-exit"
            self.shutdown(reason if exc_type is None else "controller-failure", timeout_s=2.0)


def serve(channel, transport, *, session_id, source_sha256, token, active_timeout_s):
    """Trusted host dispatch only; a blocked callback is bounded by the controller's channel.

    The channel starts on its startup deadline and moves to the active one when the
    first task event exists.
    """
    channel.send(dict(version=1, session_id=session_id, source_sha256=source_sha256, token=token))
    ready = False
    for index in range(2048):
        request = channel.receive()
        if request == {"operation": "next"}:
            try:
                event = transport.next_event()
            except StopIteration:
                channel.send(dict(ok=True, event=None))
                # Exhaustion ends the protocol. The host sees no verdict, so it can
                # never report a physical outcome.
                return dict(
                    ok=True,
                    calls=index + 1,
                    input_exhausted=True,
                    termination=transport.termination,
                    discarded_after_cleanup=transport.discarded_after_cleanup,
                    physical_completion="unknown",
                )
            if not ready:
                channel.start_active(active_timeout_s)
                ready = True
            channel.send(dict(ok=True, event=event))
        elif (
            set(request) == {"operation", "topic", "payload", "metadata"}
            and request["operation"] == "send"
        ):
            transport.send(request["topic"], request["payload"], request["metadata"])
            channel.send(dict(ok=True))
        elif (
            set(request) == {"operation", "reason"}
            and request["operation"] == "close"
            and _identifier(request["reason"])
        ):
            # Controller-owned stop: acknowledged, retained, and never a completion.
            transport.closed = True
            channel.send(dict(ok=True, closed=True))
            return dict(
                ok=False,
                calls=index + 1,
                input_exhausted=False,
                termination="controller_closed",
                reason=request["reason"],
                physical_completion="unknown",
            )
        else:
            raise ValueError("undeclared host operation")
    raise ValueError("host IPC call budget exhausted")


def source_hashes():
    """Fixed trusted adapter closure; this is separate from runtime/graph admission."""
    root = Path(__file__).resolve().parent
    names = [
        "p3_dora_host.py",
        "p3_dora_transport.py",
        "p3_task_boundary.py",
        "../turn_node.py",
        "../turns.py",
        "../topics.py",
    ]
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in names}


def load_config(path, digest):
    path = Path(path).absolute()
    _require(
        path.resolve() == path and path.is_file() and _digest(digest),
        "invalid host config path/hash",
    )
    with path.open("rb") as stream:
        raw = stream.read(65537)
    _require(
        len(raw) <= 65536 and hashlib.sha256(raw).hexdigest() == digest, "host config hash differs"
    )
    config = _decode(raw)
    _require(
        set(config)
        == {
            "version",
            "session_id",
            "source_sha256",
            "token",
            "socket",
            "timeout_s",
            "startup_timeout_s",
            "turn_epoch",
            "source_hashes",
            "output",
        },
        "invalid host config fields",
    )
    _require(
        type(config["version"]) is int
        and config["version"] == 2
        and _identifier(config["session_id"])
        and _digest(config["source_sha256"])
        and _digest(config["token"]),
        "invalid host config binding",
    )
    _timeout(config["timeout_s"])
    _startup(config["startup_timeout_s"])
    _require(type(config["turn_epoch"]) is int and config["turn_epoch"] >= 0, "invalid host epoch")
    _require(config["source_hashes"] == source_hashes(), "host source drift")
    for name in ("socket", "output"):
        value = config[name]
        _require(
            type(value) is str
            and Path(value).is_absolute()
            and Path(value).resolve() == Path(value),
            "host paths must be canonical and absolute",
        )
    _require(
        not Path(config["output"]).exists() and not Path(config["output"] + ".partial").exists(),
        "host output already exists",
    )
    return config


def run_host(path, digest, *, raw_node_factory=None, close_grace_s=CLOSE_GRACE_S):
    config = load_config(path, digest)
    result = dict(
        ok=False,
        config_sha256=digest,
        source_sha256=config["source_sha256"],
        session_id=config["session_id"],
        provider_calls=0,
        measured_sessions=0,
        guard_traversal_verified=False,
        physical_completion="unknown",
    )
    try:
        from aisle.harness.p3_dora_transport import DoraTaskTransport
        from aisle.turn_node import Node

        if raw_node_factory is None:
            from dora import Node as DoraNode

            raw_node_factory = DoraNode
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(config["startup_timeout_s"])
            sock.connect(config["socket"])
            startup = config["startup_timeout_s"] + close_grace_s
            channel = Channel(sock, deadline=time.monotonic() + startup)
            transport = DoraTaskTransport(Node(raw_node_factory()), turn_epoch=config["turn_epoch"])
            receipt = serve(
                channel,
                transport,
                active_timeout_s=config["timeout_s"] + close_grace_s,
                **{k: config[k] for k in ("session_id", "source_sha256", "token")},
            )
            _require(load_config(path, digest) == config, "host config drift")
            result.update(receipt)
    except TimeoutError:
        # a bare socket timeout carries no usable text
        result["error"] = "P3 host channel deadline exhausted"
    except Exception as exc:
        result["error"] = str(exc)
    finally:
        write_once(config["output"], json.dumps(result, allow_nan=False) + "\n")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--config-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        result = run_host(args.config, args.config_sha256)
    except Exception as exc:
        result = dict(ok=False, error=str(exc), provider_calls=0, measured_sessions=0)
    print(json.dumps(result, allow_nan=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
