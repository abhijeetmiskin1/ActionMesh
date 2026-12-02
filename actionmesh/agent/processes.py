"""C19 process and server registry: the things *this agent* started.

Two boundaries, and the second is the one that matters.

**Stop is limited to what this agent launched.** `device.process.stop` takes a
``process_id`` issued by :meth:`ProcessRegistry.adopt`, never a pid. Exposing pid-based
killing to a phone is the "process termination abuse" threat with the handle removed:
pid numbers are small, guessable, sequential, and the ssh daemon's is not much further
away than the test runner's. An id this registry minted cannot name anything it does
not own, and a stop request for an id it has never issued is a refusal rather than a
mistake.

**A server is verified by asking it, not by remembering spawning it.** "Start the dev
server" is not done when a process exists — the process can outlive a crash on an
unbound port, which is the failure that looks like success for thirty seconds until
someone opens the URL. So :func:`is_listening` connects back to the loopback address on
the port the server declared and reports what the *network* says. If the declaration
was wrong, the answer is `not yet listening`, and the action reports
executed-but-unverified rather than success.

The probe takes an ``int`` port and nothing else. There is no host parameter to pass,
so it cannot be turned into an outbound request to somewhere else; that is a structural
answer to an SSRF question, which is sturdier than a validation function.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from actionmesh.agent.commands import CommandDecision
from actionmesh.agent.errors import ProcessError
from actionmesh.agent.runner import CommandRunner, read_process_facts

#: Live children this agent will hold. Beyond this, starting another is refused rather
#: than queued: a queue hides how many processes are already running.
MAX_CHILDREN = 16
#: Seconds to wait for a loopback probe before calling a port unbound.
PROBE_TIMEOUT_S = 1.0
#: How much of a captured log one child may accumulate before it is trimmed from the
#: front. Capture is only safe if it cannot fill the disk: a dev server with an
#: unhandled exception in a request loop prints until the machine stops.
MAX_LOG_BYTES = 512 * 1024
#: What replaces the bytes that were dropped, so a short log is never mistaken for a
#: complete one.
TRIM_MARKER = b"[earlier output discarded]\n"

RUNNING = "running"
EXITED = "exited"
STOPPED = "stopped"
TERMINATED = "terminated"
#: A ledger row for an action that looked at the world and dispatched nothing. It has
#: no child to own, so it must never be read as one still running.
OBSERVED = "observed"


class ProcessObservation:
    """The kernel's answer for a process identity, including uncertainty."""

    RUNNING = "running"
    GONE = "gone"
    UNKNOWN = "unknown"


def _linux_identity(pid: int) -> str | None:
    """Return boot id + kernel start ticks; comm may contain spaces and ')' characters."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            stat = handle.read()
        fields = stat[stat.rfind(b")") + 2 :].split()
        if len(fields) < 20:
            return None
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as handle:
            boot_id = handle.read().strip()
        return f"linux:{boot_id}:{fields[19].decode('ascii')}:{fields[0].decode('ascii')}"
    except (OSError, UnicodeError, IndexError):
        return None


def _darwin_identity_from(facts: dict[str, str]) -> str | None:
    start_sec = facts.get("start_sec") or ""
    start_usec = facts.get("start_usec") or ""
    if not start_sec or not start_usec:
        return None
    return f"darwin:{facts.get('uid', '')}:{start_sec}.{start_usec}:{facts.get('status', '?')}"


def _darwin_identity(pid: int) -> str | None:
    """macOS: the kernel's creation instant, at microsecond resolution.

    ``pbi_start_tvsec``/``pbi_start_tvusec`` come from libproc and are never reused:
    two processes cannot share a pid *and* a start instant. ``lstart`` from ``ps`` is
    deliberately not used -- whole seconds make two same-second children identical,
    which would let a stale ledger row match an unrelated newcomer.

    The uid is folded in so a token cannot be transplanted across users. The command
    name is *not* part of the token: a process that renames itself would otherwise
    report a live child as gone.
    """
    facts = read_process_facts(pid)
    if facts is None or facts.get("zombie"):
        return None
    return _darwin_identity_from(facts)


def process_identity(pid: int | None) -> str | None:
    """Capture a stable OS process-start token where the platform exposes one."""
    if pid is None:
        return None
    if sys.platform.startswith("linux"):
        return _linux_identity(pid)
    if sys.platform == "darwin":
        return _darwin_identity(pid)
    # Other platforms (Windows) have their own mechanisms; rather than guess, the
    # caller is told there is no evidence and must report UNKNOWN.
    return None


#: ``pbi_status`` values from libproc's ``struct proc_bsdinfo``. ``SZOMB`` (5) is the
#: only one that means the work is finished while the entry remains.
_DARWIN_STATUS_SEXIT = "4"
_DARWIN_STATUS_SZOMB = "5"


def _identity_key(identity: str) -> str:
    """The part of a token that *is* the process, with volatile state stripped.

    Both platforms append the kernel's current state (Linux ``S``/``Z``, macOS the
    numeric ``pbi_status``) so a finished process can be recognised. State is not
    identity: a process that is running and then stopped must keep the same key,
    and a zombie must read GONE rather than "a different process".
    """
    prefix, _, _state = identity.rpartition(":")
    return prefix or identity


def _identity_is_zombie(identity: str) -> bool:
    _prefix, _, state = identity.rpartition(":")
    if identity.startswith("darwin:"):
        return state in (_DARWIN_STATUS_SZOMB, _DARWIN_STATUS_SEXIT)
    return state.startswith("Z") or state.startswith("z")


def observe_process(pid: int | None, identity: str | None) -> str:
    """Distinguish a live matching process, a gone/reused PID, and weak evidence.

    The three answers are not interchangeable. A stale row must read GONE so it can
    never be signalled; a row whose evidence cannot be read at all must read UNKNOWN
    so the caller reports "unconfirmed" rather than inventing a verdict. Only a
    positive match of a never-reused start instant is RUNNING.
    """
    if pid is None or not identity:
        return ProcessObservation.UNKNOWN
    if sys.platform == "darwin":
        facts = read_process_facts(pid)
        if facts is None:
            return _unreadable(pid)
        if facts.get("zombie"):
            # The pid exists but the work is finished. libproc hides these, and
            # kill(pid, 0) still succeeds on them, so the helper says so explicitly.
            # GONE, not UNKNOWN: an unreaped child cannot be doing anything.
            return ProcessObservation.GONE
        observed = _darwin_identity_from(facts)
    else:
        observed = process_identity(pid)
    if observed is not None:
        if _identity_key(observed) != _identity_key(identity):
            # The number now belongs to a different process: a reused pid.
            return ProcessObservation.GONE
        if _identity_is_zombie(observed):
            # Still an entry, but the work is finished.
            return ProcessObservation.GONE
        return ProcessObservation.RUNNING
    return _unreadable(pid)


def _unreadable(pid: int) -> str:
    """No facts were readable: separated into "does not exist" and "may not inspect".

    ``kill(pid, 0)`` is the only remaining signal, and it is used *here* alone -- not
    as a liveness check, which it cannot be, but to tell a missing pid from one this
    process lacks permission to see. A permission failure is not evidence of death,
    so that case stays UNKNOWN rather than being reported as GONE.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return ProcessObservation.GONE
    except (PermissionError, OSError):
        return ProcessObservation.UNKNOWN
    return ProcessObservation.UNKNOWN


def _noop() -> None:
    return None


def _pgid(pid: int | None) -> int | None:
    if pid is None:
        return None
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def _close(process: asyncio.subprocess.Process) -> None:
    """Release the transport's fds, tolerating one that is already closed.

    ``Process.close`` exists at runtime and is absent from typeshed, hence the
    indirection through Any rather than a blanket ignore.
    """
    with contextlib.suppress(Exception):
        cast("Any", process).close()


def _handle_loop_alive(process: asyncio.subprocess.Process) -> bool:
    """Whether the event loop that owns ``process``'s transport is still running.

    A live loop's child watcher will set ``returncode`` once the kernel reaps the
    child; a closed loop's watcher never runs again, so the code is unrecoverable.
    This is the one fact that decides whether to keep deferring (watcher will deliver)
    or finalise as EXITED with an unknown code. It reads the asyncio-internal
    ``_transport._loop`` -- absent in a stubbed handle, hence the conservative default
    of "alive" (defer) rather than inventing a closed loop.
    """
    transport = getattr(process, "_transport", None)
    loop = getattr(transport, "_loop", None)
    if loop is None:
        return True
    is_closed = getattr(loop, "is_closed", None)
    if not callable(is_closed):
        return True
    try:
        return not is_closed()
    except Exception:
        return True



def _revalidate(record: ProcessRecord) -> str:
    """The kernel's answer about ``record`` immediately before it would be signalled.

    This is the signal-time boundary. A record's identity was established when the
    child was adopted; between then and the signal the process can exit and its pid be
    reused, and the group id can be handed to an unrelated session. The group is why
    this matters more than for a single pid: a stale pgid signals an entire group.
    """
    return observe_process(record.pid, record.identity)


def _kill_group(record: ProcessRecord) -> bool:
    """SIGKILL the process group, but only when the kernel still confirms it is ours.

    Group, not pid: the point of `start_new_session=True` in the runner was that a dev
    server's helpers go down with it. Killing only the parent would leave the real
    server holding the port, which is the failure that looks like it worked.

    Returns whether a signal was sent. It used to signal unconditionally, which made a
    reused pid — or a reused group id — a way to have this agent kill something it
    never started. A record with no identity to check cannot be revalidated, so it is
    refused rather than trusted: the caller reports the stop as unconfirmed, which is
    the honest answer.
    """
    target = record.pgid or record.pid
    if target is None or _revalidate(record) != ProcessObservation.RUNNING:
        return False
    try:
        os.killpg(target, signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        # Already gone, or not ours to kill. Either way the record is finished.
        return False


def stop_group(record: ProcessRecord, *, grace_s: float = 2.0) -> bool:
    """Stop a child's whole group without an event loop, and say whether it stopped.

    Needed by C35's cross-process cancellation: after a server restart there is no
    ``asyncio.Process`` left for the new process to await, only a pid and a group that
    the previous one recorded. Group rather than pid for the same reason ``stop`` uses
    it -- a dev server's helpers must go with it.

    Returns whether the group is gone. ``False`` is an honest answer, not a retry: the
    caller reports the effect as unconfirmed rather than claiming a stop it did not see.
    """
    target = record.pgid or record.pid
    if target is None or observe_process(record.pid, record.identity) != ProcessObservation.RUNNING:
        return False

    def _signal(sig: int) -> bool:
        # Revalidated immediately before *each* signal, not once at entry: the process
        # may exit during the grace period, and its group id could then be reused by the
        # time the escalation fires. Signalling on the earlier reading is exactly the
        # window this exists to close.
        if _revalidate(record) != ProcessObservation.RUNNING:
            return False
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(target, sig)
            return True
        return False

    _signal(signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, grace_s)
    while time.monotonic() < deadline:
        if observe_process(record.pid, record.identity) == ProcessObservation.GONE:
            return True
        time.sleep(0.02)
    # Only escalate while the kernel still says this is our process; if it is gone, the
    # group number may already belong to someone else and must not be signalled.
    if observe_process(record.pid, record.identity) == ProcessObservation.RUNNING:
        _signal(signal.SIGKILL)
    return observe_process(record.pid, record.identity) == ProcessObservation.GONE


def _alive(record: ProcessRecord) -> bool:
    """Return true only when the original process identity is still observable."""
    pid = record.pid
    if pid is None:
        return record.state == RUNNING
    return observe_process(pid, record.identity) == ProcessObservation.RUNNING


CONTINUUM_NAME = "actionmesh-continuum-demo"
CONTINUUM_PORT = 18743
CONTINUUM_ARGUMENTS = (
    "-m", "http.server", str(CONTINUUM_PORT), "--bind", "127.0.0.1",
    "--directory", "continuum-demo",
)


async def continuum_http_ready() -> bool:
    """Probe only the fixed loopback demonstration endpoint."""
    try:
        async with asyncio.timeout(1):
            reader, writer = await asyncio.open_connection("127.0.0.1", CONTINUUM_PORT)
            try:
                writer.write(b"HEAD /health.txt HTTP/1.0\r\nHost: localhost\r\n\r\n")
                await writer.drain()
                status = (await reader.readline()).split()
                return len(status) >= 2 and status[0].startswith(b"HTTP/") and status[1] == b"200"
            finally:
                writer.close()
    except (OSError, TimeoutError, ValueError):
        return False


async def is_listening(port: int, *, timeout_s: float = PROBE_TIMEOUT_S) -> bool:
    """Ask the loopback address whether anything is accepting on ``port``.

    No host argument exists on purpose. The only thing this can reach is this machine,
    which is what a laptop agent reporting its own servers should be able to touch.
    """
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return False
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port), timeout=timeout_s
        )
    except (OSError, TimeoutError, ValueError):
        return False
    writer.close()
    # The socket may already be gone; the answer to "was it listening" is settled.
    with contextlib.suppress(OSError, asyncio.CancelledError):
        await writer.wait_closed()
    return True


async def loopback_http_status(
    port: int, path: str = "/", *, timeout_s: float = PROBE_TIMEOUT_S,
) -> int | None:
    """Compatibility wrapper returning the status from a loopback HTTP probe."""
    return (await loopback_http_observation(port, path, timeout_s=timeout_s)).status


@dataclass(frozen=True)
class HTTPObservation:
    """Bounded evidence from one numeric loopback HTTP request."""

    state: str
    status: int | None
    elapsed_ms: float
    error: str = ""


async def loopback_http_observation(
    port: int, path: str = "/", *, expected_status: int = 200,
    timeout_s: float = PROBE_TIMEOUT_S,
) -> HTTPObservation:
    """Read one HTTP status line from a registered numeric loopback port.

    The caller supplies a registered server's port, never a host. Redirects are
    irrelevant because no HTTP client follows them, and response bodies are ignored.
    """
    started = time.monotonic()
    def result(state: str, status: int | None = None, error: str = "") -> HTTPObservation:
        return HTTPObservation(
            state=state, status=status,
            elapsed_ms=round((time.monotonic() - started) * 1000, 3), error=error,
        )

    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return result("UNKNOWN", error="invalid_registered_port")
    if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
        or any(ch in path for ch in "\r\n\x00") or len(path) > 1024):
        return result("UNKNOWN", error="invalid_health_path")
    if (isinstance(expected_status, bool) or not isinstance(expected_status, int)
        or not 100 <= expected_status <= 599):
        return result("UNKNOWN", error="invalid_expected_status")
    writer: asyncio.StreamWriter | None = None
    try:
        async with asyncio.timeout(timeout_s):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(
                    f"GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("ascii")
                )
                await writer.drain()
                line = await reader.readline()
                parts = line.split()
                if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
                    return result("UNKNOWN", error="invalid_http_status_line")
                status = int(parts[1])
                if not 100 <= status <= 599:
                    return result("UNKNOWN", error="invalid_http_status_code")
                return result(
                    "HEALTHY" if status == expected_status else "UNHEALTHY", status,
                    "redirect_not_followed" if 300 <= status < 400 else "",
                )
            finally:
                writer.close()
                with contextlib.suppress(OSError, asyncio.CancelledError):
                    await writer.wait_closed()
    except TimeoutError:
        return result("TIMEOUT", error="request_timeout")
    except OSError as exc:
        category = "connection_refused" if exc.errno == errno.ECONNREFUSED else "connection_failed"
        return result("UNREACHABLE", error=category)
    except (ValueError, UnicodeError):
        return result("UNKNOWN", error="invalid_http_response")
    finally:
        if writer is not None and not writer.is_closing():
            writer.close()
            with contextlib.suppress(OSError, asyncio.CancelledError):
                await writer.wait_closed()


@dataclass
class ProcessRecord:
    """One child this agent started, and what became of it."""

    process_id: str
    kind: str  # "process" | "server"
    label: str
    command: str
    arguments: tuple[str, ...] = ()
    working_directory: str = ""
    port: int | None = None
    pid: int | None = None
    identity: str | None = None
    #: The process group to signal. Equal to the pid because children are started in
    #: their own session, and it is what makes a stop work from any event loop.
    pgid: int | None = None
    #: C35 -- which ActionMesh execution ordered this child, and which action within it.
    #: Recorded at the moment of the spawn, because a restart removes every other place
    #: that association existed, and reconciliation has to answer "is the work that
    #: execution started still running?" These are the only handles that question has.
    execution_id: str = ""
    action_id: str = ""
    #: Where this child's stdout/stderr are being kept, if anywhere. Never reported to a
    #: client: it is an absolute path on this machine, and the id above is the handle.
    log_path: str = ""
    state: str = RUNNING
    exit_code: int | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    ended_at: datetime | None = None

    def public(self) -> dict[str, Any]:
        return {
            "process_id": self.process_id,
            "kind": self.kind,
            "label": self.label,
            "command": self.command,
            "arguments": list(self.arguments),
            "working_directory": self.working_directory,
            "port": self.port,
            "pid": self.pid,
            "execution_id": self.execution_id,
            "state": self.state,
            "exit_code": self.exit_code,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            # Whether anything is keeping this child's output. It used to be a flat
            # ``false`` with a long comment, because nothing ever was; now it reflects
            # whether the operator configured a log directory, and the panel that shows
            # an empty log still needs to say why it is empty.
            "output_captured": bool(self.log_path),
        }


class MissingServerName(ProcessError):
    """A server was started without the name that would later stop it."""


class ProcessRegistry:
    """Owns the children this agent launched. Nothing else is addressable."""

    def __init__(self, *, max_children: int = MAX_CHILDREN) -> None:
        if max_children < 1:
            raise ProcessError("max_children must be at least 1")
        self.max_children = max_children
        self._records: dict[str, ProcessRecord] = {}
        #: Called whenever a child is created or changes state, so whoever owns the
        #: durable record of this agent's work can be told without this registry knowing
        #: what a database is. Set by the provider; ``None`` in tests that have no ledger.
        self.journal: Callable[[ProcessRecord], None] | None = None
        self._live: dict[str, asyncio.subprocess.Process] = {}
        #: Live handles whose child is gone but whose exit code has not arrived yet.
        #: The loop's child watcher sets ``returncode`` a beat after the kernel reports
        #: the pid gone, so a single reap can catch ``None`` with the child already
        #: finished. We defer finalising for a few passes so the real code lands instead
        #: of reporting "exited, code unknown"; the counter bounds the wait so a handle
        #: on a dead loop still finalises rather than leaking.
        self._pending_code: dict[str, int] = {}
        self._servers: dict[str, str] = {}  # server name -> process_id
        # Killed children whose transport is still owed a close. They are not records:
        # nothing may address them, which is the whole reason they are here.
        self._rejected: list[asyncio.subprocess.Process] = []
        self._counter = 0

    # -- pre-flight -------------------------------------------------------
    def _validate_adoption(self, *, kind: str, label: str) -> None:
        """The checks both entry points share, without touching the process table."""
        self.reap()
        if kind == "server" and not label.strip():
            # A missing required parameter, not a denial: the caller can fix it.
            raise MissingServerName(
                "a server needs a name, so it can be stopped later"
            )
        if kind == "server":
            existing = self.find_server(label)
            if existing is not None and existing.state == RUNNING:
                raise ProcessError(
                    f"a server named {label!r} is already running as "
                    f"{existing.process_id}"
                )
        live = self.running()
        if live >= self.max_children:
            raise ProcessError(
                f"this laptop agent is already running {live} of {self.max_children} "
                "processes; stop one before starting another"
            )

    def reserve(self, *, kind: str, label: str) -> None:
        """Refuse a child *before* one exists.

        Checked here as well as in :meth:`adopt`, and the order is the reason: a
        spawn that is then rejected leaves a running process on the laptop that
        nothing holds a reference to. It keeps the port, it keeps the workspace
        open, and the only way to stop it is to guess its pid -- which is the
        thing this registry exists to prevent.
        """
        self.reap()
        if kind == "server" and not label.strip():
            raise MissingServerName(
                "a server needs a name, so it can be stopped later"
            )
        if kind == "server":
            existing = self.find_server(label)
            if existing is not None and existing.state == RUNNING:
                raise ProcessError(
                    f"a server named {label!r} is already running as "
                    f"{existing.process_id}"
                )
        live = self.running()
        if live >= self.max_children:
            raise ProcessError(
                f"this laptop agent is already running {live} of {self.max_children} "
                "processes; stop one before starting another"
            )

    # -- adoption ---------------------------------------------------------
    def adopt(
        self,
        *,
        kind: str,
        decision: CommandDecision,
        process: asyncio.subprocess.Process,
        label: str = "",
        port: int | None = None,
        working_directory: str = "",
        log_path: str = "",
        execution_id: str = "",
        action_id: str = "",
    ) -> ProcessRecord:
        """Take ownership of a running child.

        Refuses at the cap rather than starting one more: the point of the cap is to
        bound what the agent is holding, and a queue that silently grows it defeats
        that.
        """
        try:
            self._validate_adoption(kind=kind, label=label)
        except ProcessError as exc:
            # The process was already started by the time we got here, and handing it
            # back to the caller unowned is how an orphan ends up holding a port with
            # nothing left that can stop it. Kill what we were given, then re-raise.
            _kill_group(
                ProcessRecord(
                    process_id="?pid", kind=kind, label=label, command="",
                    pid=process.pid, pgid=_pgid(process.pid),
                )
            )
            # The transport is *not* closed here. `close()` on a process the kernel has
            # not reaped yet warns and leaves the pid a zombie, so ownership of it goes
            # to the reaper, which closes it once the exit code has arrived.
            self._rejected.append(process)
            raise exc
        self._counter += 1
        record = ProcessRecord(
            process_id=f"proc_{self._counter:04d}",
            kind=kind,
            label=label.strip() or decision.executable,
            command=decision.executable,
            arguments=tuple(decision.arguments),
            working_directory=working_directory,
            port=port,
            pid=process.pid,
            identity=process_identity(process.pid),
            pgid=_pgid(process.pid),
            log_path=log_path,
            execution_id=execution_id,
            action_id=action_id,
        )
        self._records[record.process_id] = record
        self._live[record.process_id] = process
        if kind == "server":
            self._servers[record.label] = record.process_id
        self._tell(record)
        return record

    def adopt_reconciled(self, record: ProcessRecord) -> bool:
        """Take back a child a previous process started, after re-proving it is ours.

        Called only by reconciliation, and only after the caller has already matched the
        child's kernel start-instant identity — this method does not read the kernel
        itself, because a second reading here could disagree with the one the caller just
        made and there would be no way to say which was right.

        Refusals are the point: a name already owned by a live child, or a full cap,
        means adopting would create two records of one process (or exceed a bound the
        operator set). ``False`` says "not adopted", never "gone".
        """
        if record.state != RUNNING or record.pid is None or not record.identity:
            return False
        if observe_process(record.pid, record.identity) != ProcessObservation.RUNNING:
            return False
        existing = self._servers.get(record.label) if record.kind == "server" else None
        if existing is not None:
            held = self._records.get(existing)
            if held is not None and held.state == RUNNING:
                return False
        if record.process_id and record.process_id in self._records:
            return False
        if self.running() >= self.max_children:
            return False
        self._records[record.process_id or f"recovered_{len(self._records) + 1:04d}"] = record
        if record.kind == "server" and record.label:
            self._servers[record.label] = record.process_id
        self._tell(record)
        return True

    def _tell(self, record: ProcessRecord) -> None:
        """Hand the current state of one child to the ledger, if there is one."""
        if self.journal is not None:
            self.journal(record)

    # -- lookup -----------------------------------------------------------
    def get(self, process_id: str) -> ProcessRecord | None:
        return self._records.get(process_id)

    def find_server(self, name: str) -> ProcessRecord | None:
        process_id = self._servers.get(name)
        return self._records.get(process_id) if process_id else None

    def records(
        self, *, include_finished: bool = False, pattern: str = ""
    ) -> list[ProcessRecord]:
        out: list[ProcessRecord] = []
        needle = (pattern or "").lower()
        ordered = sorted(self._records.values(), key=lambda r: r.process_id)
        for record in ordered:
            if not include_finished and record.state != RUNNING:
                continue
            if needle and needle not in f"{record.label} {record.command}".lower():
                continue
            out.append(record)
        return out

    def servers(self, *, include_finished: bool = False) -> list[ProcessRecord]:
        """The servers this agent was told about.

        Finished ones are included on request: a dashboard that shows "Server started"
        and then silently drops the row when it stops leaves the reader guessing
        whether it stopped or the list simply changed shape.
        """
        return [
            record
            for record in self.records(include_finished=include_finished)
            if record.kind == "server"
        ]

    # -- lifecycle --------------------------------------------------------
    def observe(self, record: ProcessRecord) -> str:
        """Use a live child handle first, then platform identity evidence."""
        process = self._live.get(record.process_id)
        if process is not None:
            return (
                ProcessObservation.RUNNING
                if process.returncode is None
                else ProcessObservation.GONE
            )
        if record.state != RUNNING:
            return ProcessObservation.GONE
        return observe_process(record.pid, record.identity)

    def alive(self, record: ProcessRecord) -> bool:
        """Whether a locally owned handle or stable OS identity proves liveness."""
        return self.observe(record) == ProcessObservation.RUNNING

    def reap(self) -> int:
        """Pull in exit codes for children that have finished. Returns how many.

        A child adopted after a restart has no local transport — the process that
        started it is gone — so its liveness is the kernel's answer for its recorded
        start instant. Missing that case marked every adopted child exited on the first
        reap and reported a live service as gone.

        Also closes the transport. asyncio keeps a watch and a pipe fd open until
        `close()` is called, so a laptop that runs a hundred short commands without
        reaping would accumulate a hundred dead file descriptors -- an fd leak earned
        entirely by bookkeeping, which is the kind of defect a long-lived server is
        supposed to be free of.
        """
        self._drain_rejected()
        # Every pass over the table is also the bounding pass: any agent action keeps a
        # captured log from growing without limit, so no background reader is needed
        # and none can die at the wrong moment.
        self.trim_logs()
        changed = 0
        for process_id, process in list(self._live.items()):
            record = self._records.get(process_id)
            if record is None or record.state != RUNNING:
                continue
            code = process.returncode
            if code is None:
                # The transport belongs to the loop that made it; if that loop is gone
                # the returncode will never arrive. Only reconcile from the PID when
                # we captured a stable identity; missing evidence must not turn a live
                # child into an invented exit.
                if observe_process(record.pid, record.identity) == ProcessObservation.GONE:
                    # The kernel says the child is gone. It must NOT keep reading as
                    # "running" while we wait for its code (a dead child shown healthy is
                    # the exact failure the independence rule forbids). So finalise the
                    # state to EXITED now, with the code UNKNOWN. If the owning loop is
                    # still alive its watcher will set returncode a beat later, and the
                    # pending-code sweep below fills the real code from it -- the state is
                    # already correct, only the code is late. If the loop is closed the
                    # code never comes, and None ("exited, code unknown") is the honest end.
                    record.state = EXITED
                    record.exit_code = None
                    record.ended_at = datetime.now(UTC)
                    if _handle_loop_alive(process):
                        # Keep the handle so the next pass can read the arriving code.
                        self._pending_code[process_id] = 1
                        self._tell(record)
                        changed += 1
                        continue
                    self._pending_code.pop(process_id, None)
                    self._live.pop(process_id, None)
                    _close(process)
                    self._tell(record)
                    changed += 1
                continue
            record.exit_code = code
            record.state = EXITED if code == 0 else TERMINATED
            record.ended_at = datetime.now(UTC)
            self._live.pop(process_id, None)
            _close(process)
            self._tell(record)
            changed += 1
        # Pending-code sweep: a child we already finalised EXITED with an unknown code
        # because the kernel reported it gone before the watcher delivered. If the
        # watcher has now set returncode, record the REAL code and classify it. This is
        # the only place a late code is applied; it never invents one.
        if self._pending_code:
            for process_id in list(self._pending_code):
                pending_process = self._live.get(process_id)
                record = self._records.get(process_id)
                if record is None or pending_process is None:
                    self._pending_code.pop(process_id, None)
                    continue
                late = pending_process.returncode
                if late is None:
                    # Not yet; if the handle's loop is closed it never will be.
                    if not _handle_loop_alive(pending_process):
                        self._pending_code.pop(process_id, None)
                        self._live.pop(process_id, None)
                        _close(pending_process)
                    continue
                record.exit_code = late
                record.state = EXITED if late == 0 else TERMINATED
                self._pending_code.pop(process_id, None)
                self._live.pop(process_id, None)
                _close(pending_process)
                self._tell(record)
                changed += 1
        for process_id, record in list(self._records.items()):
            # Adopted children only: no local handle, but a start instant to check.
            if record.state != RUNNING or process_id in self._live:
                continue
            if observe_process(record.pid, record.identity) == ProcessObservation.GONE:
                record.state = EXITED
                record.ended_at = datetime.now(UTC)
                self._tell(record)
                changed += 1
        return changed

    async def stop(self, process_id: str, *, grace_s: float = 3.0) -> ProcessRecord:
        """Stop a child this registry adopted. Anything else is a refusal."""
        record = self._records.get(process_id)
        if record is None:
            # Not a missing file and not a typo to retry: a stop request for an id this
            # agent never issued is the shape of a pid-guessing attack, and refusing
            # without revealing whether the id looks plausible is the right answer.
            raise ProcessError(
                f"no process {process_id!r} was started by this laptop agent; "
                "processes may only be stopped by the agent that launched them"
            )
        if record.state != RUNNING:
            return record
        process = self._live.pop(process_id, None)
        if process is not None:
            try:
                await CommandRunner.stop(process)
                await asyncio.wait_for(process.wait(), timeout=grace_s)
            except TimeoutError:  # pragma: no cover - unstoppable child
                pass
            except OSError as exc:
                raise ProcessError(f"could not stop {process_id}: {exc}") from exc
            except RuntimeError:
                # asyncio can only await a child created on the loop that owns it, so a
                # stop from a later request (or after a reload) raises here. Falling back
                # to a plain group kill is what makes "stop my server" work regardless of
                # which loop is running; the exit code is then simply unknown, and is left
                # as None rather than guessed. The transport joins the rejected list so
                # the next reap closes it -- nobody in this loop may await it.
                _kill_group(record)
                self._rejected.append(process)
            else:
                record.exit_code = process.returncode
            _close(process)
        else:
            # Adopted after a restart: no transport, but the kernel still knows the
            # group. Signalling by pid+identity is the same check that admitted it, and
            # recording STOPPED without signalling left the service running while the
            # agent reported it stopped — a live port behind a record that said gone.
            if not stop_group(record, grace_s=grace_s) and observe_process(
                record.pid, record.identity
            ) == ProcessObservation.RUNNING:
                raise ProcessError(
                    f"the signal was sent to {process_id} but it is still running; "
                    "the stop is unconfirmed"
                )
        record.state = STOPPED
        record.ended_at = datetime.now(UTC)
        self._tell(record)
        return record

    async def stop_server(self, name: str) -> ProcessRecord:
        record = self.find_server(name)
        if record is None:
            raise ProcessError(f"no server named {name!r} is known to this agent")
        return await self.stop(record.process_id)

    def trim_logs(self, *, cap_bytes: int = MAX_LOG_BYTES) -> int:
        """Cut every oversized log back to its tail; return how many were cut.

        The child holds the file open in append mode, so the front is rewritten in place
        and the next write lands after the tail that was kept. A write arriving between
        the read and the truncate is lost — log lines, bounded, and said plainly rather
        than hidden: the alternative to trimming is the file filling the disk, and the
        alternative to a file is a pipe that stops the server.
        """
        trimmed = 0
        for record in self._records.values():
            if not record.log_path:
                continue
            try:
                size = os.path.getsize(record.log_path)
                if size <= cap_bytes:
                    continue
                keep = max(cap_bytes // 2, 1024)
                with open(record.log_path, "rb") as handle:
                    handle.seek(max(0, size - keep))
                    tail = handle.read()
                body = TRIM_MARKER + tail[-(cap_bytes - len(TRIM_MARKER)):]
                with open(record.log_path, "r+b") as handle:
                    handle.seek(0)
                    handle.write(body)
                    handle.truncate(len(body))
            except OSError:
                # A log that cannot be read or written is not a reason to fail the
                # action that merely looked at the process table.
                continue
            trimmed += 1
        return trimmed

    def read_log(self, process_id: str, *, max_bytes: int) -> tuple[str, bool] | None:
        """The tail of one child's log, or ``None`` when there is nothing to read.

        Addressed by the id this registry issued, exactly like stopping: there is no way
        to name a file here, and no way to reach a child this agent did not start.
        """
        record = self._records.get(process_id)
        if record is None or not record.log_path:
            return None
        try:
            size = os.path.getsize(record.log_path)
            with open(record.log_path, "rb") as handle:
                if size > max_bytes:
                    handle.seek(size - max_bytes)
                body = handle.read()
        except OSError as exc:
            raise ProcessError(f"cannot read the log for {process_id}: {exc}") from exc
        return body.decode("utf-8", errors="replace"), size > max_bytes

    def _drain_rejected(self) -> None:
        still_open: list[asyncio.subprocess.Process] = []
        for process in self._rejected:
            if process.returncode is not None:
                _close(process)
            else:
                still_open.append(process)
        self._rejected = still_open

    def drain(self) -> None:
        """One more pass over children this agent owns but can no longer await.

        Called when the service shuts down. Children that are *deliberately* running
        (a dev server the user started) are left alone on purpose -- a restart of the
        API process is not a reason to kill someone's server -- but a transport that
        was already killed and never closed should not be handed to the garbage
        collector to complain about.
        """
        self.reap()

    def running(self) -> int:
        self.reap()
        return sum(1 for record in self._records.values() if record.state == RUNNING)


__all__ = [
    "EXITED",
    "MAX_CHILDREN",
    "MAX_LOG_BYTES",
    "OBSERVED",
    "RUNNING",
    "STOPPED",
    "TERMINATED",
    "TRIM_MARKER",
    "MissingServerName",
    "ProcessRecord",
    "ProcessRegistry",
    "is_listening",
    "stop_group",
]
